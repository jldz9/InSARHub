"""A hermetic stand-in for the network behind the GUI's credential checks.

``insarhub.app.routes.auth`` talks to four services: Earthdata Login (its own
check, and the first half of hyp3_sdk's login), the ASF login service
(cumulus, the second half), the HyP3 API (``/user``), and CDSE/CDS. Faking
``hyp3_sdk.HyP3`` would skip exactly the code the classification depends on --
hyp3_sdk's redirect handling and the way it wraps a failed response in
``AuthenticationError`` -- so this replaces one level lower instead:
``requests.adapters.HTTPAdapter.send``. Everything above it (requests'
redirects, netrc lookup, auth stripping, hyp3_sdk's login and ``my_info``)
is the real code.

``install_fake_auth_net`` also points every credential file the checks read --
``state._NETRC``, ``state._CREDIT_POOL``, ``state._CDSAPIRC``, requests' own
``NETRC`` lookup and ``$HOME`` -- into ``tmp_path``, so the user's real
``~/.netrc`` is never read.

Knobs on :class:`FakeAuthNet` (set them before running a check):

* ``valid``      -- the (user, password) pairs Earthdata accepts
* ``edl_tokens`` -- ``None`` (200 if valid else 401), an int status, an
  exception instance to raise, or ``callable(request) -> Response`` (build it
  with :func:`make_response`), for ``GET /api/users/tokens``
* ``authorize``  -- ``None`` (302 to cumulus if valid else 401), ``"eula"``
  (302 to Earthdata's ``error_msg``/``resolution_url`` page), an int status,
  or an exception instance, for ``GET /oauth/authorize``
* ``cumulus``    -- ``None`` (200), an int status, or ``"refused"`` (a
  ConnectionError whose text carries the OAuth ``code=``, as urllib3's does)
* ``hyp3_user``  -- the JSON ``/user`` returns

Every request lands in ``calls`` (method, url, send-kwargs, basic-auth pair or
None, response); anything to a host this fake does not model lands in
``unexpected`` and gets a 599, so a test can assert nothing escaped.
"""
from __future__ import annotations

import asyncio
import base64
import copy
import io
import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests
from requests.structures import CaseInsensitiveDict

EDL_HOST = "urs.earthdata.nasa.gov"
CUMULUS_HOST = "cumulus.asf.alaska.edu"
HYP3_HOST = "hyp3-api.asf.alaska.edu"

# Distinctive strings so a leak check cannot match by accident.
USER = "netrc_user"
PASSWORD = "Netrc-Pa55-SECRET-7f3a"
POOL_USERS = [("pool_alpha", "Pool-Alpha-SECRET-11"),
              ("pool_bravo", "Pool-Bravo-SECRET-22"),
              ("pool_charlie", "Pool-Charlie-SECRET-33")]
OAUTH_CODE = "ONE-TIME-OAUTH-CODE-9d1c"
SECRETS = [PASSWORD, OAUTH_CODE, *(p for _, p in POOL_USERS)]


class TrackingRaw(io.BytesIO):
    """A response body that records whether anyone read it."""

    def __init__(self, body: bytes):
        super().__init__(body)
        self.reads = 0

    def read(self, *args, **kwargs):
        self.reads += 1
        return super().read(*args)


@dataclass
class Call:
    method: str
    url: str
    kwargs: dict
    basic_auth: tuple[str, str] | None
    response: requests.Response | None = None

    @property
    def host(self) -> str:
        return urlsplit(self.url).hostname or ""

    @property
    def path(self) -> str:
        return urlsplit(self.url).path


