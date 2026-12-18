# -*- coding: utf-8 -*-
"""Authentication status and credential management endpoints."""

import asyncio
import itertools
import json
import logging
import re
import threading
import time

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from requests.adapters import HTTPAdapter

import insarhub.app.state as state
from insarhub.app.models import CredentialsBody

router = APIRouter()
_log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Auth check helpers
# ---------------------------------------------------------------------------

def _netrc_has(host: str) -> bool:
    if not state._NETRC.is_file():
        return False
    try:
        return f"machine {host}" in state._NETRC.read_text()
    except Exception:
        return False


def _netrc_creds(host: str) -> tuple[str, str] | None:
    """(login, password) for *host* from ~/.netrc, or None if absent/unreadable."""
    if not state._NETRC.is_file():
        return None
    try:
        import netrc as netrc_lib
        creds = netrc_lib.netrc(str(state._NETRC)).authenticators(host)
    except Exception:
        return None
    if not creds or not creds[0] or not creds[2]:
        return None
    return creds[0], creds[2]


def _no_netrc_creds_detail() -> str:
    if _netrc_has(_EDL_HOST):
        # Present but netrc could not parse it or it lacks login/password.
        return f"The 'machine {_EDL_HOST}' entry in ~/.netrc is incomplete or unreadable."
    return f"No 'machine {_EDL_HOST}' entry in ~/.netrc."


# ---------------------------------------------------------------------------
# Failure classification
#
# The GUI used to show a bare "error" for every HyP3 account, and a green
# Earthdata row that only meant "~/.netrc mentions urs.earthdata.nasa.gov".
# During an ASF outage (cumulus.asf.alaska.edu/login answering HTTP 502 after
# Earthdata had *accepted* the login) that read as "your HyP3 credentials are
# wrong". Every result now carries a stable ``error_kind`` the frontend can
# switch on, plus an ``error_detail`` sentence a user can act on.
# ---------------------------------------------------------------------------

_EDL_HOST = "urs.earthdata.nasa.gov"
# Read-only Earthdata Login API: 200 with valid basic auth, 401 without (or with
# a wrong password). Unlike /api/users/find_or_create_token (what asf_search
# uses) it never creates a token. The body lists the user's tokens, so it is
# streamed and closed unread.
_EDL_CHECK_URL = f"https://{_EDL_HOST}/api/users/tokens"
_HTTP_TIMEOUT = 15  # seconds; Earthdata alone takes ~6 s per request

# Stable values the frontend switches on -- extend, never rename.
KIND_INVALID     = "invalid_credentials"
KIND_UNAVAILABLE = "service_unavailable"
KIND_NO_CREDS    = "no_credentials"
KIND_UNKNOWN     = "unknown"

_SERVICE_NAMES = {
    _EDL_HOST:                 "Earthdata Login",
    "cumulus.asf.alaska.edu":  "ASF login service",
    "hyp3-api.asf.alaska.edu": "HyP3 API",
}

# OAuth codes and tokens can appear in URLs inside requests' error messages
# (e.g. "Max retries exceeded with url: /login?code=..."). Never pass them on.
_SECRET_PARAM = re.compile(r"([?&](?:code|token|access_token|refresh_token|password|state)=)[^&\s'\"()]*", re.I)
_URL_USERINFO = re.compile(r"(https?://)[^/\s@]+@")


