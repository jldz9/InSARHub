"""Tier 2 -- the GUI's credential panel reports *why* a check failed, and leaks nothing.

``insarhub.app.routes.auth`` backs the Credentials panel: ``/api/auth-status``
and its SSE twin ``/api/auth-status/stream``. Every account result carries an
``error_kind`` the frontend switches on (invalid_credentials |
service_unavailable | no_credentials | unknown) plus a readable
``error_detail``; the Earthdata row now reflects a real login, not the mere
presence of a ``~/.netrc`` line.

Nothing here touches the network or the user's files: ``_auth_fakes`` replaces
``requests.adapters.HTTPAdapter.send`` (so the real hyp3_sdk login and requests'
redirect handling still run) and points every credential file into tmp_path.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time

import pytest
import requests

import _auth_fakes as fk
import insarhub.app.routes.auth as auth
import insarhub.app.state as state

# The api_client fixture swaps _build_auth_status for a static answer; the
# privacy and cache tests need the real one alongside the client.
REAL_BUILD_AUTH_STATUS = auth._build_auth_status

ACCOUNT_KINDS = {"invalid_credentials", "service_unavailable", "no_credentials", "unknown"}
EARTHDATA_STATUSES = {"ok", *ACCOUNT_KINDS}


@pytest.fixture
def net(monkeypatch, tmp_path):
    fake = fk.install_fake_auth_net(monkeypatch, tmp_path)
    yield fake
    assert not fake.unexpected, f"requests to unmodelled hosts: {[c.url for c in fake.unexpected]}"


def _netrc_ok(net, password: str = fk.PASSWORD) -> None:
    net.write_netrc((fk.EDL_HOST, fk.USER, password))


def _assert_failure_shape(result: dict) -> None:
    assert set(result) == {"username", "error", "error_kind", "error_detail"}, result
    assert result["error_kind"] in ACCOUNT_KINDS, result
    assert isinstance(result["error"], str) and result["error"].strip(), result
    assert isinstance(result["error_detail"], str) and result["error_detail"].strip(), result


# Each entry: (id, how to configure the fake, expected kind, substrings of the detail).
HYP3_FAILURES = [
    ("cumulus-502", dict(cumulus=502), "service_unavailable", ["HTTP 502", "ASF login service"]),
    ("earthdata-401", dict(valid=set()), "invalid_credentials", ["Earthdata"]),
    ("connect-timeout", dict(authorize=requests.ConnectTimeout("connect timed out")),
     "service_unavailable", ["Timed out", "Earthdata Login"]),
    ("read-timeout", dict(authorize=requests.ReadTimeout("read timed out")),
     "service_unavailable", ["Timed out", "Earthdata Login"]),
    ("cumulus-refused", dict(cumulus="refused"), "service_unavailable",
     ["Could not connect", "ASF login service"]),
    ("eula", dict(authorize="eula"), "unknown",
     ["EULA", f"https://{fk.EDL_HOST}/eula/accept"]),
]


# ── HyP3 account classification ──────────────────────────────────────────────

@pytest.mark.parametrize("account", ["netrc", "pool"])
@pytest.mark.parametrize("case", HYP3_FAILURES, ids=[c[0] for c in HYP3_FAILURES])
def test_hyp3_failure_is_classified_with_a_readable_detail(net, case, account):
    """Each way the HyP3 login can fail maps to its own error_kind and a
    sentence naming the service. If this fails, the panel goes back to showing
    a bare "error" -- the ASF cumulus 502 outage looked exactly like a wrong
    password -- or names the wrong culprit."""
    _, knobs, kind, detail_parts = case
    for k, v in knobs.items():
        setattr(net, k, v)
    _netrc_ok(net)

    if account == "netrc":
        result = auth._check_hyp3_account()
    else:
        result = auth._check_hyp3_account(*fk.POOL_USERS[0])

    _assert_failure_shape(result)
    assert result["error_kind"] == kind, result
    for part in detail_parts:
        assert part in result["error_detail"], (part, result)
    assert result["username"] == (fk.USER if account == "netrc" else fk.POOL_USERS[0][0])


def test_cumulus_502_is_read_from_the_failed_response_without_a_second_request(net):
    """The kind comes from the response hyp3_sdk's AuthenticationError carries
    on its exception chain. If this fails, every account check makes an extra
    round-trip -- during an outage, one more hit per pool account on the very
    endpoint that is down."""
    net.cumulus = 502
    _netrc_ok(net)
    result = auth._check_hyp3_account()
    assert result["error_kind"] == "service_unavailable"
    assert len(net.calls_to(fk.EDL_HOST, "/oauth/authorize")) == 1
    assert len(net.calls_to(fk.CUMULUS_HOST)) == 1
    assert len(net.calls) == 2, [c.url for c in net.calls]


@pytest.mark.parametrize("netrc_text", [None, "machine dataspace.copernicus.eu login x password y\n"],
                         ids=["no-netrc-file", "no-earthdata-entry"])
def test_hyp3_main_account_without_a_netrc_entry_is_no_credentials_and_offline(net, netrc_text):
    """No Earthdata entry is reported as no_credentials without any request.
    If this fails, a fresh install either fires an anonymous login at
    Earthdata or shows "invalid credentials" to a user who has none yet."""
    if netrc_text is not None:
        net.netrc.write_text(netrc_text)
    result = auth._check_hyp3_account()
    _assert_failure_shape(result)
    assert result["error_kind"] == "no_credentials"
    assert net.calls == []


def test_hyp3_incomplete_netrc_entry_is_no_credentials(net):
    """A 'machine urs.earthdata.nasa.gov' line with no password is
    no_credentials and says the entry is incomplete. If this fails, a
    half-written ~/.netrc reads as "no entry" and the user goes looking for
    a line that is already there."""
    net.write_netrc((fk.EDL_HOST, fk.USER, None))
    result = auth._check_hyp3_account()
    assert result["error_kind"] == "no_credentials"
    assert "incomplete" in result["error_detail"]
    assert net.calls == []


def test_hyp3_success_has_credits_and_no_error(net):
    """A good login returns credits, error_kind None and no ``error`` key, from
    exactly one /user call. If this fails, a working account shows as broken,
    or the check doubles its HyP3 API traffic."""
    _netrc_ok(net)
    result = auth._check_hyp3_account()
    assert result == {
        "username": fk.USER, "credits_remaining": 7500, "credits_per_month": 10000,
        "error_kind": None, "error_detail": None,
    }
    assert len(net.calls_to(fk.HYP3_HOST, "/user")) == 1


def test_pool_line_without_a_password_is_no_credentials_and_offline(net):
    """``user:`` in ~/.credit_pool is reported as no_credentials, and that
    account makes no request. If this fails, the pool row shows a login
    failure (or worse, logs in with the ~/.netrc account instead)."""
    _netrc_ok(net)
    net.write_pool(f"{fk.POOL_USERS[0][0]}:{fk.POOL_USERS[0][1]}", "lonely_user:")
    status = REAL_BUILD_AUTH_STATUS()
    pool = status["credit_pool"]
    assert [a["username"] for a in pool] == [fk.POOL_USERS[0][0], "lonely_user"]
    assert pool[0]["error_kind"] is None
    _assert_failure_shape(pool[1])
    assert pool[1]["error_kind"] == "no_credentials"
    # Two HyP3 logins (main + pool_alpha), never one for lonely_user.
    assert len(net.calls_to(fk.EDL_HOST, "/oauth/authorize")) == 2
    assert {c.basic_auth[0] for c in net.calls_to(fk.EDL_HOST, "/oauth/authorize")} == {
        fk.USER, fk.POOL_USERS[0][0]}


@pytest.mark.parametrize("probe_status, kind", [
    (302, "unknown"), (401, "invalid_credentials"), (503, "service_unavailable"),
])
def test_fallback_probe_is_one_bounded_request_that_stops_at_the_redirect(net, monkeypatch, probe_status, kind):
    """When hyp3_sdk's AuthenticationError carries no response, one probe of
    Earthdata's authorize URL classifies it: bounded by a timeout and never
    following the redirect to ASF. If this fails, the fallback either hangs,
    or hits the shared ASF endpoint once per pool account during an outage."""
    import hyp3_sdk
    from hyp3_sdk.exceptions import AuthenticationError

    def no_response(*a, **kw):
        raise AuthenticationError(
            "Was not able to authenticate with username and password provided\n"
            "This could be due to invalid credentials or a connection error.")

    monkeypatch.setattr(hyp3_sdk, "HyP3", no_response)
    net.authorize = lambda req: fk.make_response(
        req, probe_status, {"Location": f"https://{fk.CUMULUS_HOST}/login?code={fk.OAUTH_CODE}"})
    result = auth._check_hyp3_account(*fk.POOL_USERS[0])
    _assert_failure_shape(result)
    assert result["error_kind"] == kind, result
    assert len(net.calls) == 1 and net.calls[0].path == "/oauth/authorize"
    assert net.calls[0].kwargs["timeout"] == auth._HTTP_TIMEOUT
    assert net.calls[0].basic_auth == fk.POOL_USERS[0]


# ── Earthdata Login check ────────────────────────────────────────────────────

@pytest.mark.parametrize("answer, status", [
    (200, "ok"),
    (401, "invalid_credentials"),
    (503, "service_unavailable"),
    (502, "service_unavailable"),
    (429, "service_unavailable"),
    (403, "unknown"),
    (requests.ConnectTimeout("connect timed out"), "service_unavailable"),
    (requests.ReadTimeout("read timed out"), "service_unavailable"),
    (requests.ConnectionError("connection refused"), "service_unavailable"),
], ids=["200", "401", "503", "502", "429", "403", "connect-timeout", "read-timeout", "refused"])
def test_earthdata_check_maps_the_login_answer(net, answer, status):
    """GET /api/users/tokens decides the Earthdata row. If this fails, the row
    turns green for a rejected password, or red-as-"wrong password" during an
    Earthdata outage."""
    net.edl_tokens = answer
    _netrc_ok(net)
    result = auth._check_earthdata()
    assert result["status"] == status, result
    assert isinstance(result["detail"], str) and result["detail"].strip()
    assert len(net.calls) == 1


def test_earthdata_check_without_an_entry_is_no_credentials_and_offline(net):
    """If this fails, a fresh install sends a credential-less request or
    reports "invalid" instead of "not set up"."""
    net.netrc.write_text("machine dataspace.copernicus.eu login x password y\n")
    assert auth._check_earthdata()["status"] == "no_credentials"
    net.netrc.unlink()
    assert auth._check_earthdata()["status"] == "no_credentials"
    assert net.calls == []


def test_earthdata_check_sends_the_netrc_credentials_explicitly(net, monkeypatch, tmp_path):
    """The credentials come from InSARHub's ~/.netrc, passed as auth=, not from
    requests' own netrc fallback. Here requests' fallback (``$NETRC``) points
    at a decoy file with other credentials; the request must carry the real
    ones. If this fails, the check can authenticate with a file the GUI never
    shows or edits."""
    decoy = tmp_path / "decoy_netrc"
    decoy.write_text(f"machine {fk.EDL_HOST}\n    login decoy\n    password decoy-pw\n")
    monkeypatch.setenv("NETRC", str(decoy))
    _netrc_ok(net)
    assert auth._check_earthdata()["status"] == "ok"
    assert net.calls[0].basic_auth == (fk.USER, fk.PASSWORD)


def test_earthdata_check_never_reads_the_token_list(net):
    """The endpoint's body lists the user's tokens. It is streamed, closed
    unread, never followed through a redirect, and bounded by a timeout. If
    this fails, Earthdata tokens get pulled into InSARHub's process memory (or
    a stalled server hangs the panel)."""
    _netrc_ok(net)
    assert auth._check_earthdata()["status"] == "ok"
    (call,) = net.calls
    assert call.kwargs["stream"] is True
    assert call.kwargs["timeout"] == auth._HTTP_TIMEOUT
    assert call.response.raw.reads == 0, "the token-list body was read"
    assert call.response.raw.closed, "the streamed response was not closed"


def test_earthdata_check_does_not_follow_redirects(net):
    """A redirect is reported as-is (unknown), not followed to wherever it
    points. If this fails, the check could end up authenticating against, or
    reading a body from, a page other than the tokens API."""
    _netrc_ok(net)
    net.edl_tokens = lambda req: fk.make_response(req, 302, {"Location": f"https://{fk.EDL_HOST}/home"})
    assert auth._check_earthdata()["status"] == "unknown"
    assert len(net.calls) == 1


def test_build_auth_status_earthdata_row_reflects_a_real_login(net):
    """earthdata_connected is true only for an accepted login. If this fails,
    the row shows a check mark because a ~/.netrc line exists -- what it did
    during the cumulus outage, with a password that had never been tried."""
    _netrc_ok(net)
    net.valid = set()
    status = REAL_BUILD_AUTH_STATUS()
    assert status["earthdata_status"] == "invalid_credentials"
    assert status["earthdata_connected"] is False
    net.valid = {(fk.USER, fk.PASSWORD)}
    status = REAL_BUILD_AUTH_STATUS()
    assert status["earthdata_status"] == "ok"
    assert status["earthdata_connected"] is True


# ── Privacy ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text, secret, must_not_contain", [
    (f"login failed for {fk.PASSWORD}", fk.PASSWORD, [fk.PASSWORD]),
    (f"Max retries exceeded with url: /login?code={fk.OAUTH_CODE} (Caused by X)", None, [fk.OAUTH_CODE]),
    ("GET /cb?state=S7A7E&token=T0KEN&x=1&access_token=AT0K&refresh_token=RT0K&password=PW",
     None, ["S7A7E", "T0KEN", "AT0K", "RT0K", "=PW"]),
    (f"https://{fk.USER}:{fk.PASSWORD}@urs.earthdata.nasa.gov/x", None, [fk.PASSWORD, f"{fk.USER}:"]),
])
def test_scrub_removes_secrets(text, secret, must_not_contain):
    """If this fails, a password, OAuth code or token reaches the browser via
    an error message."""
    out = auth._scrub(text, secret)
    for s in must_not_contain:
        assert s not in out, out


def test_scrub_caps_message_length():
    """If this fails, a multi-kilobyte HTML error page ends up in the panel."""
    assert len(auth._scrub("x" * 5000)) == 500


PRIVACY_CASES = [
    ("cumulus-502", dict(cumulus=502)),
    ("cumulus-refused", dict(cumulus="refused")),
    ("earthdata-401", dict(valid=set())),
    ("timeout", dict(authorize=requests.ConnectTimeout("timed out"), edl_tokens=requests.ConnectTimeout("t"))),
    ("eula", dict(authorize="eula")),
    ("success", dict()),
]


def _read_events(client, timeout: float = 30) -> list[dict]:
    """Read the whole SSE stream through the TestClient, as the browser does.

    The join deadline reports a stream that never ends, but a wedged generator
    can still hang the TestClient's teardown afterwards; tests whose failure
    mode is a hang use :func:`_run_stream_bounded` instead.
    """
    box: dict = {}

    def run():
        try:
            events = []
            with client.stream("GET", "/api/auth-status/stream") as r:
                assert r.status_code == 200
                for line in r.iter_lines():
                    if line.startswith("data: "):
                        events.append(json.loads(line[len("data: "):]))
            box["events"] = events
        except BaseException as e:  # surfaced below
            box["error"] = e

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    assert not t.is_alive(), f"the auth-status stream did not finish within {timeout}s"
    if "error" in box:
        raise box["error"]
    return box["events"]


@pytest.mark.parametrize("case", PRIVACY_CASES, ids=[c[0] for c in PRIVACY_CASES])
def test_no_password_or_oauth_code_reaches_any_output(net, api_client, case):
    """Neither a password nor the one-time OAuth ``code=`` (which rides in the
    cumulus redirect URL and in urllib3's connection-error text) appears in
    /api/auth-status, the SSE events, or the cached status. If this fails,
    credentials are sent to the browser and kept in process state."""
    _, knobs = case
    for k, v in knobs.items():
        setattr(net, k, v)
    _netrc_ok(net)
    net.write_pool(*(f"{u}:{p}" for u, p in fk.POOL_USERS))

    built = REAL_BUILD_AUTH_STATUS()
    events = _read_events(api_client)
    cache = state._auth_cache

    if case[0] in ("cumulus-502", "cumulus-refused", "success"):
        # Sanity: the secret was really in play, so "not leaked" means something.
        assert any(fk.OAUTH_CODE in c.url for c in net.calls_to(fk.CUMULUS_HOST))
    assert fk.leaked(built) == [], built
    assert fk.leaked(events) == [], events
    assert fk.leaked(cache) == [], cache


def test_refused_connection_keeps_a_scrubbed_raw_error(net):
    """The raw ``error`` is kept for debugging, with the OAuth code redacted
    rather than the whole message dropped. If this fails, either the code leaks
    or the raw text a maintainer needs is gone."""
    net.cumulus = "refused"
    _netrc_ok(net)
    result = auth._check_hyp3_account()
    assert fk.OAUTH_CODE not in result["error"]
    assert "code=<redacted>" in result["error"]
    assert "Connection refused" in result["error"]


# ── SSE stream ───────────────────────────────────────────────────────────────

def _types(events):
    return [e["type"] for e in events]


def _run_stream_bounded(timeout: float = 15) -> list[dict]:
    """Drive the endpoint's generator on a fresh event loop, with a deadline.

    Used where the failure mode *is* a stream that never ends: through the
    TestClient, a stuck generator also wedges the client's teardown, so the
    test would hang instead of failing. Here the deadline cancels it cleanly.
    """
    events: list[dict] = []

    async def consume():
        response = await auth.stream_auth_status()
        async for chunk in response.body_iterator:
            text = chunk if isinstance(chunk, str) else chunk.decode()
            for line in text.splitlines():
                if line.startswith("data: "):
                    events.append(json.loads(line[len("data: "):]))

    async def main():
        try:
            await asyncio.wait_for(consume(), timeout)
            return True
        except asyncio.TimeoutError:
            return False

    finished = asyncio.run(main())
    assert finished, (f"the auth-status stream did not end within {timeout}s; "
                      f"events so far: {[e['type'] for e in events]}")
    return events


def test_stream_ends_with_done_even_when_every_check_raises(net, monkeypatch):
    """Each check that raises still posts its one event, and the stream ends
    with ``done``. If this fails, one crashing check leaves the panel stuck on
    "checking..." forever (the generator waits for an event that never comes)."""
    def boom(*a, **kw):
        raise RuntimeError(f"boom {fk.PASSWORD}")

    for name in ("_check_earthdata", "_check_cdse_connected", "_check_cds_connected", "_check_hyp3_account"):
        monkeypatch.setattr(auth, name, boom)
    monkeypatch.setattr(state, "_auth_cache", None)
    net.write_pool(*(f"{u}:{p}" for u, p in fk.POOL_USERS[:2]))

    events = _run_stream_bounded()
    assert _types(events)[-1] == "done"
    assert sorted(_types(events)) == sorted(["netrc", "main", "pool", "pool", "cds", "done"])
    netrc = next(e for e in events if e["type"] == "netrc")
    assert netrc["earthdata_status"] == "unknown" and netrc["earthdata_connected"] is False
    assert netrc["cdse_connected"] is False
    for e in events:
        if e["type"] in ("main", "pool"):
            assert e["data"]["error_kind"] == "unknown" and e["data"]["error_detail"]
    assert next(e for e in events if e["type"] == "cds")["data"] == {"connected": False}
    assert fk.leaked(events) == []
    assert [a["username"] for a in state._auth_cache["credit_pool"]] == [u for u, _ in fk.POOL_USERS[:2]]


def test_stream_event_shapes_and_rules(net, api_client):
    """One ``netrc`` event (flat, carrying the *real* Earthdata result), one
    ``main``, one ``pool`` per pool line, one ``cds``, and ``done`` exactly once,
    last. If this fails, the panel's event handler misses a row or the
    Earthdata row is filled from something other than the login check."""
    _netrc_ok(net)
    net.valid = set(fk.POOL_USERS)  # ~/.netrc password rejected; pool accounts fine
    net.write_pool(*(f"{u}:{p}" for u, p in fk.POOL_USERS))

    events = _read_events(api_client)
    types = _types(events)
    assert types.count("done") == 1 and types[-1] == "done"
    assert sorted(types[:-1]) == sorted(["netrc", "main", "cds", *["pool"] * len(fk.POOL_USERS)])

    netrc = next(e for e in events if e["type"] == "netrc")
    assert set(netrc) == {"type", "earthdata_connected", "earthdata_status", "earthdata_detail",
                          "cdse_connected", "credit_pool_exists"}
    assert netrc["earthdata_status"] == "invalid_credentials"
    assert netrc["earthdata_connected"] is False
    assert netrc["credit_pool_exists"] is True

    for e in events[:-1]:
        if e["type"] != "netrc":
            assert set(e) == {"type", "data"}, e
    main = next(e for e in events if e["type"] == "main")["data"]
    assert main["error_kind"] == "invalid_credentials"
    pools = [e["data"] for e in events if e["type"] == "pool"]
    assert {p["username"] for p in pools} == {u for u, _ in fk.POOL_USERS}
    assert all(p["error_kind"] is None for p in pools)


def test_stream_events_arrive_in_completion_order(net, api_client, monkeypatch):
    """Events are sent as checks finish, not in a fixed order: here the CDS
    check is made to finish before the main HyP3 check starts, so ``cds`` must
    precede ``main``. If this fails, a slow HyP3 login holds back rows that
    are already known."""
    cds_done = threading.Event()
    real_cds, real_hyp3 = auth._check_cds_connected, auth._check_hyp3_account

    def cds():
        try:
            return real_cds()
        finally:
            cds_done.set()

    def hyp3(u=None, p=None):
        if u is None:
            assert cds_done.wait(10), "cds check never finished"
        return real_hyp3(u, p)

    monkeypatch.setattr(auth, "_check_cds_connected", cds)
    monkeypatch.setattr(auth, "_check_hyp3_account", hyp3)
    _netrc_ok(net)
    types = _types(_read_events(api_client))
    assert types.index("cds") < types.index("main"), types


def test_stream_refreshes_the_cache_with_pool_accounts_in_file_order(net, api_client, monkeypatch):
    """After the stream, state._auth_cache holds the assembled result (same
    keys as /api/auth-status) with pool accounts in ~/.credit_pool order, even
    though they finished in reverse. If this fails, /api/auth-status disagrees
    with what the panel just showed, or the pool rows reshuffle on reload."""
    users = [u for u, _ in fk.POOL_USERS]
    finished = {u: threading.Event() for u in users}
    real_hyp3 = auth._check_hyp3_account

    def hyp3(u=None, p=None):
        if u in users:
            i = users.index(u)
            if i + 1 < len(users):  # each waits for the one after it: reverse order
                assert finished[users[i + 1]].wait(10)
            try:
                return real_hyp3(u, p)
            finally:
                finished[u].set()
        return real_hyp3(u, p)

    monkeypatch.setattr(auth, "_check_hyp3_account", hyp3)
    _netrc_ok(net)
    net.cumulus = 502
    net.write_pool(*(f"{u}:{p}" for u, p in fk.POOL_USERS))

    events = _read_events(api_client)
    streamed = [e["data"]["username"] for e in events if e["type"] == "pool"]
    assert streamed == users[::-1], "sanity: the pool did not finish in reverse"

    cache = state._auth_cache
    assert [a["username"] for a in cache["credit_pool"]] == users
    assert set(cache) == set(REAL_BUILD_AUTH_STATUS())
    netrc = next(e for e in events if e["type"] == "netrc")
    for key in ("earthdata_connected", "earthdata_status", "earthdata_detail",
                "cdse_connected", "credit_pool_exists"):
        assert cache[key] == netrc[key], key
    assert cache["hyp3"] == next(e for e in events if e["type"] == "main")["data"]
    assert cache["hyp3"]["error_kind"] == "service_unavailable"
    assert cache["cds_connected"] is False


@pytest.mark.parametrize("check", ["_check_cdse_connected", "_check_earthdata", "_check_cds_connected",
                                   "_check_hyp3_account"])
def test_a_slow_check_does_not_block_the_event_loop(net, api_client, monkeypatch, check):
    """While one check is stuck mid-request, the server still answers other
    requests. The old stream called the CDSE check inline, freezing the whole
    GUI for up to 10 s on every panel open. If this fails, a check runs on the
    event loop again.

    The slow check waits on an Event (not a sleep), and the test always
    releases it, so a regression fails in ~3 s instead of hanging."""
    started, release = threading.Event(), threading.Event()
    real = getattr(auth, check)

    def slow(*a, **kw):
        started.set()
        release.wait(15)
        return real(*a, **kw)

    monkeypatch.setattr(auth, check, slow)
    _netrc_ok(net)

    box: dict = {}
    stream = threading.Thread(target=lambda: box.setdefault("events", _read_events(api_client)), daemon=True)
    stream.start()
    try:
        assert started.wait(10), f"{check} never started"
        health_done = threading.Event()

        def health():
            box["health"] = api_client.get("/api/health").status_code
            health_done.set()

        t0 = time.monotonic()
        threading.Thread(target=health, daemon=True).start()
        answered = health_done.wait(3)
        elapsed = time.monotonic() - t0
    finally:
        release.set()
    stream.join(20)
    assert answered, f"/api/health was blocked while {check} was running"
    assert box["health"] == 200 and elapsed < 3
    assert box["events"][-1]["type"] == "done"


def test_build_auth_status_survives_a_check_that_raises(net):
    """/api/auth-status must answer even when one check crashes, the same
    guarantee the SSE stream gives. If this fails, a single unreadable
    credential file blanks the whole Credentials panel."""
    _netrc_ok(net)
    net.cdsapirc.write_bytes(b"url: https://cds.climate.copernicus.eu/api\nkey: \xff\xfe\n")
    status = REAL_BUILD_AUTH_STATUS()
    assert status["cds_connected"] is False
    assert status["hyp3"]["error_kind"] is None



# ── One failing or stalled check never takes the panel down ─────────────────
#
# Each check runs in its own daemon thread (auth._CheckRun) with an error guard
# and a deadline (auth._CHECK_DEADLINE). A check that raises becomes its own
# errored row; a check that does not answer becomes a service_unavailable row
# after the deadline, and its thread is left "stranded" until the socket
# returns. Stranded threads are capped at auth._MAX_STRANDED_CHECKS.

SHORT_DEADLINE = 1.0
SLACK = 4.0          # generous: a regression waits for the release, ~15 s


@pytest.fixture
def stranded_reset(monkeypatch):
    """Start from zero stranded checks and put it back afterwards."""
    monkeypatch.setattr(auth, "_stranded", 0)
    yield
    auth._stranded = 0


@pytest.fixture
def stall(net, monkeypatch, stranded_reset):
    """Earthdata's /oauth/authorize (the first HyP3 login request) hangs until
    released. Always released at teardown, and the stranded threads are given
    time to finish, so no test can leave a thread blocked."""
    monkeypatch.setattr(auth, "_CHECK_DEADLINE", SHORT_DEADLINE)
    release = threading.Event()
    entered = threading.Event()

    def stalled(req):
        entered.set()
        release.wait(15)
        return fk.make_response(req, 401)

    net.authorize = stalled
    _netrc_ok(net)
    net.write_pool(*(f"{u}:{p}" for u, p in fk.POOL_USERS[:2]))
    try:
        yield release
    finally:
        release.set()
        _wait_until(lambda: auth._stranded == 0, 10)


def _wait_until(cond, timeout: float) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


def _bounded(fn, timeout: float):
    """Run fn in a daemon thread; fail (not hang) if it does not return in time."""
    box: dict = {}

    def run():
        try:
            box["value"] = fn()
        except BaseException as e:  # surfaced below
            box["error"] = e

    t = threading.Thread(target=run, daemon=True)
    t0 = time.monotonic()
    t.start()
    t.join(timeout)
    assert not t.is_alive(), f"did not return within {timeout:.1f} s"
    if "error" in box:
        raise box["error"]
    return box["value"], time.monotonic() - t0


def _assert_timed_out(account: dict) -> None:
    assert account["error_kind"] == "service_unavailable", account
    assert "No response" in account["error_detail"] and "within" in account["error_detail"], account


@pytest.mark.skipif(os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="needs POSIX permissions and a non-root user")
def test_unreadable_cdsapirc_errors_only_the_cds_row(net, stranded_reset):
    """A ~/.cdsapirc the user cannot read turns only the CDS row off; every
    other row and key is still there. If this fails, one unreadable file is
    an HTTP 500 for the whole Credentials panel."""
    _netrc_ok(net)
    net.cdsapirc.write_text("url: https://cds.climate.copernicus.eu/api\nkey: abc\n")
    net.cdsapirc.chmod(0)
    try:
        status = REAL_BUILD_AUTH_STATUS()
    finally:
        net.cdsapirc.chmod(0o600)
    assert status["cds_connected"] is False
    assert status["earthdata_status"] == "ok"
    assert status["hyp3"]["error_kind"] is None
    assert set(status) == {"earthdata_connected", "earthdata_status", "earthdata_detail",
                           "cdse_connected", "cds_connected", "hyp3", "credit_pool",
                           "credit_pool_exists"}


@pytest.mark.parametrize("target", ["_check_earthdata", "pool", "_check_cds_connected",
                                    "_check_cdse_connected"])
def test_a_check_that_raises_errors_only_its_row_and_names_only_the_type(net, monkeypatch,
                                                                         stranded_reset, target):
    """One check raising leaves the full shape; its row says which exception
    TYPE occurred and never its message (which may carry a password). If this
    fails, one crash blanks the panel, or a secret in an exception message
    reaches the browser."""
    _netrc_ok(net)
    net.write_pool(*(f"{u}:{p}" for u, p in fk.POOL_USERS[:2]))
    secret_message = f"boom {fk.PASSWORD} {fk.OAUTH_CODE}"

    class CheckExploded(RuntimeError):
        pass

    if target == "pool":
        real = auth._check_hyp3_account
        bad_user = fk.POOL_USERS[1][0]

        def hyp3(u=None, p=None):
            if u == bad_user:
                raise CheckExploded(secret_message)
            return real(u, p)
        monkeypatch.setattr(auth, "_check_hyp3_account", hyp3)
    else:
        def boom(*a, **k):
            raise CheckExploded(secret_message)
        monkeypatch.setattr(auth, target, boom)

    status = REAL_BUILD_AUTH_STATUS()

    assert fk.leaked(status) == [] and "boom" not in json.dumps(status), status
    assert status["hyp3"]["error_kind"] is None
    if target == "_check_earthdata":
        assert status["earthdata_status"] == "unknown" and status["earthdata_connected"] is False
        assert "CheckExploded" in status["earthdata_detail"]
    else:
        assert status["earthdata_status"] == "ok"
    if target == "pool":
        good, bad = status["credit_pool"]
        assert good["error_kind"] is None
        assert bad["username"] == bad_user and bad["error_kind"] == "unknown"
        assert "CheckExploded" in bad["error_detail"] and bad["error"] == "CheckExploded"
    else:
        assert [a["error_kind"] for a in status["credit_pool"]] == [None, None]
    if target == "_check_cds_connected":
        assert status["cds_connected"] is False
    if target == "_check_cdse_connected":
        assert status["cdse_connected"] is False


def test_stalled_login_build_returns_after_the_deadline(stall):
    """Earthdata's authorize never answers: _build_auth_status() returns after
    the deadline with every HyP3 account service_unavailable ("No response ...
    within ..."), and the Earthdata row (a different endpoint) still answers.
    If this fails, a stalled ASF/Earthdata login hangs /api/auth-status."""
    status, elapsed = _bounded(REAL_BUILD_AUTH_STATUS, SHORT_DEADLINE + SLACK)
    assert elapsed >= SHORT_DEADLINE * 0.9
    for account in (status["hyp3"], *status["credit_pool"]):
        _assert_timed_out(account)
    assert [a["username"] for a in status["credit_pool"]] == [u for u, _ in fk.POOL_USERS[:2]]
    assert status["earthdata_status"] == "ok"


def test_stalled_login_refresh_route_returns_and_late_results_are_dropped(stall, api_client,
                                                                         monkeypatch):
    """GET /api/auth-status?refresh=true returns the timeout rows within the
    deadline. When the stalled logins finally answer (here: a 401), the late
    results change nothing in the cache, and the stranded-thread count goes
    back to 0. If this fails, the route hangs, a stale thread overwrites what
    the panel shows, or stranded threads leak toward the saturation cap."""
    monkeypatch.setattr(auth, "_build_auth_status", REAL_BUILD_AUTH_STATUS)
    response, _ = _bounded(lambda: api_client.get("/api/auth-status", params={"refresh": True}),
                           SHORT_DEADLINE + SLACK)
    assert response.status_code == 200
    body = response.json()
    for account in (body["hyp3"], *body["credit_pool"]):
        _assert_timed_out(account)
    assert auth._stranded == 1 + len(body["credit_pool"]), "sanity: the stalled checks are stranded"
    cached = json.dumps(state._auth_cache, sort_keys=True)

    stall.set()
    assert _wait_until(lambda: auth._stranded == 0, 10), f"{auth._stranded} checks still stranded"
    assert json.dumps(state._auth_cache, sort_keys=True) == cached
    assert state._auth_cache["hyp3"]["error_kind"] == "service_unavailable"


def test_stalled_login_stream_still_sends_every_event_and_done(stall, api_client):
    """The SSE stream ends with done, with one event per check and the timeout
    rows. If this fails, the panel stays on "checking..." for as long as ASF
    stalls."""
    try:
        events = _read_events(api_client, timeout=SHORT_DEADLINE + SLACK)
    finally:
        stall.set()
    types = _types(events)
    assert types[-1] == "done"
    assert sorted(types) == sorted(["netrc", "main", "pool", "pool", "cds", "done"])
    for e in events:
        if e["type"] in ("main", "pool"):
            _assert_timed_out(e["data"])


def test_saturated_build_returns_at_once_without_starting_checks(net, monkeypatch, stranded_reset):
    """With _MAX_STRANDED_CHECKS threads already stranded, no new check thread
    starts: the build returns at once, each HyP3 row says earlier checks are
    still waiting, and nothing is sent. If this fails, every refresh during a
    long stall strands more threads and sockets without bound."""
    _netrc_ok(net)
    net.write_pool(*(f"{u}:{p}" for u, p in fk.POOL_USERS[:2]))
    monkeypatch.setattr(auth, "_stranded", auth._MAX_STRANDED_CHECKS)
    status, elapsed = _bounded(REAL_BUILD_AUTH_STATUS, 5)
    assert elapsed < 0.5, elapsed
    assert net.calls == []
    for account in (status["hyp3"], *status["credit_pool"]):
        assert account["error_kind"] == "service_unavailable"
        assert f"{auth._MAX_STRANDED_CHECKS} earlier account checks are still waiting" in account["error_detail"]
    assert auth._stranded == auth._MAX_STRANDED_CHECKS, "a saturated check must not count itself"


def test_hyp3_transport_timeouts(net):
    """/user goes out with timeout == _HTTP_TIMEOUT (InSARHub mounts a
    default-timeout adapter on the logged-in HyP3 session). The login's two
    requests -- Earthdata /oauth/authorize and ASF cumulus /login -- still go
    out with timeout=None: hyp3_sdk sends them from inside HyP3() and accepts
    neither a session nor a timeout, so only _CHECK_DEADLINE bounds them (see
    the stall tests above). If the /user assertion fails, a stalled HyP3 API
    holds a thread forever again; if the None assertions fail, hyp3_sdk (or
    InSARHub) now bounds the login and this docstring and the deadline design
    should be revisited."""
    _netrc_ok(net)
    assert auth._check_hyp3_account()["error_kind"] is None
    timeouts = {c.host + c.path: c.kwargs.get("timeout") for c in net.calls}
    assert timeouts[f"{fk.HYP3_HOST}/user"] == auth._HTTP_TIMEOUT
    assert timeouts[f"{fk.EDL_HOST}/oauth/authorize"] is None
    assert timeouts[f"{fk.CUMULUS_HOST}/login"] is None


def test_an_older_cache_generation_cannot_overwrite_a_newer_one(monkeypatch):
    """Cache writes are ordered by when the build started: a refresh that
    waited out a stall must not replace the result of a later refresh that
    already finished. If this fails, the panel reverts to stale rows."""
    monkeypatch.setattr(state, "_auth_cache", None)
    older, newer = auth._next_cache_generation(), auth._next_cache_generation()
    assert auth._publish_auth_status({"v": "newer"}, newer) is True
    assert auth._publish_auth_status({"v": "older"}, older) is False
    assert state._auth_cache == {"v": "newer"}


class _ListHandler(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)


def test_startup_auth_check_logs_its_failure_without_secrets(net, monkeypatch):
    """When the startup credential check raises, the server logs a warning
    naming the exception type -- and not its message, which may carry a
    credential -- and keeps running. If this fails, the startup task dies
    unseen (the old fire-and-forget task), or a password reaches the log."""
    from fastapi.testclient import TestClient

    from insarhub.app.api import app

    def boom():
        raise RuntimeError(f"startup boom {fk.PASSWORD} {fk.OAUTH_CODE}")

    monkeypatch.setattr(auth, "_build_auth_status", boom)
    monkeypatch.setattr(state, "_auth_cache", None)
    handler = _ListHandler()
    api_log = logging.getLogger("insarhub.app.api")
    api_log.addHandler(handler)
    try:
        with TestClient(app) as client:
            logged = _wait_until(lambda: any("Startup credential check failed" in r.getMessage()
                                             for r in handler.records), 5)
            assert client.get("/api/health").status_code == 200
    finally:
        api_log.removeHandler(handler)
    assert logged, [r.getMessage() for r in handler.records]
    text = " ".join(r.getMessage() for r in handler.records)
    assert "RuntimeError" in text
    assert fk.leaked(text) == [] and "startup boom" not in text, text
    assert state._auth_cache is None
