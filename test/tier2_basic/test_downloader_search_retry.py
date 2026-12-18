"""ASF_Base_Downloader.search() retries only failures that can go away.

search() wraps ``asf.search`` in a 10-attempt loop with 2**attempt seconds of
backoff (2, 4, ... 512 s; 1022 s in total). That is right for a flaky network
or a CMR 5xx, and exactly wrong for a deterministic failure: a ``TypeError``
from an unknown keyword, or a CMR 400 rejecting the query, fails identically on
every attempt, so retrying it only turns an instant, readable failure into a
17-minute silent hang.

The contract pinned here (``_is_transient_search_error`` in asf_base.py):

* RETRIED, on the unchanged schedule, with the original exception propagating
  after the 10th attempt:
  - ``requests`` network failures: ``ConnectionError``, ``Timeout``,
    ``ChunkedEncodingError``, an ``SSLError`` that is not a certificate
    failure (a dropped handshake, "EOF occurred in violation of protocol"),
    and a ``ProxyError`` that is not one either (a proxy briefly refusing);
  - ``requests.exceptions.JSONDecodeError`` with no 4xx behind it: a 503/504
    whose body is an HTML page (asf_search's ``get_page()`` calls
    ``response.json()`` while handling the ``HTTPError``) and a 200 whose JSON
    was truncated in transit;
  - ``ASFSearch5xxError`` and any other ``ASFSearchError`` (asf_search's CMR
    timeout wrapper);
  - HTTP 408 and 429, decided: backing off is the right answer to a request
    timeout and a rate limit. The status is read from the message prefix
    (``HTTP 429: ...``) or from the ``HTTPError`` response in the exception
    chain;
  - ANY exception whose chain carries a real HTTP response with a 5xx/408/429
    status: a gateway 503/429 whose JSON body has no ``errors`` key reaches us
    as ``KeyError('errors')`` raised while get_page() handled the HTTPError.
    Only the response object counts here, never the message text.
* RAISED AT ONCE (one call, no sleep, the same exception object):
  - every other 4xx (CMR rejecting the query), whether the status is in the
    message or only on the chained ``HTTPError``, and a JSONDecodeError from a
    403 HTML page;
  - an ``ASFSearch4xxError`` whose status cannot be determined (conservative:
    wrongly retrying costs ~17 minutes, wrongly not retrying costs a re-run);
  - request-side misconfiguration: ``InvalidURL``, ``MissingSchema``,
    ``InvalidSchema``, ``InvalidHeader``, ...;
  - ``TooManyRedirects``: a redirect loop between the same servers loops the
    same way on every attempt;
  - a TLS certificate-verification failure, however it arrives: an
    ``SSLError`` with ``CERTIFICATE_VERIFY_FAILED`` in its text or an
    ``ssl.SSLCertVerificationError`` in its chain, or a ``ProxyError``
    carrying that text (an HTTPS proxy re-signing traffic);
  - ``TypeError``, ``ValueError``, ``KeyError``, ``AttributeError`` -- including
    the same ``KeyError('errors')`` path when the response behind it is a 400,
    and a ``KeyError``/``ValueError`` whose MESSAGE merely says
    ``HTTP 503:`` with no response on its chain (text cannot pass for a
    status).
* every retry line says which attempt failed out of how many, and how long the
  wait is (``attempt 2/10`` ... ``4s``).

HTTP failures are built the way asf_search 13 raises them (see the ``*_error``
helpers in ``test/_asf_fakes.py``). ``asf.search`` and the backoff sleep are
faked, so this file never touches the network and never really waits.
"""
from __future__ import annotations

import re
import ssl

import pytest
import requests
from asf_search.exceptions import ASFSearch4xxError, ASFSearch5xxError, ASFSearchError

from _asf_fakes import (FULL_BACKOFF, MAX_ATTEMPTS, PAROWAN_AOI, PAROWAN_END,
                        PAROWAN_PATH, PAROWAN_START, chained_4xx_error, fake_product,
                        get_page_error, http_error, install_fake_asf,
                        truncated_json_error)

_ANSI = re.compile(r"\x1b\[[0-9;]*m")

_CERT_TEXT = ("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: "
              "unable to get local issuer certificate")


