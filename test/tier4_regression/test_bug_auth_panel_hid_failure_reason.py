"""The Credentials panel showed a bare "error" for every HyP3 account, and a green Earthdata row without logging in.

Fixed in:   unreleased
Symptom:    During an ASF outage, Earthdata Login accepted the login (HTTP 302)
            and then cumulus.asf.alaska.edu/login answered HTTP 502 for every
            account. The GUI showed each HyP3 account (the ~/.netrc one and
            every credit-pool line) as a bare "error", which reads as "your
            password is wrong", while the Earthdata row showed a check mark.
Root cause: _check_hyp3_account() returned only ``{"username", "error":
            str(e)}``, and hyp3_sdk's AuthenticationError text is the same
            "invalid credentials or a connection error" for a 401 and a 502, so
            nothing told them apart. The Earthdata row came from
            ``_netrc_has("urs.earthdata.nasa.gov")``, a substring check of
            ~/.netrc that never contacted Earthdata. The fix reads the failed
            response off the AuthenticationError's exception chain to set
            ``error_kind``/``error_detail``, and _check_earthdata() really
            authenticates against Earthdata Login.

The network is faked at requests' HTTPAdapter.send (test/_auth_fakes.py), so
the real hyp3_sdk login and redirect code produces the failure.
"""
from __future__ import annotations

import pytest

import _auth_fakes as fk

BUG = {
    "id": "auth-panel-hid-failure-reason",
    "fixed_in": "unreleased",
    "area": "gui/auth",
}


@pytest.fixture
def net(monkeypatch, tmp_path):
    fake = fk.install_fake_auth_net(monkeypatch, tmp_path)
    fake.write_netrc((fk.EDL_HOST, fk.USER, fk.PASSWORD))
    fake.write_pool(*(f"{u}:{p}" for u, p in fk.POOL_USERS))
    yield fake
    assert not fake.unexpected, [c.url for c in fake.unexpected]


def test_cumulus_502_is_reported_as_an_asf_outage_not_an_error(net):
    """The incident: Earthdata 302 -> cumulus 502, for every account."""
    from insarhub.app.routes.auth import _build_auth_status

    net.cumulus = 502
    status = _build_auth_status()

    for account in (status["hyp3"], *status["credit_pool"]):
        assert account.get("error_kind") == "service_unavailable", account
        detail = account.get("error_detail") or ""
        assert "HTTP 502" in detail and "ASF login service" in detail, account
    # Sanity: the logins really reached cumulus after Earthdata accepted them.
    assert len(net.calls_to(fk.CUMULUS_HOST)) == 1 + len(fk.POOL_USERS)


def test_earthdata_row_requires_a_real_login(net):
    """A ~/.netrc entry Earthdata rejects must not show as connected."""
    from insarhub.app.routes.auth import _build_auth_status

    net.valid = set()  # Earthdata answers 401 to every password
    status = _build_auth_status()
    assert status["earthdata_connected"] is False, status
    assert status.get("earthdata_status") == "invalid_credentials", status
