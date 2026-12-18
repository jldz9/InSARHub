"""Tier 2 -- which logins the credential checks attempt, and with what.

Every check is a real login against Earthdata, so a needless one is a failed
login on the user's account and a careless one can put a password where it
does not belong. Pinned here, under the hermetic ``_auth_fakes``:

* a password HTTP basic auth cannot carry (outside Latin-1) is never sent;
  its row is ``invalid_credentials`` and says why, without quoting it;
* an exception nobody classified is reported by its type only;
* once Earthdata rejects the ~/.netrc password, HyP3 (which logs in with the
  same credentials) is not tried; HyP3 main starts only after Earthdata
  answered, so the same login is never attempted twice in parallel;
* HyP3 main logs in with the ~/.netrc entry the row reports, whatever
  ``$NETRC`` says.
"""
from __future__ import annotations

import asyncio
import threading
import time

import pytest

import _auth_fakes as fk
import insarhub.app.routes.auth as auth
import insarhub.app.state as state

# The api_client fixture swaps _build_auth_status for a static answer.
REAL_BUILD_AUTH_STATUS = auth._build_auth_status

CANNOT_SEND = "contains characters HTTP basic auth cannot send"


@pytest.fixture
def net(monkeypatch, tmp_path):
    fake = fk.install_fake_auth_net(monkeypatch, tmp_path)
    monkeypatch.setattr(state, "_auth_cache", None)
    yield fake
    assert not fake.unexpected, [c.url for c in fake.unexpected]
    fk.wait_until(lambda: not fk.auth_check_threads(), 10)


def _redirect_to_cumulus(req):
    return fk.make_response(req, 302, {"Location": f"https://{fk.CUMULUS_HOST}/login?code={fk.OAUTH_CODE}"})


# ── F3: credentials basic auth cannot send ───────────────────────────────────

UNSENDABLE = [
    pytest.param("netrc", fk.USER, "Secret中pw", id="netrc-password"),
    pytest.param("pool", "pool_unicode", "Pö中文x", id="pool-password"),
    pytest.param("pool", "pool_用户", "Plain-Pass-1", id="pool-username"),
]


@pytest.mark.parametrize("account, user, password", UNSENDABLE)
def test_unsendable_credentials_make_no_request_and_say_why(net, account, user, password):
    """No request goes out, the row is invalid_credentials with a sentence
    saying basic auth cannot send the characters, and no character of the
    password appears. If this fails, the user gets codec gibberish that
    quotes their password, or a doomed login is attempted."""
    if account == "netrc":
        net.write_netrc((fk.EDL_HOST, user, password))
        earthdata = auth._check_earthdata()
        assert earthdata["status"] == "invalid_credentials", earthdata
        assert CANNOT_SEND in earthdata["detail"], earthdata
        assert fk.leaked_fragments(earthdata, password) == [], earthdata
        row = auth._check_hyp3_account()
    else:
        row = auth._check_hyp3_account(user, password)
    assert row["error_kind"] == "invalid_credentials", row
    assert CANNOT_SEND in row["error_detail"] and CANNOT_SEND in row["error"], row
    assert fk.leaked_fragments(row, password) == [], row
    assert net.calls == []


def test_latin1_password_is_still_sent(net):
    """'ö' is Latin-1, so basic auth can carry it: the login is attempted.
    If this fails, the up-front check rejects passwords that work."""
    net.valid.add(("pool_latin1", "Pö-ssword"))
    row = auth._check_hyp3_account("pool_latin1", "Pö-ssword")
    assert row["error_kind"] is None, row
    assert [c.basic_auth for c in net.calls_to(fk.EDL_HOST, "/oauth/authorize")] == [("pool_latin1", "Pö-ssword")]


def _encode_error():
    return UnicodeEncodeError("latin-1", "Secret中pw", 6, 7, "ordinal not in range(256)")


def test_unclassified_earthdata_exception_is_reported_by_type_only(net):
    """An exception that is neither a transport error nor an HTTP answer is
    named by type, never by its text. If this fails, an exception message
    (which may quote a password) reaches the panel."""
    net.write_netrc((fk.EDL_HOST, fk.USER, fk.PASSWORD))
    net.edl_tokens = _encode_error()
    result = auth._check_earthdata()
    assert result["status"] == "unknown", result
    assert "(UnicodeEncodeError)" in result["detail"], result
    assert fk.leaked_fragments(result, "Secret中pw") == [] and "codec" not in result["detail"], result


def test_unclassified_hyp3_exception_is_reported_by_type_only(net):
    """Same for a HyP3 login: ``error`` is the type name and the detail names
    only the type. If this fails, the raw exception text reaches the row."""
    net.write_netrc((fk.EDL_HOST, fk.USER, fk.PASSWORD))
    net.authorize = _encode_error()
    row = auth._check_hyp3_account()
    assert row["error"] == "UnicodeEncodeError", row
    assert row["error_kind"] == "unknown" and "(UnicodeEncodeError)" in row["error_detail"], row
    assert fk.leaked_fragments(row, "Secret中pw") == [] and "codec" not in str(row), row