def _ssl_error_from_cert_verification() -> BaseException:
    """An SSLError whose only cert signal is the SSLCertVerificationError it
    was raised from (its own text says nothing about certificates)."""
    try:
        raise requests.exceptions.SSLError("HTTPSConnectionPool: Max retries exceeded") \
            from ssl.SSLCertVerificationError(1, "certificate verify failed")
    except requests.exceptions.SSLError as err:
        return err


def _bare(exc_type, message) -> BaseException:
    """An exception with no chain at all, so no HTTP response can be found."""
    err = exc_type(message)
    assert err.__cause__ is None and err.__context__ is None
    return err

# Each case is a zero-argument factory, so every test raises a fresh exception
# object and "the same object propagates" is checked against that test's own.
_RETRIED = [
    pytest.param(lambda: ASFSearchError("Connection Error (Timeout): CMR took too long"),
                 id="ASFSearchError-cmr-timeout"),
    pytest.param(lambda: ASFSearch5xxError("HTTP 503: Service Unavailable"),
                 id="ASFSearch5xxError-message"),
    pytest.param(lambda: get_page_error(503), id="ASFSearch5xxError-get_page-503"),
    pytest.param(lambda: ASFSearch4xxError("HTTP 429: ['Too Many Requests']"),
                 id="429-message-only"),
    pytest.param(lambda: ASFSearch4xxError("HTTP 408: ['Request Timeout']"),
                 id="408-message-only"),
    pytest.param(lambda: chained_4xx_error(429), id="429-chained-from-HTTPError"),
    pytest.param(lambda: chained_4xx_error(408), id="408-chained-from-HTTPError"),
    pytest.param(lambda: get_page_error(429), id="429-get_page"),
    pytest.param(lambda: get_page_error(503, "<html><body>503 Service Unavailable</body></html>"),
                 id="JSONDecodeError-503-html"),
    pytest.param(lambda: get_page_error(504, "<html><body>504 Gateway Time-out</body></html>"),
                 id="JSONDecodeError-504-html"),
    pytest.param(truncated_json_error, id="JSONDecodeError-truncated-200"),
    pytest.param(lambda: http_error(503), id="HTTPError-503"),
    pytest.param(lambda: requests.exceptions.ChunkedEncodingError(
        "Connection broken: ConnectionResetError(104, 'Connection reset by peer')"),
        id="ChunkedEncodingError"),
    pytest.param(lambda: requests.exceptions.ConnectionError("Connection reset by peer"),
                 id="ConnectionError"),
    pytest.param(lambda: requests.exceptions.ReadTimeout("Read timed out. (read timeout=30)"),
                 id="ReadTimeout"),
    pytest.param(lambda: requests.exceptions.Timeout("timed out"), id="Timeout"),
    pytest.param(lambda: get_page_error(503, '{"message": "Service Unavailable"}'),
                 id="KeyError-errors-503-json-without-errors"),
    pytest.param(lambda: get_page_error(429, '{"message": "Too Many Requests"}'),
                 id="KeyError-errors-429-json-without-errors"),
    pytest.param(lambda: requests.exceptions.SSLError(
        "EOF occurred in violation of protocol (_ssl.c:2427)"), id="SSLError-handshake-EOF"),
    pytest.param(lambda: requests.exceptions.ProxyError("Unable to connect to proxy"),
                 id="ProxyError-refused"),
]

