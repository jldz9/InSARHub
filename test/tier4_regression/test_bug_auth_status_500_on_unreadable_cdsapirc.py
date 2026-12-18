"""/api/auth-status answered HTTP 500 when ~/.cdsapirc could not be read.

Fixed in:   unreleased
Symptom:    With a ~/.cdsapirc the user could not read (mode 000, or owned by
            another user) or that was not UTF-8, ``GET /api/auth-status``
            returned HTTP 500 and the whole Credentials panel stayed empty --
            Earthdata, HyP3 and the credit pool included, although only the CDS
            row was affected. The server's startup credential check died the
            same way, silently, leaving the cache empty.
Root cause: ``_check_cds_connected`` read the file outside its ``try``, and
            ``_build_auth_status`` collected the checks with an unguarded
            ``fut.result()``, so one check's exception escaped the whole build.
            The fix moves the read inside the ``try`` and runs every check
            under its own error guard (``_CheckRun``), so a failing check is
            just its own row; the startup task now logs a failure instead of
            dying unseen.

Found by the tier-2 strict xfail
``test_auth_status.py::test_build_auth_status_survives_a_check_that_raises``.
"""
from __future__ import annotations

import os

import pytest

import _auth_fakes as fk

BUG = {
    "id": "auth-status-500-on-unreadable-cdsapirc",
    "fixed_in": "unreleased",
    "area": "gui/auth",
}


@pytest.fixture
def net(monkeypatch, tmp_path):
    fake = fk.install_fake_auth_net(monkeypatch, tmp_path)
    fake.write_netrc((fk.EDL_HOST, fk.USER, fk.PASSWORD))
    yield fake
    assert not fake.unexpected, [c.url for c in fake.unexpected]


def _cdsapirc_unreadable(net):
    net.cdsapirc.write_text("url: https://cds.climate.copernicus.eu/api\nkey: abc\n")
    net.cdsapirc.chmod(0)


def _cdsapirc_not_utf8(net):
    net.cdsapirc.write_bytes(b"url: https://cds.climate.copernicus.eu/api\nkey: \xff\xfe\n")


_NOT_ROOT_POSIX = pytest.mark.skipif(
    os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="chmod 0 needs POSIX permissions and a non-root user")


@pytest.mark.parametrize("make_bad", [
    pytest.param(_cdsapirc_unreadable, id="mode-000", marks=_NOT_ROOT_POSIX),
    pytest.param(_cdsapirc_not_utf8, id="not-utf8"),
])
def test_auth_status_answers_with_only_the_cds_row_off(make_bad, net, monkeypatch):
    from fastapi.testclient import TestClient

    import insarhub.app.state as state
    from insarhub.app.api import app

    make_bad(net)
    monkeypatch.setattr(state, "_auth_cache", None)
    try:
        # raise_server_exceptions=False: see the 500 the browser saw.
        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.get("/api/auth-status", params={"refresh": True})
    finally:
        net.cdsapirc.chmod(0o600)

    assert response.status_code == 200, response.text
    status = response.json()
    assert status["cds_connected"] is False
    assert status["earthdata_status"] == "ok"
    assert status["hyp3"]["error_kind"] is None
