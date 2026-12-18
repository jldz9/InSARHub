"""Tier 2 -- how a credential check's thread is counted, started and abandoned.

Each check runs in its own daemon thread (``auth._CheckRun``) with its own
deadline. ``auth._stranded_count()`` is the number of check threads still
running past their deadline; at ``_MAX_STRANDED_CHECKS`` new checks are not
started. These tests pin what does and does not count:

* a check whose stream was closed (the browser closed the panel) is
  *detached*: it is not a timeout, and counts only once it outlives its own
  deadline, until its thread finishes;
* a thread that cannot start, or a saturated cap, still gives every row an
  answer and the stream its ``done``;
* the GUI server's startup check logs a failure by exception type only.

Everything runs under the hermetic ``_auth_fakes``; every wait is bounded.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading

import pytest

import _auth_fakes as fk
import insarhub.app.routes.auth as auth
import insarhub.app.state as state


@pytest.fixture
def net(monkeypatch, tmp_path):
    fake = fk.install_fake_auth_net(monkeypatch, tmp_path)
    fake.write_netrc((fk.EDL_HOST, fk.USER, fk.PASSWORD))
    fake.write_pool(*(f"{u}:{p}" for u, p in fk.POOL_USERS))
    monkeypatch.setattr(state, "_auth_cache", None)
    monkeypatch.setattr(auth, "_stranded", 0)
    yield fake
    assert not fake.unexpected, [c.url for c in fake.unexpected]


@pytest.fixture
def held_logins(net):
    """/oauth/authorize (every HyP3 login) blocks until released; always
    released at teardown, and the threads are given time to finish."""
    release = threading.Event()
    lock = threading.Lock()
    entered = [0]

    def authorize(req):
        with lock:
            entered[0] += 1
        release.wait(10)
        return fk.make_response(req, 302, {"Location": f"https://{fk.CUMULUS_HOST}/login?code={fk.OAUTH_CODE}"})

    net.authorize = authorize
    try:
        yield release, entered
    finally:
        release.set()
        fk.wait_until(lambda: not fk.auth_check_threads(), 10)
        auth._stranded = 0


HYP3_CHECKS = 1 + len(fk.POOL_USERS)


def _close_once_logins_are_in_flight(entered) -> bool:
    return fk.run_bounded(lambda: asyncio.run(fk.open_and_close_stream(
        lambda: entered[0] >= HYP3_CHECKS)), 10)


# ── F1: a closed stream is not a stall ───────────────────────────────────────

def test_closed_stream_with_healthy_checks_counts_nothing(held_logins):
    """Closing the stream while its logins run leaves the stranded count at 0,
    logs no timeout, and the next refresh really runs. If this fails, each
    panel close looks like a stall, and a few closes saturate the cap."""
    release, entered = held_logins
    log = fk.ListHandler()
    logging.getLogger("insarhub").addHandler(log)
    try:
        assert _close_once_logins_are_in_flight(entered), "sanity: logins in flight at close"
        assert auth._stranded_count() == 0
        release.set()
        assert fk.wait_until(lambda: not fk.auth_check_threads(), 10), fk.auth_check_threads()
        assert auth._stranded_count() == 0
        status = fk.run_bounded(auth._build_auth_status, 10)
    finally:
        logging.getLogger("insarhub").removeHandler(log)
    assert [m for m in log.messages() if "gave no answer" in m] == []
    assert all(a["error_kind"] is None for a in (status["hyp3"], *status["credit_pool"])), status


def test_detached_check_past_its_deadline_counts_until_it_finishes(held_logins, monkeypatch):
    """A detached check whose thread outlives its own deadline does count
    toward the cap -- it really is holding a thread and a socket -- and stops
    counting when it finishes. If the first assertion fails, closing the
    panel during a real stall strands threads without bound; if the last
    fails, the cap fills up for good."""
    # Each check's deadline starts when its thread starts. Everything up to the
    # first assertion (Earthdata answering, every HyP3 login entering
    # authorize, the stream closing, asyncio.run teardown, the run_bounded
    # join) must fit inside it, so it is generous for a starved 2-vCPU CI
    # runner; the logins are held for 10 s, well past it.
    deadline = 2.0
    monkeypatch.setattr(auth, "_CHECK_DEADLINE", deadline)
    release, entered = held_logins
    assert _close_once_logins_are_in_flight(entered)
    assert auth._stranded_count() == 0, "within its deadline a detached check does not count"
    assert fk.wait_until(lambda: auth._stranded_count() == HYP3_CHECKS, deadline + 6), auth._stranded_count()
    release.set()
    assert fk.wait_until(lambda: auth._stranded_count() == 0, 10), auth._stranded_count()


# ── F8: a check thread that cannot start ─────────────────────────────────────

def test_stream_ends_with_done_when_check_threads_cannot_start(net, monkeypatch):
    """``Thread.start`` raising (``RuntimeError: can't start new thread``)
    becomes each row's error, and the stream still ends with ``done``. If
    this fails, a process at its thread limit leaves the panel on
    "checking..." forever."""
    real_start = threading.Thread.start

    def start(self):
        if self.name.startswith("insarhub-auth-check-"):
            raise RuntimeError("can't start new thread")
        return real_start(self)

    monkeypatch.setattr(threading.Thread, "start", start)
    events = fk.run_bounded(lambda: asyncio.run(fk.read_stream()), 10)
    types = [e["type"] for e in events]
    assert types[-1] == "done", types
    assert sorted(types) == sorted(["netrc", "main", "cds", "done", *["pool"] * len(fk.POOL_USERS)])
    main = next(e for e in events if e["type"] == "main")["data"]
    assert "The account check failed unexpectedly (RuntimeError)" in main["error_detail"], main
    assert all("(RuntimeError)" in e["data"]["error_detail"] for e in events if e["type"] == "pool")

    status = fk.run_bounded(auth._build_auth_status, 10)
    assert "(RuntimeError)" in status["hyp3"]["error_detail"], status
    assert net.calls == []


# ── Saturation says what happened ────────────────────────────────────────────

@pytest.mark.parametrize("via", ["build", "stream"])
def test_saturated_rows_say_the_check_was_not_started(net, monkeypatch, via):
    """At the cap nothing is contacted, and the rows say the checks were not
    started -- not that Earthdata or HyP3 failed to answer. If this fails,
    the panel blames a service that was never asked."""
    monkeypatch.setattr(auth, "_stranded", auth._MAX_STRANDED_CHECKS)
    if via == "build":
        status = fk.run_bounded(auth._build_auth_status, 5)
        earthdata_detail, accounts = status["earthdata_detail"], [status["hyp3"], *status["credit_pool"]]
    else:
        events = fk.run_bounded(lambda: asyncio.run(fk.read_stream()), 5)
        earthdata_detail = next(e for e in events if e["type"] == "netrc")["earthdata_detail"]
        accounts = [e["data"] for e in events if e["type"] in ("main", "pool")]
    assert "was not started" in earthdata_detail, earthdata_detail
    assert len(accounts) == HYP3_CHECKS
    for account in accounts:
        assert account["error"] == "Check not started: too many earlier checks still running", account
        assert account["error_kind"] == "service_unavailable"
    assert net.calls == []


# ── The GUI server's startup check ───────────────────────────────────────────

def test_startup_check_failure_logs_one_warning_by_type_and_task_is_held_until_done(net, monkeypatch):
    """When the startup hook's refresh_auth_cache() raises, the server logs
    exactly one warning naming the exception type and none of its message
    (which may carry a credential), and holds a reference to the task until
    it is done, then drops it. If this fails, the startup check can be
    garbage-collected mid-run or die unseen, or a secret reaches the log."""
    from fastapi.testclient import TestClient

    import insarhub.app.api as api

    class StartupCheckExploded(RuntimeError):
        pass

    started, release = threading.Event(), threading.Event()

    async def refresh():
        started.set()
        await asyncio.to_thread(release.wait, 5)
        raise StartupCheckExploded(f"startup boom {fk.PASSWORD} {fk.OAUTH_CODE}")

    monkeypatch.setattr(auth, "refresh_auth_cache", refresh)
    log = fk.ListHandler()
    logging.getLogger("insarhub").addHandler(log)
    try:
        with TestClient(api.app) as client:
            assert started.wait(5), "the startup hook did not run the check"
            pending = [t for t in api._startup_tasks if not t.done()]
            assert len(pending) == 1, "the running startup task must be referenced"
            release.set()
            assert fk.wait_until(lambda: pending[0].done(), 5)
            assert fk.wait_until(lambda: pending[0] not in api._startup_tasks, 5), "done task not dropped"
            assert client.get("/api/health").status_code == 200
    finally:
        release.set()
        logging.getLogger("insarhub").removeHandler(log)

    warnings = [r for r in log.records if r.levelno == logging.WARNING and r.name == "insarhub.app.api"]
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
    text = warnings[0].getMessage()
    assert "StartupCheckExploded" in text, text
    assert "startup boom" not in text and fk.leaked(text) == [], text
    assert json.dumps(state._auth_cache) == "null", "a failed startup check must not publish"