_RAISED_AT_ONCE = [
    pytest.param(lambda: ASFSearch4xxError("HTTP 400: Bad Request"), id="400-message-only"),
    pytest.param(lambda: chained_4xx_error(400), id="400-chained-from-HTTPError"),
    pytest.param(lambda: get_page_error(400), id="400-get_page"),
    pytest.param(lambda: chained_4xx_error(403), id="403-chained-from-HTTPError"),
    pytest.param(lambda: ASFSearch4xxError("Bad Request"), id="4xx-without-status"),
    pytest.param(lambda: get_page_error(403, "<html><body>Access blocked</body></html>"),
                 id="JSONDecodeError-403-html"),
    pytest.param(lambda: http_error(400), id="HTTPError-400"),
    pytest.param(lambda: requests.exceptions.InvalidURL("Invalid URL 'http://'"),
                 id="InvalidURL"),
    pytest.param(lambda: requests.exceptions.InvalidProxyURL("Please check proxy URL"),
                 id="InvalidProxyURL"),
    pytest.param(lambda: requests.exceptions.MissingSchema("No scheme supplied"),
                 id="MissingSchema"),
    pytest.param(lambda: requests.exceptions.InvalidSchema("No connection adapters"),
                 id="InvalidSchema"),
    pytest.param(lambda: requests.exceptions.InvalidHeader("Invalid leading whitespace"),
                 id="InvalidHeader"),
    pytest.param(lambda: requests.exceptions.URLRequired("A valid URL is required"),
                 id="URLRequired"),
    pytest.param(lambda: requests.exceptions.InvalidJSONError("Object is not JSON serializable"),
                 id="InvalidJSONError-request-body"),
    pytest.param(lambda: TypeError("search() got an unexpected keyword argument 'bogus'"),
                 id="TypeError"),
    pytest.param(lambda: ValueError("Invalid int or range: '?'"), id="ValueError"),
    pytest.param(lambda: KeyError("pathNumber"), id="KeyError"),
    pytest.param(lambda: AttributeError("'NoneType' object has no attribute 'properties'"),
                 id="AttributeError"),
    pytest.param(lambda: get_page_error(400, '{"message": "Bad Request"}'),
                 id="KeyError-errors-400-json-without-errors"),
    pytest.param(lambda: _bare(KeyError, "HTTP 503: x"), id="KeyError-503-text-no-chain"),
    pytest.param(lambda: _bare(ValueError, "HTTP 503: x"), id="ValueError-503-text-no-chain"),
    pytest.param(lambda: requests.exceptions.SSLError(_CERT_TEXT), id="SSLError-cert-verify-text"),
    pytest.param(lambda: requests.exceptions.ProxyError(
        f"HTTPSConnectionPool(host='cmr.earthdata.nasa.gov', port=443): Max retries exceeded "
        f"(Caused by ProxyError('Unable to connect to proxy', SSLError({_CERT_TEXT!r}))))"),
        id="ProxyError-cert-verify-text"),
    pytest.param(_ssl_error_from_cert_verification, id="SSLError-from-SSLCertVerificationError"),
    pytest.param(lambda: requests.exceptions.TooManyRedirects("Exceeded 30 redirects."),
                 id="TooManyRedirects"),
]


def test_keyerror_cases_are_built_the_way_get_page_raises_them():
    """Sanity for the KeyError('errors') cases above: asf_search's get_page()
    looks up ``response.json()['errors']`` while handling the HTTPError, so a
    JSON body without that key surfaces as KeyError with the HTTPError (and its
    response) on ``__context__``. If this fails, the fake no longer matches how
    asf_search raises, and the retry cases above prove nothing."""
    for status in (503, 429, 400):
        err = get_page_error(status, '{"message": "x"}')
        assert type(err) is KeyError and err.args == ("errors",)
        assert isinstance(err.__context__, requests.exceptions.HTTPError)
        assert err.__context__.response.status_code == status


@pytest.fixture
def downloader(tmp_path):
    from insarhub.core.registry import Downloader
    return Downloader.create("S1_SLC", intersectsWith=PAROWAN_AOI, start=PAROWAN_START,
                             end=PAROWAN_END, relativeOrbit=PAROWAN_PATH, workdir=tmp_path)


def _clean(text: str) -> list[str]:
    return [_ANSI.sub("", line) for line in text.splitlines()]


@pytest.mark.parametrize("make_error", _RAISED_AT_ONCE)
def test_deterministic_error_is_raised_at_once_without_backoff(make_error, downloader,
                                                               monkeypatch):
    """A failure that recurs identically on every attempt -- a 4xx other than
    408/429 (including one whose status is unknown), a request we built wrong,
    or a TypeError/ValueError/KeyError/AttributeError from the query -- is raised
    on the first attempt, unchanged. If this fails, search() sleeps through its
    ~17-minute backoff on an error retrying cannot fix: the hang users saw for
    --stack_from_id, or for a CMR 400 on a malformed query."""
    error = make_error()
    rec = install_fake_asf(monkeypatch, [error] * MAX_ATTEMPTS)

    with pytest.raises(type(error)) as raised:
        downloader.search()

    assert raised.value is error, "the original exception must propagate unchanged"
    assert len(rec.calls) == 1, f"retried a deterministic error: {len(rec.calls)} calls"
    assert rec.sleeps == [], f"slept {rec.sleeps} before re-raising a deterministic error"