def _scrub(text: str, *secrets: str | None) -> str:
    """Remove passwords, OAuth codes and URL userinfo from an error message."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    text = _SECRET_PARAM.sub(r"\1<redacted>", text)
    text = _URL_USERINFO.sub(r"\1", text)
    return text[:500]


def _error_text(exc: BaseException, *secrets: str | None) -> str:
    """The ``error`` field for *exc*: scrubbed text, or only its type name.

    Only requests' and hyp3_sdk's own exceptions have messages we know the
    shape of (URLs, which _scrub cleans, and fixed sentences). Anything else
    is named by type alone: _scrub removes only the *whole* password, and a
    UnicodeEncodeError from basic auth ("can't encode character '\\u4e2d' in
    position 6") gave away a password character and its position.
    """
    import requests
    try:
        from hyp3_sdk.exceptions import HyP3SDKError
    except Exception:  # pragma: no cover - hyp3_sdk is a hard dependency
        HyP3SDKError = ()  # type: ignore[assignment]
    if isinstance(exc, (requests.RequestException, HyP3SDKError)):
        return _scrub(str(exc), *secrets) or type(exc).__name__
    return type(exc).__name__


def _basic_auth_problem(username: str | None, password: str | None, where: str) -> str | None:
    """Why these credentials cannot be sent as HTTP basic auth, or None.

    requests encodes basic auth as Latin-1, so a password such as 'Secret中pw'
    raised UnicodeEncodeError before any request went out, and its message
    named the character and its position. Checked up front instead: no
    request is made, and the sentence names neither. *where* says which
    entry, e.g. "in ~/.netrc".
    """
    for label, value in (("username", username), ("password", password)):
        if not value:
            continue
        try:
            value.encode("latin-1")
        except UnicodeEncodeError:
            return (f"The {label} {where} contains characters HTTP basic auth cannot send "
                    "(only Latin-1 characters work); Earthdata cannot be logged into with it.")
    return None


def _service_name(url: str | None) -> str:
    from urllib.parse import urlsplit
    host = (urlsplit(url).hostname or "") if url else ""
    return _SERVICE_NAMES.get(host, host or "the server")


def _classify_http_status(status: int, url: str | None) -> tuple[str, str]:
    """Map an HTTP status from the HyP3 login/API chain to (kind, detail)."""
    service = _service_name(url)
    if status == 401:
        if service == "Earthdata Login":
            return KIND_INVALID, "Earthdata rejected the username/password."
        return KIND_UNKNOWN, f"{service} refused the login (HTTP 401)."
    if status >= 500:
        return KIND_UNAVAILABLE, f"{service} returned HTTP {status} (server error); try again later."
    if status == 429:
        return KIND_UNAVAILABLE, f"{service} is rate-limiting requests (HTTP 429); try again later."
    return KIND_UNKNOWN, f"{service} returned HTTP {status}."


def _http_response_in_chain(exc: BaseException):
    """The requests.Response behind *exc*, if any.

    hyp3_sdk raises its generic AuthenticationError ("... invalid credentials
    ... or a connection error") from inside ``except requests.HTTPError``, so
    the HTTPError -- and the response that actually failed, with its URL --
    survives as ``__context__``. That tells an Earthdata 401 from an ASF 502
    without a second round-trip.
    """
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        resp = getattr(cur, "response", None)
        if resp is not None and getattr(resp, "status_code", None) is not None:
            return resp
        cur = cur.__cause__ or cur.__context__
    return None


def _probe_hyp3_login(username: str | None, password: str | None) -> tuple[str, str] | None:
    """One bounded request to the Earthdata half of HyP3's login.

    Fallback only, for an AuthenticationError that carries no HTTP response
    (should hyp3_sdk stop chaining it). Stops at the first redirect, so it
    never touches the shared ASF endpoint once per pool account.
    """
    try:
        import requests
        from hyp3_sdk.util import AUTH_URL
        auth = (username, password) if username and password else None
        resp = requests.get(AUTH_URL, auth=auth, timeout=_HTTP_TIMEOUT, allow_redirects=False)
        resp.close()
    except Exception as e:
        return _classify_transport_error(e)
    if 300 <= resp.status_code < 400:
        return KIND_UNKNOWN, "Earthdata accepted the credentials, but the ASF login step failed."
    return _classify_http_status(resp.status_code, resp.url)


def _classify_transport_error(exc: BaseException) -> tuple[str, str] | None:
    import requests
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, requests.Timeout):
            req = getattr(cur, "request", None)
            return KIND_UNAVAILABLE, f"Timed out reaching {_service_name(getattr(req, 'url', None))}; try again later."
        if isinstance(cur, requests.ConnectionError):
            req = getattr(cur, "request", None)
            return KIND_UNAVAILABLE, (f"Could not connect to {_service_name(getattr(req, 'url', None))}; "
                                      "check your network or try again later.")
        cur = cur.__cause__ or cur.__context__
    return None


def _classify_hyp3_error(exc: BaseException, username: str | None, password: str | None) -> tuple[str, str]:
    transport = _classify_transport_error(exc)
    if transport:
        return transport

    resp = _http_response_in_chain(exc)
    if resp is not None:
        return _classify_http_status(resp.status_code, getattr(resp, "url", None))

    try:
        from hyp3_sdk.exceptions import AuthenticationError, ServiceUnavailableError, ServerError
    except Exception:  # pragma: no cover - hyp3_sdk is a hard dependency
        AuthenticationError = ServiceUnavailableError = ServerError = ()  # type: ignore[assignment]

    if isinstance(exc, (ServiceUnavailableError, ServerError)):
        return KIND_UNAVAILABLE, "The HyP3 API reported a server error; try again later."
    if isinstance(exc, AuthenticationError):
        msg = _scrub(str(exc), password)
        # Earthdata's own account messages (unaccepted EULA, profile update)
        # arrive as "<error_msg>: <resolution_url>" -- pass them through.
        if "Was not able to authenticate" not in msg:
            return KIND_UNKNOWN, f"Earthdata needs action on this account: {msg}"
        return _probe_hyp3_login(username, password) or (KIND_UNKNOWN, msg.splitlines()[0])
    # Type only: an unclassified exception's text may quote part of a password.
    return KIND_UNKNOWN, f"The account check failed ({type(exc).__name__})."


def _check_earthdata() -> dict:
    """Authenticate the ~/.netrc Earthdata credentials against Earthdata Login.

    Returns {"status", "detail"} where status is one of
    ok | no_credentials | invalid_credentials | service_unavailable | unknown.
    """
    creds = _netrc_creds(_EDL_HOST)
    if creds is None:
        return {"status": KIND_NO_CREDS, "detail": _no_netrc_creds_detail()}
    user, pwd = creds
    problem = _basic_auth_problem(user, pwd, "in ~/.netrc")
    if problem:
        return {"status": KIND_INVALID, "detail": problem}
    try:
        import requests
        # Explicit auth: requests would otherwise fall back to ~/.netrc itself,
        # which is fine here but would make a credential-less probe succeed.
        resp = requests.get(_EDL_CHECK_URL, auth=(user, pwd), timeout=_HTTP_TIMEOUT,
                            stream=True, allow_redirects=False)
        status = resp.status_code
        resp.close()  # body lists the user's tokens: never read it
    except Exception as e:
        # Type only for anything but a transport error: the text may quote
        # part of the password (see _basic_auth_problem).
        kind, detail = _classify_transport_error(e) or (
            KIND_UNKNOWN, f"The Earthdata check failed ({type(e).__name__}).")
        return {"status": kind, "detail": detail}
    if status == 200:
        return {"status": "ok", "detail": "Earthdata Login accepted the credentials in ~/.netrc."}
    if status == 401:
        return {"status": KIND_INVALID,
                "detail": "Earthdata rejected the username/password in ~/.netrc (HTTP 401)."}
    if status >= 500 or status == 429:
        return {"status": KIND_UNAVAILABLE,
                "detail": f"Earthdata Login returned HTTP {status}; try again later."}
    return {"status": KIND_UNKNOWN, "detail": f"Earthdata Login returned unexpected HTTP {status}."}


def _earthdata_fields(result: dict) -> dict:
    return {
        "earthdata_connected": result["status"] == "ok",
        "earthdata_status":    result["status"],
        "earthdata_detail":    result["detail"],
    }


def _check_cds_connected() -> bool:
    # The file read is inside the try: a ~/.cdsapirc that is not UTF-8, or
    # that the user cannot read, raised out of here and turned the whole
    # /api/auth-status into an HTTP 500.
    try:
        if not state._CDSAPIRC.is_file():
            return False
        key = None
        for line in state._CDSAPIRC.read_text().splitlines():
            if line.strip().startswith("key:"):
                key = line.split(":", 1)[1].strip()
                break
        if not key:
            return False
        import requests
        resp = requests.get(
            "https://cds.climate.copernicus.eu/api/retrieve/v1/jobs",
            headers={"PRIVATE-TOKEN": key},
            params={"limit": 1},
            timeout=5,
        )
        return resp.status_code == 200
    except Exception:
        return False


def _check_cdse_connected() -> bool:
    if not state._NETRC.is_file():
        return False
    try:
        import netrc as netrc_lib
        import requests
        creds = netrc_lib.netrc(str(state._NETRC)).authenticators("dataspace.copernicus.eu")
        if not creds:
            return False
        username, _, password = creds
        resp = requests.post(
            "https://identity.dataspace.copernicus.eu/auth/realms/CDSE/protocol/openid-connect/token",
            data={
                "grant_type": "password",
                "client_id": "cdse-public",
                "username": username,
                "password": password,
            },
            timeout=10,
        )
        return resp.status_code == 200
    except Exception:
        return False


def _read_credit_pool_pairs() -> list[tuple[str, str]]:
    try:
        # is_file() raises PermissionError for an unsearchable parent dir.
        if not state._CREDIT_POOL.is_file():
            return []
        pairs = []
        for line in state._CREDIT_POOL.read_text().splitlines():
            line = line.strip()
            if line and ':' in line:
                user, pwd = line.split(':', 1)
                pairs.append((user.strip(), pwd.strip()))
        return pairs
    except Exception:
        return []


class _DefaultTimeoutAdapter(HTTPAdapter):
    """An HTTPAdapter that applies _HTTP_TIMEOUT when the caller passed none."""

    def send(self, request, timeout=None, **kwargs):
        return super().send(request, timeout=_HTTP_TIMEOUT if timeout is None else timeout, **kwargs)


def _bound_session_timeout(session) -> None:
    """Give the requests made on a logged-in HyP3 session a transport timeout.

    hyp3_sdk sends every request with timeout=None, and HyP3() accepts neither
    a session nor a timeout. Its login (Earthdata /oauth/authorize, then ASF
    cumulus /login) runs inside the constructor, so it can only be bounded by
    _CHECK_DEADLINE; the /user call that follows goes through the public
    ``HyP3.session``, so an adapter mounted there bounds it at the socket and
    a stall on the HyP3 API frees its thread after _HTTP_TIMEOUT.
    """
    if session is not None and hasattr(session, "mount"):
        session.mount("https://", _DefaultTimeoutAdapter())


def _check_hyp3_account(username: str | None = None, password: str | None = None) -> dict:
    """Credits for one HyP3 account: the ~/.netrc one when no username is given.

    Success: {"username", "credits_remaining", "credits_per_month",
    "error_kind": None, "error_detail": None}.
    Failure: {"username", "error", "error_kind", "error_detail"} -- ``error``
    is the scrubbed raw message (kept for old frontends and debugging),
    ``error_kind`` one of invalid_credentials | service_unavailable |
    no_credentials | unknown.
    """
    secret = password
    if username is None and password is None:
        creds = _netrc_creds(_EDL_HOST)
        if creds is None:
            detail = _no_netrc_creds_detail()
            return {"username": "—", "error": detail,
                    "error_kind": KIND_NO_CREDS, "error_detail": detail}
        netrc_user, secret = creds
        where = "in ~/.netrc"
    else:
        netrc_user = None
        if not username or not password:
            detail = "Credit-pool entry is missing a username or password."
            return {"username": username or "—", "error": detail,
                    "error_kind": KIND_NO_CREDS, "error_detail": detail}
        where = "of this credit-pool entry"
    problem = _basic_auth_problem(username or netrc_user, secret, where)
    if problem:
        return {"username": username or netrc_user or "—", "error": problem,
                "error_kind": KIND_INVALID, "error_detail": problem}
    try:
        from hyp3_sdk import HyP3
        # Always explicit credentials. HyP3() with none falls back to requests'
        # own netrc lookup ($NETRC, ~/_netrc on Windows), which need not be the
        # state._NETRC entry this row reads, reports and scrubs.
        hyp3    = HyP3(username=username or netrc_user, password=secret)
        _bound_session_timeout(getattr(hyp3, "session", None))
        display   = username
        per_month = None
        try:
            # One /user call: check_credits() is my_info()["remaining_credits"].
            info = hyp3.my_info()
            if hasattr(info, "__dict__"):
                info = vars(info)
            credits   = info["remaining_credits"]
            display   = display or info.get("user_id") or info.get("username")
            per_month = info.get("credits_per_month")
        except (KeyError, TypeError, AttributeError):
            credits = hyp3.check_credits()
        return {
            "username":          display or netrc_user or "—",
            "credits_remaining": credits,
            "credits_per_month": per_month,
            "error_kind":        None,
            "error_detail":      None,
        }
    except Exception as e:
        kind, detail = _classify_hyp3_error(e, username or netrc_user, secret)
        return {
            "username":     username or netrc_user or "—",
            "error":        _error_text(e, secret),
            "error_kind":   kind,
            "error_detail": detail,
        }


# ---------------------------------------------------------------------------
# Running the checks: one deadline, one error guard, shared by both endpoints
#
# A check that raises must not take the others down: _build_auth_status used
# to call fut.result() unguarded, so one unreadable ~/.cdsapirc made
# /api/auth-status an HTTP 500 and left the startup cache empty. A check that
# never returns must not hang the panel: hyp3_sdk's login sends with
# timeout=None, so an ASF endpoint that stalls instead of answering 502 kept
# the SSE stream from ever sending main/pool/done.
# ---------------------------------------------------------------------------

# Per-check deadline, from evidence: a real HyP3 check took ~12-13 s per
# account, an Earthdata check ~6-8 s (each bounded at _HTTP_TIMEOUT = 15 s per
# request). The slowest legitimate HyP3 path is a login that fails after
# ~12 s with no response attached, followed by the _probe_hyp3_login fallback
# (up to 15 s): ~27 s. 30 s covers that and stays short enough that the panel
# leaves "checking..." in reasonable time.
_CHECK_DEADLINE = 30.0

# A check thread that missed the deadline cannot be killed; it is a daemon
# blocked on a socket, so it costs one thread and one connection until the
# server answers or drops it. Each refresh during a stall strands one thread
# per stalled check. The cap counts only checks that outlived their deadline:
# once _MAX_STRANDED_CHECKS of them are still running, a new check is answered
# with its "not started" result without starting a thread. A socket with
# timeout=None can wait forever, so the cap can only be cleared by those
# threads finishing or by restarting the GUI server -- the saturation detail
# says so.
#
# It is not a hard limit on live check threads. In-flight runs and detached
# runs still inside their deadline are not counted, so within one
# _CHECK_DEADLINE (30 s) window the number of threads is bounded only by how
# often the panel is opened: opening and closing Settings 10 times during a
# real stall with 14 pool accounts can start ~150 daemon threads. Once their
# deadlines pass they all count and the cap holds again. That is the
# deliberate trade-off for the bug below: closing the panel must never
# produce false saturation.
#
# Only a thread still running past its *own* deadline counts. Closing the
# panel cancels the SSE tasks; that used to mark every in-flight check
# stranded, so opening and closing the panel a few times with 14 healthy pool
# accounts (3 s logins) reached 75 "stranded" checks, logged a false "gave no
# answer within 30 s" per check, and the next refresh published "64 earlier
# account checks are still waiting" to the cache. A cancelled run is now
# *detached* (its result is dropped, nothing is logged) and joins the count
# only if its thread outlives its deadline.
_MAX_STRANDED_CHECKS = 64
_stranded_lock = threading.Lock()
_stranded = 0                       # runs whose deadline passed while awaited (take())
_detached_runs: set = set()         # cancelled runs whose thread is still running


def _stranded_count() -> int:
    """Check threads still running past their deadline.

    In-flight runs, and detached runs still inside their deadline, are not
    counted, so this is not the number of live check threads (see the
    comment above _MAX_STRANDED_CHECKS).
    """
    now = time.monotonic()
    with _stranded_lock:
        return _stranded + sum(1 for run in _detached_runs if run.deadline <= now)


def _deadline_text() -> str:
    return f"{_CHECK_DEADLINE:g} s"


class _CheckRun:
    """One credential check running in its own daemon thread.

    Dedicated daemon threads instead of a ThreadPoolExecutor or
    asyncio.to_thread: a stalled check must neither occupy a slot in the loop's
    shared default executor (which every other ``to_thread`` in the GUI uses,
    so a few refreshes during an ASF stall would starve it), nor make
    ``Executor.shutdown(wait=True)`` / interpreter exit wait for a socket that
    may never return.

    The thread only ever writes to this object. :meth:`take` decides, under
    one lock, whether the result arrived in time; a result that comes later is
    dropped, so a stranded thread cannot overwrite a timed-out row or the
    cache. :meth:`detach` drops it the same way when nobody waits any more.

    Construction never raises: a saturated cap or a thread that cannot start
    (``RuntimeError: can't start new thread``) gives a finished run carrying
    the not-started or error result, so every caller still gets its answer.
    """

    def __init__(self, key: str, fn, args: tuple, on_error, on_timeout, notify=None):
        self.key = key
        self.done = threading.Event()
        self.deadline = time.monotonic() + _CHECK_DEADLINE
        self._on_timeout = on_timeout
        self._notify = notify
        self._lock = threading.Lock()
        self._result = None
        self._abandoned = False
        self._detached = False
        if _stranded_count() >= _MAX_STRANDED_CHECKS:
            _log.warning("Credential check %r not started: %d earlier checks are still "
                         "waiting for an answer", key, _MAX_STRANDED_CHECKS)
            self._finish_now(lambda: on_timeout(True))
            return
        try:
            threading.Thread(target=self._target, args=(fn, args, on_error),
                             name=f"insarhub-auth-check-{key}", daemon=True).start()
        except Exception as e:
            # Raised here, it escaped _await_check before anything was queued,
            # and the stream never sent ``done``.
            _log.warning("Credential check %r could not start: %s", key, type(e).__name__)
            self._finish_now(lambda: on_error(e))

    def _finish_now(self, make_result) -> None:
        try:
            self._result = make_result()
        except Exception as e:  # pragma: no cover - the result builders are trivial
            _log.warning("Credential check %r: building its result raised %s", self.key, type(e).__name__)
        self.done.set()
        if self._notify:
            self._notify()

    def _target(self, fn, args, on_error) -> None:
        global _stranded
        try:
            result = fn(*args)
        except Exception as e:
            # Type only: the message may carry a password or an OAuth code.
            _log.warning("Credential check %r raised %s", self.key, type(e).__name__)
            result = on_error(e)
        with self._lock:
            if self._abandoned:
                with _stranded_lock:
                    _stranded -= 1
                return
            if self._detached:
                with _stranded_lock:
                    _detached_runs.discard(self)
                return
            self._result = result
            self.done.set()
        if self._notify:
            self._notify()

    def take(self):
        """The check's result if it has finished, else its timeout result.

        Call once the deadline has passed (or the check is done). After a
        timeout the late result is discarded when it arrives.
        """
        global _stranded
        with self._lock:
            if self.done.is_set():
                return self._result
            if not self._abandoned:
                self._abandoned = True
                with _stranded_lock:
                    _stranded += 1
        _log.warning("Credential check %r gave no answer within %s; its thread is left to finish",
                     self.key, _deadline_text())
        return self._on_timeout(False)

    def detach(self) -> None:
        """Nobody waits for this check any more (the client closed the stream).

        Its result is dropped when it arrives. Not a timeout: nothing is
        logged, and it counts toward the cap only once its deadline passes
        with the thread still running (see _stranded_count).
        """
        with self._lock:
            if self.done.is_set() or self._abandoned or self._detached:
                return
            self._detached = True
            # Under self._lock, so the thread cannot finish between the flag
            # and the add and leave a finished run in the set for good.
            with _stranded_lock:
                _detached_runs.add(self)


def _main_username() -> str:
    try:
        creds = _netrc_creds(_EDL_HOST)
    except Exception:
        creds = None
    return creds[0] if creds else "—"


def _hyp3_error_result(username: str | None, exc: BaseException) -> dict:
    return {"username": username or _main_username(), "error": type(exc).__name__,
            "error_kind": KIND_UNKNOWN,
            "error_detail": f"The account check failed unexpectedly ({type(exc).__name__})."}


def _not_started_detail(what: str) -> str:
    # Keep "N earlier account checks are still waiting": the saturation tests
    # and anyone grepping old logs match on it.
    return (f"{what} was not started: {_MAX_STRANDED_CHECKS} earlier account checks are still "
            "waiting for an answer; try again later, or restart the GUI server if this persists.")


def _hyp3_timeout_result(username: str | None, saturated: bool) -> dict:
    if saturated:
        detail = _not_started_detail("The HyP3 login")
        error = "Check not started: too many earlier checks still running"
    else:
        detail = (f"No response from the HyP3 login (Earthdata Login, ASF login service or HyP3 API) "
                  f"within {_deadline_text()}; try again later.")
        error = f"No response within {_deadline_text()}"
    return {"username": username or _main_username(), "error": error,
            "error_kind": KIND_UNAVAILABLE, "error_detail": detail}


def _earthdata_timeout_result(saturated: bool) -> dict:
    if saturated:
        # Earthdata was never contacted, so do not say it did not answer.
        return {"status": KIND_UNAVAILABLE, "detail": _not_started_detail("The Earthdata check")}
    return {"status": KIND_UNAVAILABLE,
            "detail": f"No response from Earthdata Login within {_deadline_text()}; try again later."}


def _hyp3_main_skipped(earthdata: dict) -> dict | None:
    """The HyP3 main row without contacting HyP3, or None to run its check.

    HyP3's login is an Earthdata login with the same ~/.netrc credentials, so
    once Earthdata has rejected them a second attempt only adds a second
    failed login to the account per panel open. Any other Earthdata outcome
    (ok, unavailable, unknown) still runs the HyP3 check: it can say more.
    """
    if not isinstance(earthdata, dict) or earthdata.get("status") != KIND_INVALID:
        return None
    detail = (f"{earthdata.get('detail') or 'Earthdata rejected the username/password in ~/.netrc.'} "
              "HyP3 logs in with the same Earthdata credentials, so its login was not attempted.")
    return {"username": _main_username(), "error": detail,
            "error_kind": KIND_INVALID, "error_detail": detail}


def _check_specs(pool_pairs: list[tuple[str, str]]) -> dict[str, tuple]:
    """key -> (fn, args, on_error(exc), on_timeout(saturated)) for every check.

    The check functions are looked up at call time, so tests that monkeypatch
    them (and the api_client fixture) are honoured by both endpoints.
    "hyp3_main" must start only after "earthdata" has answered; see
    _hyp3_main_skipped.
    """
    def hyp3(u, p):
        return (_check_hyp3_account, (u, p),
                lambda e: _hyp3_error_result(u, e),
                lambda saturated: _hyp3_timeout_result(u, saturated))

    return {
        "earthdata": (_check_earthdata, (),
                      lambda e: {"status": KIND_UNKNOWN,
                                 "detail": f"The Earthdata check failed unexpectedly ({type(e).__name__})."},
                      _earthdata_timeout_result),
        "cdse":      (_check_cdse_connected, (), lambda e: False, lambda saturated: False),
        "cds":       (_check_cds_connected, (), lambda e: False, lambda saturated: False),
        "hyp3_main": hyp3(None, None),
        **{f"pool_{i}": hyp3(u, p) for i, (u, p) in enumerate(pool_pairs)},
    }


async def _await_check(key: str, spec: tuple):
    """Run one check in its thread and await it without blocking the loop.

    Returns its result, or its timeout result after _CHECK_DEADLINE. If the
    awaiting task is cancelled (client closed the stream) the check is
    detached: its result is dropped, and it is not a timeout.
    """
    loop = asyncio.get_running_loop()
    finished = asyncio.Event()

    def notify() -> None:
        try:
            loop.call_soon_threadsafe(finished.set)
        except RuntimeError:  # the loop is closed: nobody is waiting any more
            pass

    fn, args, on_error, on_timeout = spec
    run = _CheckRun(key, fn, args, on_error, on_timeout, notify=notify)
    try:
        await asyncio.wait_for(finished.wait(), max(0.0, run.deadline - time.monotonic()))
    except asyncio.TimeoutError:
        pass
    except asyncio.CancelledError:
        run.detach()
        raise
    return run.take()


def _wait_and_take(run: _CheckRun):
    run.done.wait(max(0.0, run.deadline - time.monotonic()))
    return run.take()


def _build_auth_status() -> dict:
    pool_pairs = _read_credit_pool_pairs()
    specs = _check_specs(pool_pairs)
    main_spec = specs.pop("hyp3_main")
    # Everything but the HyP3 main account starts at once; each run is bounded
    # by its own deadline from its own start.
    runs = {key: _CheckRun(key, *spec) for key, spec in specs.items()}
    results = {"earthdata": _wait_and_take(runs.pop("earthdata"))}
    main = _hyp3_main_skipped(results["earthdata"])
    if main is None:
        runs["hyp3_main"] = _CheckRun("hyp3_main", *main_spec)
    else:
        results["hyp3_main"] = main
    results.update({key: _wait_and_take(run) for key, run in runs.items()})
    return {
        **_earthdata_fields(results["earthdata"]),
        "cdse_connected":      results["cdse"],
        "cds_connected":       results["cds"],
        "hyp3":                results["hyp3_main"],
        "credit_pool":         [results[f"pool_{i}"] for i in range(len(pool_pairs))],
        "credit_pool_exists":  bool(pool_pairs) and _is_file(state._CREDIT_POOL),
    }


def _is_file(path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


# Cache writes are ordered by when the build *started*: a refresh that waited
# out a stalled check must not overwrite the result of a refresh that began
# after it and has already finished.
_cache_generation = itertools.count(1)
_cache_lock = threading.Lock()
_cache_written_generation = 0


def _next_cache_generation() -> int:
    with _cache_lock:
        return next(_cache_generation)


def _publish_auth_status(result: dict, generation: int) -> bool:
    global _cache_written_generation
    with _cache_lock:
        if generation < _cache_written_generation:
            return False
        _cache_written_generation = generation
        state._auth_cache = result
        return True


async def refresh_auth_cache() -> dict:
    """Rebuild the status off the event loop and publish it to the cache."""
    generation = _next_cache_generation()
    result = await asyncio.to_thread(_build_auth_status)
    _publish_auth_status(result, generation)
    return result


def _netrc_upsert(host: str, username: str, password: str) -> None:
    entry = f"machine {host}\n    login {username}\n    password {password}\n"
    if state._NETRC.is_file():
        text    = state._NETRC.read_text()
        pattern = re.compile(
            rf"machine\s+{re.escape(host)}\s+login\s+\S+\s+password\s+\S+\n?",
            re.MULTILINE,
        )
        if pattern.search(text):
            text = pattern.sub(entry, text)
        else:
            text = text.rstrip("\n") + "\n" + entry
        state._NETRC.write_text(text)
    else:
        state._NETRC.write_text(entry)
    state._NETRC.chmod(0o600)


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@router.get("/api/auth-status")
async def get_auth_status(refresh: bool = False):
    if refresh or state._auth_cache is None:
        result = await refresh_auth_cache()
        # A refresh that started later may already have replaced it; that one
        # is newer, so it is what this request reports too.
        return state._auth_cache if state._auth_cache is not None else result
    return state._auth_cache


@router.get("/api/auth-status/stream")
async def stream_auth_status():
    """Server-sent events, one per finished check, in completion order:

    - ``netrc``: earthdata_connected/_status/_detail, cdse_connected,
      credit_pool_exists -- sent once the Earthdata and CDSE checks finish
    - ``main`` / ``pool``: one _check_hyp3_account() result each. ``main``
      starts only after the Earthdata check, and is not run at all when
      Earthdata rejected the same credentials (see _hyp3_main_skipped)
    - ``cds``: {"connected"}
    - ``done``

    Every check runs in its own thread (see _CheckRun); the old generator
    called the CDSE check inline, which held the event loop for up to 10 s.
    Each check is guarded and bounded by _CHECK_DEADLINE exactly as in
    _build_auth_status, so every event is sent and ``done`` always ends the
    stream. The assembled result also refreshes ``state._auth_cache`` so
    /api/auth-status matches what the panel last showed.
    """
    async def generate():
        generation = _next_cache_generation()
        pool_pairs = _read_credit_pool_pairs()
        specs = _check_specs(pool_pairs)
        queue: asyncio.Queue[tuple[str, dict]] = asyncio.Queue()

        # Every task must put exactly one item on the queue, or the loop
        # below waits forever and the panel never leaves "checking...".
        # _await_check never raises (bar cancellation) and always returns
        # within the deadline.
        async def _check(kind: str, key: str) -> None:
            await queue.put((kind, await _await_check(key, specs[key])))

        # Awaited by both the netrc event and the HyP3 main check.
        earthdata_task = asyncio.create_task(_await_check("earthdata", specs["earthdata"]))

        async def _check_netrc() -> None:
            earthdata, cdse = await asyncio.gather(
                earthdata_task,
                _await_check("cdse", specs["cdse"]),
            )
            await queue.put(("netrc", {
                **_earthdata_fields(earthdata),
                "cdse_connected":     cdse,
                "credit_pool_exists": bool(pool_pairs),
            }))

        async def _check_cds() -> None:
            connected = await _await_check("cds", specs["cds"])
            await queue.put(("cds", {"connected": connected}))

        async def _check_main() -> None:
            # After Earthdata, not beside it: the same ~/.netrc login twice in
            # parallel meant two failed Earthdata logins per panel open for a
            # wrong password. Its own deadline starts when it starts.
            skipped = _hyp3_main_skipped(await earthdata_task)
            if skipped is None:
                skipped = await _await_check("hyp3_main", specs["hyp3_main"])
            await queue.put(("main", skipped))

        tasks = [asyncio.create_task(_check_netrc()),
                 asyncio.create_task(_check_main()),
                 *(asyncio.create_task(_check("pool", f"pool_{i}")) for i in range(len(pool_pairs))),
                 asyncio.create_task(_check_cds())]

        try:
            collected: dict = {"credit_pool": []}
            for _ in range(len(tasks)):
                kind, data = await queue.get()
                if kind == "netrc":
                    # Flat, like the original event the frontend reads.
                    collected.update(data)
                    yield f"data: {json.dumps({'type': 'netrc', **data})}\n\n"
                    continue
                if kind == "main":
                    collected["hyp3"] = data
                elif kind == "pool":
                    collected["credit_pool"].append(data)
                elif kind == "cds":
                    collected["cds_connected"] = data["connected"]
                yield f"data: {json.dumps({'type': kind, 'data': data})}\n\n"
        finally:
            # The browser closed the stream early: stop waiting on the checks
            # (their threads are detached, not killed; see _CheckRun.detach).
            for t in (earthdata_task, *tasks):
                t.cancel()

        # Keep pool order stable (as in /api/auth-status), not completion order.
        order = {u: i for i, (u, _) in enumerate(pool_pairs)}
        collected["credit_pool"].sort(key=lambda r: order.get(r.get("username"), len(order)))
        collected["credit_pool_exists"] = bool(pool_pairs) and _is_file(state._CREDIT_POOL)
        _publish_auth_status(collected, generation)
        yield f"data: {json.dumps({'type': 'done'})}\n\n"

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/api/credentials/earthdata")
async def save_earthdata_credentials(body: CredentialsBody):
    if not body.username or not body.password:
        raise HTTPException(status_code=400, detail="username and password required")
    await asyncio.to_thread(_netrc_upsert, "urs.earthdata.nasa.gov", body.username, body.password)
    await asyncio.to_thread(_netrc_upsert, "asf.alaska.edu", body.username, body.password)
    return {"ok": True}


@router.post("/api/credentials/cdse")
async def save_cdse_credentials(body: CredentialsBody):
    if not body.username or not body.password:
        raise HTTPException(status_code=400, detail="username and password required")
    await asyncio.to_thread(_netrc_upsert, "dataspace.copernicus.eu", body.username, body.password)
    return {"ok": True}


@router.post("/api/credentials/cds")
async def save_cds_credentials(body: CredentialsBody):
    if not body.token:
        raise HTTPException(status_code=400, detail="token required")
    def _write():
        state._CDSAPIRC.write_text(f"url: https://cds.climate.copernicus.eu/api\nkey: {body.token}\n")
    await asyncio.to_thread(_write)
    return {"ok": True}


@router.post("/api/credentials/credit-pool")
async def save_credit_pool_entry(body: CredentialsBody):
    if not body.username or not body.password:
        raise HTTPException(status_code=400, detail="username and password required")
    def _append():
        existing = state._CREDIT_POOL.read_text().splitlines() if state._CREDIT_POOL.is_file() else []
        lines = [l for l in existing if not l.startswith(f"{body.username}:")]
        lines.append(f"{body.username}:{body.password}")
        state._CREDIT_POOL.write_text("\n".join(lines) + "\n")
        state._CREDIT_POOL.chmod(0o600)
    await asyncio.to_thread(_append)
    return {"ok": True}


@router.delete("/api/credentials/credit-pool/{username}")
async def delete_credit_pool_entry(username: str):
    def _remove():
        if not state._CREDIT_POOL.is_file():
            return
        lines = [l for l in state._CREDIT_POOL.read_text().splitlines() if not l.startswith(f"{username}:")]
        state._CREDIT_POOL.write_text("\n".join(lines) + "\n")
    await asyncio.to_thread(_remove)
    return {"ok": True}
