"""A password character, and its position, reached the Credentials panel.

Fixed in:   unreleased
Symptom:    With a ~/.netrc password such as ``Secret中pw`` (any character
            outside Latin-1), the Earthdata row's detail and the HyP3 main
            row's ``error``/``error_detail`` read "'latin-1' codec can't
            encode character '\\u4e2d' in position 6: ordinal not in
            range(256)". A pool password ``Pö中文x`` gave "can't encode
            characters in position 2-3". The text went out in
            /api/auth-status, the netrc/main/pool SSE events and
            ``state._auth_cache``. It names a password character and where it
            sits, and tells the user nothing they can act on.
Root cause: requests encodes HTTP basic auth as Latin-1 and raises
            UnicodeEncodeError before sending. The checks put ``str(exc)``
            through ``_scrub``, which removes only the *whole* password as a
            literal substring, so the fragment survived. The fix checks the
            credentials up front (no request is made; the row says the
            password contains characters basic auth cannot send) and reduces
            any unclassified exception to its type name.

The leak check is per character (``_auth_fakes.leaked_fragments``): whole
passwords, each non-ASCII character raw or escaped, and "position N".
"""
from __future__ import annotations

import logging
import re

import pytest

import _auth_fakes as fk

BUG = {
    "id": "auth-detail-leaks-password-fragment",
    "fixed_in": "unreleased",
    "area": "gui/auth",
}

NETRC_PASSWORD = "Secret中pw"
POOL_USER, POOL_PASSWORD = "pool_unicode", "Pö中文x"

# Either a sentence about basic auth / the characters, or the exception type
# alone. Deliberately not the exact wording.
_EXPLAINS = re.compile(r"basic auth|latin-?1|cannot send|can't send|unsupported character", re.I)


def _explains_or_names_type(text: str) -> bool:
    return bool(_EXPLAINS.search(text)) or "UnicodeEncodeError" in text


@pytest.fixture
def unicode_passwords(monkeypatch, tmp_path):
    import insarhub.app.state as state

    net = fk.install_fake_auth_net(monkeypatch, tmp_path)
    net.write_netrc((fk.EDL_HOST, fk.USER, NETRC_PASSWORD))
    net.write_pool(f"{POOL_USER}:{POOL_PASSWORD}")
    monkeypatch.setattr(state, "_auth_cache", None)
    log = fk.ListHandler()
    logging.getLogger("insarhub").addHandler(log)
    try:
        yield net, log
    finally:
        logging.getLogger("insarhub").removeHandler(log)
        fk.wait_until(lambda: not fk.auth_check_threads(), 10)


def test_no_password_fragment_reaches_the_panel_cache_or_log(unicode_passwords):
    """If this fails, a password character (and its position) is sent to the
    browser, kept in the cached status, or written to the server log."""
    from fastapi.testclient import TestClient

    import insarhub.app.state as state
    from insarhub.app.api import app

    net, log = unicode_passwords
    with TestClient(app) as client:
        status = fk.run_bounded(lambda: client.get("/api/auth-status", params={"refresh": True}), 15)
        events = fk.read_stream_via_client(client)
    assert status.status_code == 200, status.text
    status = status.json()

    secrets = (NETRC_PASSWORD, POOL_PASSWORD)
    assert fk.leaked_fragments(status, *secrets) == [], status
    assert fk.leaked_fragments(events, *secrets) == [], events
    assert fk.leaked_fragments(state._auth_cache, *secrets) == [], state._auth_cache
    assert fk.leaked_fragments(" | ".join(log.messages()), *secrets) == [], log.messages()

    # Each affected row still says something the user can act on.
    pool = next(a for a in status["credit_pool"] if a["username"] == POOL_USER)
    for text in (status["earthdata_detail"], status["hyp3"]["error_detail"], pool["error_detail"]):
        assert _explains_or_names_type(text), text
    assert status["earthdata_connected"] is False
    assert status["hyp3"]["error_kind"] is not None and pool["error_kind"] is not None
    assert not net.unexpected, [c.url for c in net.unexpected]
