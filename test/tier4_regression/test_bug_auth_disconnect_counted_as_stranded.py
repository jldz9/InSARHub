"""Closing the Credentials panel made healthy checks count as stalled, and the panel then reported saturation.

Fixed in:   unreleased
Symptom:    With a credit pool of 14 accounts (a real HyP3 login takes ~12 s),
            opening and closing Settings a few times in quick succession made
            the next refresh start no checks at all. Every HyP3 row said "64
            earlier account checks are still waiting for the HyP3 login to
            answer; ... restart the GUI server", that answer was published to
            the cache that /api/auth-status serves, and every close logged a
            false "gave no answer within 30 s" warning per check. Nothing had
            stalled: the count fell back to 0 once the logins finished.
Root cause: When the SSE client disconnects, the stream's tasks are cancelled
            and ``_await_check``'s ``finally`` called ``_CheckRun.take()``,
            which treats a check that is still running as one that missed its
            deadline: it logs the warning and adds 1 to the stranded count
            that caps new checks (``_MAX_STRANDED_CHECKS``). Five closes with
            15 in-flight logins each reached 75 >= 64. The fix detaches a
            cancelled check instead (its result is dropped, nothing is logged)
            and counts it only if its thread outlives its own deadline.

The logins of the closed streams are held on an Event until the refresh has
run, so the test is deterministic: on the old code the refresh always sees
75 "stranded" checks, and every wait here is bounded.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading

import pytest

import _auth_fakes as fk

BUG = {
    "id": "auth-disconnect-counted-as-stranded",
    "fixed_in": "unreleased",
    "area": "gui/auth",
}

POOL = [(f"pool_user_{i:02d}", f"Pool-{i:02d}-SECRET") for i in range(14)]
IN_FLIGHT_PER_STREAM = 1 + len(POOL)  # HyP3 main + each pool account
CLOSES = 5                            # 5 x 15 = 75, past the cap of 64


class HeldLogins:
    """Earthdata /oauth/authorize that holds every login until released,
    while ``holding``; afterwards it answers at once."""

    def __init__(self):
        self.lock = threading.Lock()
        self.release = threading.Event()
        self.holding = True
        self.held = 0
        self.answered_at_once = 0

    def __call__(self, req):
        with self.lock:
            holding = self.holding
            if holding:
                self.held += 1
            else:
                self.answered_at_once += 1
        if holding:
            self.release.wait(10)
        return fk.make_response(req, 302, {"Location": f"https://{fk.CUMULUS_HOST}/login?code={fk.OAUTH_CODE}"})

    def stop_holding(self):
        with self.lock:
            self.holding = False


@pytest.fixture
def held(monkeypatch, tmp_path):
    import insarhub.app.routes.auth as auth
    import insarhub.app.state as state

    net = fk.install_fake_auth_net(monkeypatch, tmp_path)
    net.write_netrc((fk.EDL_HOST, fk.USER, fk.PASSWORD))
    net.write_pool(*(f"{u}:{p}" for u, p in POOL))
    net.valid |= set(POOL)
    logins = HeldLogins()
    net.authorize = logins
    monkeypatch.setattr(state, "_auth_cache", None)
    monkeypatch.setattr(auth, "_stranded", 0)
    log = fk.ListHandler()
    logging.getLogger("insarhub").addHandler(log)
    try:
        yield logins, log
    finally:
        logging.getLogger("insarhub").removeHandler(log)
        logins.release.set()
        fk.wait_until(lambda: not fk.auth_check_threads(), 10)
        auth._stranded = 0


def _assert_checks_ran(status: dict) -> None:
    """Every HyP3 row is a real, successful login, not a canned answer."""
    text = json.dumps(status)
    assert "still waiting" not in text and "not started" not in text, status
    for account in (status["hyp3"], *status["credit_pool"]):
        assert account["error_kind"] is None, account
        assert account["credits_remaining"] == 7500, account
    assert [a["username"] for a in status["credit_pool"]] == [u for u, _ in POOL]


def test_closing_the_panel_during_healthy_checks_does_not_saturate_the_next_refresh(held):
    """If this fails, closing Settings a few times while slow-but-healthy
    logins run makes the next refresh report "64 earlier account checks are
    still waiting ... restart the GUI server" (and cache it) without starting
    a single check, and logs a false 30 s timeout per check."""
    import insarhub.app.routes.auth as auth
    import insarhub.app.state as state

    logins, log = held

    async def scenario():
        in_flight = []
        for k in range(1, CLOSES + 1):
            in_flight.append(await fk.open_and_close_stream(
                lambda: logins.held >= k * IN_FLIGHT_PER_STREAM))
        # The closed streams' logins are all still running: refresh now.
        logins.stop_holding()
        return in_flight, await auth.refresh_auth_cache()

    in_flight, status = fk.run_bounded(lambda: asyncio.run(scenario()), 20)
    assert in_flight == [True] * CLOSES, "sanity: each stream closed with its logins in flight"
    assert logins.held == CLOSES * IN_FLIGHT_PER_STREAM

    _assert_checks_ran(status)
    assert logins.answered_at_once >= IN_FLIGHT_PER_STREAM, "the refresh must really log in"
    _assert_checks_ran(state._auth_cache)

    # Now the closed streams' logins finish; their late results change nothing.
    logins.release.set()
    assert fk.wait_until(lambda: not fk.auth_check_threads(), 10), fk.auth_check_threads()
    _assert_checks_ran(fk.run_bounded(lambda: asyncio.run(auth.refresh_auth_cache()), 10))

    false_timeouts = [m for m in log.messages() if "gave no answer" in m]
    assert false_timeouts == [], false_timeouts[:3]