@dataclass
class FakeAuthNet:
    netrc: Path
    credit_pool: Path
    cdsapirc: Path
    valid: set = field(default_factory=lambda: {(USER, PASSWORD), *POOL_USERS})
    edl_tokens: Any = None
    authorize: Any = None
    cumulus: Any = None
    hyp3_user: dict = field(default_factory=lambda: {
        "user_id": USER, "remaining_credits": 7500, "credits_per_month": 10000})
    calls: list = field(default_factory=list)
    unexpected: list = field(default_factory=list)

    # ── credential files ────────────────────────────────────────────────
    def write_netrc(self, *entries: tuple[str, str | None, str | None]) -> None:
        """``entries`` are (host, login, password); None omits that token."""
        lines = []
        for host, login, pwd in entries:
            line = f"machine {host}"
            if login is not None:
                line += f"\n    login {login}"
            if pwd is not None:
                line += f"\n    password {pwd}"
            lines.append(line)
        self.netrc.write_text("\n".join(lines) + "\n")
        self.netrc.chmod(0o600)

    def write_pool(self, *lines: str) -> None:
        self.credit_pool.write_text("".join(f"{line}\n" for line in lines))

    # ── transport ───────────────────────────────────────────────────────
    def calls_to(self, host: str, path: str | None = None) -> list[Call]:
        return [c for c in self.calls if c.host == host and (path is None or c.path == path)]

    def send(self, adapter, req, **kwargs):
        call = Call(req.method, req.url, dict(kwargs), _basic(req))
        self.calls.append(call)
        resp = self._route(call, req)
        call.response = resp
        return resp

    def _route(self, call: Call, req):
        host, path = call.host, call.path
        if host == EDL_HOST and path == "/api/users/tokens":
            return self._answer(req, self.edl_tokens,
                                default=200 if call.basic_auth in self.valid else 401,
                                body=b'[{"access_token": "TOKEN-BODY-NEVER-READ"}]')
        if host == EDL_HOST and path == "/oauth/authorize":
            if self.authorize == "eula":
                return make_response(req, 302, {"Location": (
                    f"https://{EDL_HOST}/approve_app?error_msg=You+must+accept+the+EULA"
                    f"&resolution_url=https://{EDL_HOST}/eula/accept")})
            if self.authorize is None:
                if call.basic_auth not in self.valid:
                    return make_response(req, 401, body=b"unauthorized")
                return make_response(req, 302, {"Location": f"https://{CUMULUS_HOST}/login?code={OAUTH_CODE}"})
            return self._answer(req, self.authorize, default=200)
        if host == EDL_HOST and path == "/approve_app":
            return make_response(req, 200)
        if host == CUMULUS_HOST:
            if self.cumulus == "refused":
                raise requests.ConnectionError(
                    f"HTTPSConnectionPool(host='{CUMULUS_HOST}', port=443): Max retries exceeded "
                    f"with url: /login?code={OAUTH_CODE} (Caused by NewConnectionError("
                    f"'<urllib3.connection.HTTPSConnection>: Failed to establish a new "
                    f"connection: [Errno 111] Connection refused'))", request=req)
            return self._answer(req, self.cumulus, default=200,
                                body=b"Something went wrong" if self.cumulus else b"")
        if host == HYP3_HOST and path == "/user":
            return make_response(req, 200, {"Content-Type": "application/json"},
                         json.dumps(self.hyp3_user).encode())
        self.unexpected.append(call)
        return make_response(req, 599)

    @staticmethod
    def _answer(req, spec, default: int, body: bytes = b""):
        if isinstance(spec, BaseException):
            # A fresh copy per raise: the pool checks run in parallel threads,
            # and one instance raised from several would share a traceback.
            exc = copy.copy(spec)
            # requests attaches the failing request to transport errors; the
            # classifier names the service from its URL.
            if isinstance(exc, requests.RequestException):
                exc.request = req
            raise exc
        if callable(spec):
            return spec(req)
        return make_response(req, default if spec is None else spec, body=body)


def _basic(req) -> tuple[str, str] | None:
    header = req.headers.get("Authorization", "")
    if not header.startswith("Basic "):
        return None
    # requests encodes basic auth as Latin-1 (see auth._basic_auth_problem).
    user, _, pwd = base64.b64decode(header[6:]).decode("latin-1").partition(":")
    return user, pwd


def make_response(req, status: int, headers: dict | None = None, body: bytes = b"") -> requests.Response:
    r = requests.Response()
    r.status_code = status
    r.reason = {200: "OK", 302: "Found", 401: "Unauthorized", 502: "Bad Gateway"}.get(status, "X")
    r.url = req.url
    r.request = req
    r.headers = CaseInsensitiveDict(headers or {})
    r.raw = TrackingRaw(body)
    r.encoding = "utf-8"
    return r