# ── F4: a rejected ~/.netrc password is tried once ───────────────────────────

def _netrc_logins(net, path):
    return [c for c in net.calls_to(fk.EDL_HOST, path) if c.basic_auth and c.basic_auth[0] == fk.USER]


@pytest.mark.parametrize("via", ["stream", "refresh"])
def test_wrong_netrc_password_is_one_earthdata_login_and_no_hyp3_login(net, api_client, monkeypatch, via):
    """Earthdata rejects the ~/.netrc password: exactly one Earthdata login
    (/api/users/tokens) and no HyP3 login (/oauth/authorize) with it; the
    main row is invalid_credentials and says its login was not attempted.
    Pool accounts are still checked. If this fails, every panel open costs
    the account a second failed Earthdata login."""
    net.write_netrc((fk.EDL_HOST, fk.USER, "Wrong-Pa55"))
    net.write_pool(*(f"{u}:{p}" for u, p in fk.POOL_USERS[:1]))
    net.valid = set(fk.POOL_USERS[:1])
    net.calls.clear()
    if via == "stream":
        events = fk.read_stream_via_client(api_client)
        main = next(e for e in events if e["type"] == "main")["data"]
        pool = [e["data"] for e in events if e["type"] == "pool"]
    else:
        monkeypatch.setattr(auth, "_build_auth_status", REAL_BUILD_AUTH_STATUS)
        body = fk.run_bounded(lambda: api_client.get("/api/auth-status", params={"refresh": True}), 15).json()
        main, pool = body["hyp3"], body["credit_pool"]

    assert len(_netrc_logins(net, "/api/users/tokens")) == 1
    assert _netrc_logins(net, "/oauth/authorize") == []
    assert main["error_kind"] == "invalid_credentials", main
    assert "not attempted" in main["error_detail"], main
    assert [a["error_kind"] for a in pool] == [None], pool


@pytest.mark.parametrize("via", ["stream", "build"])
def test_hyp3_main_login_starts_only_after_earthdata_answered(net, via):
    """With a correct password both logins run, but HyP3 main's starts only
    once the Earthdata check has its answer. If this fails, the two logins
    with the same credentials run in parallel again (and a wrong password
    is a double failed login)."""
    net.write_netrc((fk.EDL_HOST, fk.USER, fk.PASSWORD))
    answered = threading.Event()
    seen_by_main: list[bool] = []

    def tokens(req):
        time.sleep(0.3)
        answered.set()
        return fk.make_response(req, 200)

    def authorize(req):
        seen_by_main.append(answered.is_set())
        return _redirect_to_cumulus(req)

    net.edl_tokens, net.authorize = tokens, authorize
    if via == "stream":
        fk.run_bounded(lambda: asyncio.run(fk.read_stream()), 10)
    else:
        fk.run_bounded(REAL_BUILD_AUTH_STATUS, 10)
    assert seen_by_main == [True], "HyP3 main's login began before Earthdata had answered"


# ── F5: HyP3 main uses the ~/.netrc entry it reports ─────────────────────────

def test_hyp3_main_logs_in_with_the_netrc_entry_not_dollar_netrc(net, monkeypatch, tmp_path):
    """``$NETRC`` naming another file does not change who HyP3 main logs in
    as: HyP3() gets the ~/.netrc entry explicitly. If this fails, the row
    shows one user while another account is logged in (and its password is
    not the one scrubbed from errors)."""
    import hyp3_sdk

    other = tmp_path / "other_netrc"
    other.write_text(f"machine {fk.EDL_HOST}\n    login someone_else\n    password Other-Pa55\n")
    monkeypatch.setenv("NETRC", str(other))
    net.write_netrc((fk.EDL_HOST, fk.USER, fk.PASSWORD))

    constructed: list[dict] = []
    real_hyp3 = hyp3_sdk.HyP3

    class SpyHyP3(real_hyp3):
        def __init__(self, *args, **kwargs):
            constructed.append(dict(kwargs, _args=args))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(hyp3_sdk, "HyP3", SpyHyP3)
    row = auth._check_hyp3_account()

    assert row["error_kind"] is None and row["username"] == fk.USER, row
    assert len(constructed) == 1
    assert constructed[0].get("username") == fk.USER and constructed[0].get("password") == fk.PASSWORD
    sent_as = {c.basic_auth for c in net.calls_to(fk.EDL_HOST, "/oauth/authorize")}
    assert sent_as == {(fk.USER, fk.PASSWORD)}, sent_as
