"""The Credentials panel hung on "checking..." when the HyP3 login stalled instead of failing.

Fixed in:   unreleased
Symptom:    When Earthdata Login or the ASF login service accepted the
            connection but never answered (rather than answering 502, as in
            test_bug_auth_panel_hid_failure_reason.py), the SSE stream never
            sent the HyP3 rows or ``done`` and the panel stayed on
            "checking..."; ``GET /api/auth-status?refresh=true`` never
            returned. Each panel open stranded more blocked worker threads.
Root cause: hyp3_sdk sends its login requests (Earthdata /oauth/authorize,
            then ASF cumulus /login) and /user with ``timeout=None``, and
            HyP3() accepts neither a timeout nor a session. The checks ran in
            ``asyncio.to_thread`` / a ThreadPoolExecutor and were awaited
            without any deadline. The fix runs each check in its own daemon
            thread with a deadline (``_CHECK_DEADLINE``): past it the row is
            service_unavailable ("No response ... within ..."), the late
            result is dropped, and stranded threads are capped
            (``_MAX_STRANDED_CHECKS``). /user also gets a transport timeout.

The stall is a fake authorize request blocked on an Event that is always
released, and every wait here is bounded, so on code without the deadline
these tests fail after a few seconds instead of hanging.
"""
from __future__ import annotations

import json
import threading
import time

import pytest

import _auth_fakes as fk
# Captured at import, before the api_client fixture replaces it.
from insarhub.app.routes.auth import _build_auth_status as _REAL_BUILD

BUG = {
    "id": "auth-panel-hangs-when-asf-stalls",
    "fixed_in": "unreleased",
    "area": "gui/auth",
}

DEADLINE = 1.0
BOUND = DEADLINE + 4.0


@pytest.fixture
def stalled_login(monkeypatch, tmp_path):
    import insarhub.app.routes.auth as auth

    net = fk.install_fake_auth_net(monkeypatch, tmp_path)
    net.write_netrc((fk.EDL_HOST, fk.USER, fk.PASSWORD))
    net.write_pool(*(f"{u}:{p}" for u, p in fk.POOL_USERS[:2]))
    # raising=False: on the old code these names do not exist, and the test
    # must fail on the hang, not on the monkeypatch.
    monkeypatch.setattr(auth, "_CHECK_DEADLINE", DEADLINE, raising=False)
    monkeypatch.setattr(auth, "_stranded", 0, raising=False)
    release = threading.Event()

    def stalled(req):
        release.wait(20)
        return fk.make_response(req, 401)

    net.authorize = stalled
    try:
        yield release
    finally:
        release.set()
        end = time.monotonic() + 10
        while getattr(auth, "_stranded", 0) and time.monotonic() < end:
            time.sleep(0.02)
        if hasattr(auth, "_stranded"):
            auth._stranded = 0


def _bounded(fn):
    box: dict = {}
    t = threading.Thread(target=lambda: box.setdefault("value", fn()), daemon=True)
    t.start()
    t.join(BOUND)
    assert not t.is_alive(), f"no answer within {BOUND} s while the HyP3 login stalled"
    return box["value"]


def _timed_out(account):
    return (account["error_kind"] == "service_unavailable"
            and "No response" in account["error_detail"] and "within" in account["error_detail"])


def test_auth_status_returns_timeout_rows_while_the_login_stalls(stalled_login, api_client, monkeypatch):
    import insarhub.app.routes.auth as auth

    # api_client replaces the builder with a static answer; use the real one.
    monkeypatch.setattr(auth, "_build_auth_status", _REAL_BUILD)
    try:
        response = _bounded(lambda: api_client.get("/api/auth-status", params={"refresh": True}))
    finally:
        stalled_login.set()
    assert response.status_code == 200
    body = response.json()
    assert all(_timed_out(a) for a in (body["hyp3"], *body["credit_pool"])), body


def test_stream_ends_with_done_while_the_login_stalls(stalled_login, api_client):
    def read():
        events = []
        with api_client.stream("GET", "/api/auth-status/stream") as r:
            for line in r.iter_lines():
                if line.startswith("data: "):
                    events.append(json.loads(line[len("data: "):]))
        return events

    try:
        events = _bounded(read)
    finally:
        stalled_login.set()
    types = [e["type"] for e in events]
    assert types[-1] == "done", types
    assert sorted(types) == sorted(["netrc", "main", "pool", "pool", "cds", "done"])
    assert all(_timed_out(e["data"]) for e in events if e["type"] in ("main", "pool")), events