@pytest.mark.parametrize("make_error", _RETRIED)
def test_transient_error_is_retried_on_the_unchanged_schedule(make_error, downloader,
                                                              monkeypatch):
    """Two transient failures then a good response: three calls, waits of 2 s and
    4 s, and the third call's results come back. If this fails, search() stopped
    retrying a failure that clears on its own (a CMR 5xx, an HTML 503/504 page, a
    truncated body, a dropped connection, a 408/429) or changed the schedule, and
    a single CMR hiccup now kills a search that used to recover."""
    error = make_error()
    product = fake_product()
    rec = install_fake_asf(monkeypatch, [error, error, [product]])

    results = downloader.search()

    assert len(rec.calls) == 3, f"expected 2 retries, got {len(rec.calls)} call(s)"
    assert rec.sleeps == [2, 4]
    assert [p for group in results.values() for p in group] == [product]


@pytest.mark.parametrize("make_error", _RETRIED)
def test_persistent_transient_error_exhausts_the_schedule_then_propagates(make_error, downloader,
                                                                          monkeypatch):
    """A transient error that never clears: all 10 attempts, the full 2..512 s
    schedule between them, then the ORIGINAL exception (not a wrapper) reaches
    the caller. If this fails, the retry budget or schedule changed, or the
    caller gets an exception it cannot match on (e.g. ASFSearchError swallowed)."""
    error = make_error()
    rec = install_fake_asf(monkeypatch, [error] * MAX_ATTEMPTS)

    with pytest.raises(type(error)) as raised:
        downloader.search()

    assert raised.value is error
    assert len(rec.calls) == MAX_ATTEMPTS
    assert rec.sleeps == FULL_BACKOFF


def test_retry_lines_report_attempt_number_and_wait(downloader, monkeypatch, capsys):
    """Each retry prints `attempt N/10` and the wait in seconds next to the error.
    If this fails, a user watching a slow search sees only a repeating
    `Search failed: <error>` and cannot tell a retry from a hang, nor how long
    it will be until the next try."""
    error = ASFSearchError("CMR query timed out")
    rec = install_fake_asf(monkeypatch, [error] * MAX_ATTEMPTS)

    with pytest.raises(ASFSearchError):
        downloader.search()

    lines = [l for l in _clean(capsys.readouterr().out) if "CMR query timed out" in l]
    assert len(rec.sleeps) == MAX_ATTEMPTS - 1
    for attempt, wait in enumerate(rec.sleeps, start=1):
        expected_attempt = f"attempt {attempt}/{MAX_ATTEMPTS}"
        expected_wait = re.compile(rf"(?<![\d.]){wait}s\b")
        matching = [l for l in lines
                    if expected_attempt in l and expected_wait.search(l)]
        assert matching, (
            f"no retry line contains both {expected_attempt!r} and '{wait}s' "
            f"(with the error text); error lines printed were:\n" + "\n".join(lines))


def test_cmr_400_is_raised_at_once_not_retried(downloader, monkeypatch):
    """Decided behaviour for HTTP 4xx: CMR answering ``400 Bad Request`` rejects
    the query itself, and will reject it the same way on every attempt. One
    call, no sleep, and the very ASFSearch4xxError asf_search raised. If this
    fails, a malformed query again spins through ~17 minutes of backoff before
    the user sees CMR's explanation. (408 and 429 are the only retried 4xx; see
    _RETRIED.)"""
    error = ASFSearch4xxError("HTTP 400: Bad Request")
    rec = install_fake_asf(monkeypatch, [error] * MAX_ATTEMPTS)

    with pytest.raises(ASFSearch4xxError) as raised:
        downloader.search()

    assert raised.value is error
    assert len(rec.calls) == 1
    assert rec.sleeps == []