def install_fake_auth_net(monkeypatch, tmp_path: Path) -> FakeAuthNet:
    """Redirect every credential file into tmp_path and fake the transport."""
    import insarhub.app.state as state

    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    net = FakeAuthNet(netrc=home / ".netrc", credit_pool=home / ".credit_pool",
                      cdsapirc=home / ".cdsapirc")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("NETRC", str(net.netrc))   # requests' own lookup (HyP3 main account)
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(state, "_NETRC", net.netrc)
    monkeypatch.setattr(state, "_CREDIT_POOL", net.credit_pool)
    monkeypatch.setattr(state, "_CDSAPIRC", net.cdsapirc)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send",
                        lambda adapter, req, **kw: net.send(adapter, req, **kw))
    return net


def leaked(obj: Any) -> list[str]:
    """Which of SECRETS appear anywhere in obj's JSON form."""
    blob = obj if isinstance(obj, str) else json.dumps(obj, default=str)
    return [s for s in SECRETS if s in blob]


_POSITION = re.compile(r"\bpositions? \d+", re.I)


def leaked_fragments(obj: Any, *secrets: str) -> list[str]:
    """What of *secrets* shows in obj, down to a single character.

    :func:`leaked` finds only whole secrets, but an error message can carry
    part of one: UnicodeEncodeError from basic auth reads "can't encode
    character '\\u4e2d' in position 6". Reports each whole secret, each of its
    non-ASCII characters (raw, or escaped as ``u4e2d`` / ``xf6``), and any
    "position N" text. The ASCII characters of a secret are not checked one by
    one -- they occur in every sentence.
    """
    blob = obj if isinstance(obj, str) else json.dumps(obj, default=str, ensure_ascii=False)
    found = [s for s in secrets if s in blob]
    for ch in sorted({c for s in secrets for c in s if ord(c) > 127}):
        forms = [ch, f"u{ord(ch):04x}"] + ([f"x{ord(ch):02x}"] if ord(ch) < 256 else [])
        found += [f"{form!r} (from {ch!r})" for form in forms if form in blob]
    found += _POSITION.findall(blob)
    return found


# ── Driving the checks: bounded helpers shared by the auth tests ─────────────

def wait_until(cond, timeout: float) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


def auth_check_threads() -> list[str]:
    """Names of the credential-check threads still running."""
    return [t.name for t in threading.enumerate() if t.name.startswith("insarhub-auth-check-")]


def run_bounded(fn, timeout: float):
    """fn() in a daemon thread: fail, rather than hang, if it does not return."""
    box: dict = {}

    def run():
        try:
            box["value"] = fn()
        except BaseException as e:  # surfaced below
            box["error"] = e

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    assert not t.is_alive(), f"did not return within {timeout:.1f} s"
    if "error" in box:
        raise box["error"]
    return box["value"]


def sse_events(chunk) -> list[dict]:
    text = chunk if isinstance(chunk, str) else chunk.decode()
    return [json.loads(line[len("data: "):]) for line in text.splitlines() if line.startswith("data: ")]


async def read_stream() -> list[dict]:
    """Every event of /api/auth-status/stream, read on the running loop."""
    import insarhub.app.routes.auth as auth

    events: list[dict] = []
    response = await auth.stream_auth_status()
    async for chunk in response.body_iterator:
        events += sse_events(chunk)
    return events


async def open_and_close_stream(ready, timeout: float = 5.0) -> bool:
    """Open the stream, wait until ``ready()``, then close it as a browser does.

    Starlette handles a client disconnect by cancelling the task that iterates
    the response; this does the same, then lets the cancelled check tasks run
    their cleanup. Returns whether ``ready()`` held when the stream closed.
    """
    import insarhub.app.routes.auth as auth

    response = await auth.stream_auth_status()
    body = response.body_iterator

    async def consume():
        async for _ in body:
            pass

    task = asyncio.create_task(consume())
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not ready() and loop.time() < end:
        await asyncio.sleep(0.01)
    was_ready = ready()
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    await body.aclose()
    await asyncio.sleep(0.05)
    return was_ready


def read_stream_via_client(client, timeout: float = 15) -> list[dict]:
    """The whole stream through a TestClient, as the browser reads it."""
    def read():
        events: list[dict] = []
        with client.stream("GET", "/api/auth-status/stream") as r:
            assert r.status_code == 200
            for line in r.iter_lines():
                events += sse_events(line)
        return events
    return run_bounded(read, timeout)


class ListHandler(logging.Handler):
    """Collects log records; attach to a logger for the duration of a test."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)

    def messages(self) -> list[str]:
        return [r.getMessage() for r in self.records]
