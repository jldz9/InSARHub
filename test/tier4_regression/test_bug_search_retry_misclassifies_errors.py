"""search()'s retry loop retried the wrong ASF errors and gave up on the right ones.

Fixed in:   unreleased
Symptom:    Reproduced by code review against the first version of the retry
            hardening (the one that replaced "retry every Exception"):
            * common, short-lived outages killed the search on the first
              attempt instead of backing off: a CMR 503/504 whose body is an
              HTML page from the load balancer, a 200 whose JSON was truncated
              in transit, and a connection dropped mid-body
              (ChunkedEncodingError);
            * a CMR ``400 Bad Request`` -- the query itself rejected, which no
              amount of waiting fixes -- was retried on the full 2, 4, ... 512 s
              schedule, so the user waited ~17 minutes to see CMR's message;
            * (found in a second review) a gateway 503 whose body is JSON but
              not CMR's ``{"errors": ...}`` -- e.g.
              ``{"message": "Service Unavailable"}`` -- killed the search on
              the first attempt.
Root cause: Transience was decided by class membership in
            ``(ASFSearchError, requests.ConnectionError, requests.Timeout)``.
            asf_search 13's ``get_page()`` calls ``response.json()`` while
            handling the ``HTTPError``, so a non-JSON error page surfaces as
            ``requests.exceptions.JSONDecodeError`` (a ValueError, not in the
            tuple); a truncated body raises the same class; and
            ``ChunkedEncodingError`` is a RequestException but not a
            ConnectionError. Meanwhile ``ASFSearch4xxError`` subclasses
            ``ASFSearchError``, so every 4xx counted as transient. The fix
            (``_is_transient_search_error``) classifies RequestException first
            and decides by the HTTP status behind the error -- from the
            response on the exception chain or the ``HTTP <code>:`` prefix --
            retrying 5xx, 408, 429 and status-less network failures, and raising
            any other 4xx at once. For the gateway JSON body, get_page()'s
            ``response.json()['errors']`` raises ``KeyError('errors')`` while
            handling the HTTPError -- neither a RequestException nor an
            ASFSearchError -- so it fell through to "deterministic". The fix
            also retries any exception whose chain carries a real 5xx/408/429
            response (``_response_status``; the response object only, never
            the message text).

Every error here is built the way asf_search 13.0.0 raises it (see the
``*_error`` helpers in test/_asf_fakes.py). Reverting the classification to the
tuple above fails every case in this file.
"""
from __future__ import annotations

import pytest
import requests
from asf_search.exceptions import ASFSearch4xxError

from _asf_fakes import (FULL_BACKOFF, MAX_ATTEMPTS, PAROWAN_AOI, PAROWAN_END,
                        PAROWAN_PATH, PAROWAN_START, fake_product, get_page_error,
                        install_fake_asf, truncated_json_error)

BUG = {
    "id": "search-retry-misclassifies-errors",
    "fixed_in": "unreleased",
    "area": "downloader/search",
}


@pytest.fixture
def downloader(tmp_path):
    from insarhub.core.registry import Downloader
    return Downloader.create("S1_SLC", intersectsWith=PAROWAN_AOI, start=PAROWAN_START,
                             end=PAROWAN_END, relativeOrbit=PAROWAN_PATH, workdir=tmp_path)


@pytest.mark.parametrize("make_error", [
    pytest.param(lambda: get_page_error(503, "<html><body><h1>503 Service Unavailable</h1>"
                                             "</body></html>"),
                 id="503-html-page"),
    pytest.param(lambda: get_page_error(504, "<html><body><h1>504 Gateway Time-out</h1>"
                                             "</body></html>"),
                 id="504-html-page"),
    pytest.param(truncated_json_error, id="truncated-200-json"),
    pytest.param(lambda: requests.exceptions.ChunkedEncodingError(
        "('Connection broken: ConnectionResetError(104, \"Connection reset by peer\")', "
        "ConnectionResetError(104, 'Connection reset by peer'))"),
        id="connection-dropped-mid-body"),
])
def test_outage_that_clears_is_retried_and_the_search_recovers(make_error, downloader,
                                                               monkeypatch):
    """Two failed attempts, then CMR answers: three calls, waits of 2 s and 4 s,
    and the results come back. If this fails, a transient outage (an HTML
    503/504 page, a truncated body, a dropped connection) again aborts the
    search on its first attempt."""
    error = make_error()
    assert isinstance(error, requests.exceptions.RequestException), (
        "sanity: asf_search surfaces these as requests exceptions")
    product = fake_product()
    rec = install_fake_asf(monkeypatch, [error, error, [product]])

    results = downloader.search()

    assert len(rec.calls) == 3, f"not retried: {len(rec.calls)} call(s)"
    assert rec.sleeps == [2, 4]
    assert [p for group in results.values() for p in group] == [product]


def test_cmr_400_is_raised_on_the_first_attempt(downloader, monkeypatch):
    """CMR rejecting the query (HTTP 400, raised by get_page() as
    ASFSearch4xxError from the HTTPError) reaches the caller at once: one call,
    no sleep, the same exception object. If this fails, a malformed query again
    waits out ~17 minutes of backoff (FULL_BACKOFF) before the user sees why."""
    error = get_page_error(400, '{"errors": ["Polygon is not valid: self-intersection"]}')
    assert type(error) is ASFSearch4xxError, "sanity: get_page() raises ASFSearch4xxError"
    assert error.__cause__.response.status_code == 400, "sanity: chained from the HTTPError"
    rec = install_fake_asf(monkeypatch, [error] * MAX_ATTEMPTS)

    with pytest.raises(ASFSearch4xxError) as raised:
        downloader.search()

    assert raised.value is error
    assert len(rec.calls) == 1, (
        f"a CMR 400 was retried: {len(rec.calls)} calls, backoff {rec.sleeps} "
        f"(the full schedule is {sum(FULL_BACKOFF)} s)")
    assert rec.sleeps == []


def test_gateway_503_with_a_json_body_without_errors_is_retried(downloader, monkeypatch):
    """The exact second-review input: CMR's gateway answers 503 with
    ``{"message": "Service Unavailable"}``. get_page() raises KeyError('errors')
    with the HTTPError on __context__. Two such failures then a good answer:
    three calls, waits of 2 s and 4 s, results returned. If this fails, a
    short gateway outage again aborts the search on its first attempt."""
    error = get_page_error(503, '{"message": "Service Unavailable"}')
    assert type(error) is KeyError and error.__context__.response.status_code == 503, (
        "sanity: built the way get_page() raises it")
    product = fake_product()
    rec = install_fake_asf(monkeypatch, [error, error, [product]])

    results = downloader.search()

    assert len(rec.calls) == 3, f"not retried: {len(rec.calls)} call(s)"
    assert rec.sleeps == [2, 4]
    assert [p for group in results.values() for p in group] == [product]
