"""Hermetic stand-ins for asf_search.search() and InSARHub's retry backoff.

``ASF_Base_Downloader.search()`` calls ``asf.search(**opts)`` inside a retry
loop that sleeps 2, 4, ... 512 s between attempts. Tests that exercise it need
both halves replaced: no network, and no real waiting. ``install_fake_asf``
does that and records what happened, so a test can assert on

* ``rec.calls``  -- the kwargs of every ``asf.search`` call, in order,
  including calls the signature check then rejects;
* ``rec.sleeps`` -- every backoff wait InSARHub requested, in seconds;
* ``rec.granule_calls`` -- the arguments of every ``asf.granule_search`` call
  (the ``granule_names`` path of search()). It returns ``granule_results``
  (default ``[]``); :func:`fake_product` builds entries the grouping accepts.

The fake binds each call's kwargs against the *installed* ``asf_search.search``
signature first, so an unknown keyword raises ``TypeError`` exactly like the
real call does -- just without the round trip.

``time.sleep`` is patched globally but only *InSARHub's* calls are recorded and
skipped; anything else in the process (TestClient, anyio) still really sleeps.
That keeps the recorder honest when a GUI route runs search() on a worker
thread.
"""
from __future__ import annotations

import inspect
import json
import sys
import time
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

# The real Parowan, UT stack the bug was reported on (S1 path 20, frame 118).
PAROWAN_AOI = ("POLYGON((-112.98 37.82, -112.80 37.82, -112.80 38.00, "
               "-112.98 38.00, -112.98 37.82))")
PAROWAN_START = "2020-01-01"
PAROWAN_END = "2020-02-15"
PAROWAN_PATH = 20
PAROWAN_REFERENCE = "S1B_IW_SLC__1SDV_20200103T012546_20200103T012613_019646_02520B_305A"

#: The backoff schedule search() has always used: 2**attempt for attempts 1..9.
FULL_BACKOFF = [2 ** n for n in range(1, 10)]
MAX_ATTEMPTS = 10


def fake_product(name: str = PAROWAN_REFERENCE, path: int = PAROWAN_PATH,
                 frame: int = 118, **props) -> SimpleNamespace:
    """The minimum of an ASFProduct that search()'s grouping reads.

    ``sceneName`` / ``processingLevel`` are what ``_search_by_name`` dedupes and
    filters on; ``pathNumber`` / ``frameNumber`` what the base ``_get_group_key``
    reads. Extra ``props`` (e.g. ``burst={"fullBurstID": ...}`` for S1_Burst's
    grouping) are merged in.
    """
    return SimpleNamespace(properties={"sceneName": name, "pathNumber": path,
                                       "frameNumber": frame,
                                       "processingLevel": "SLC", **props})


# ── HTTP failures, built the way asf_search raises them ──────────────────────

CMR_URL = "https://cmr.earthdata.nasa.gov/search/granules.umm_json"


def cmr_response(status: int, body: str):
    """A real ``requests.Response`` from CMR with ``status`` and ``body``."""
    from requests.models import Response
    r = Response()
    r.status_code = status
    r._content = body.encode()
    r.url = CMR_URL
    r.encoding = "utf-8"
    return r


def get_page_error(status: int, body: str | None = None) -> BaseException:
    """What asf_search 13.0.0 ``get_page()`` raises for an HTTP ``status``.

    With a JSON body (the default, ``{"errors": [...]}``) that is
    ``ASFSearch4xxError``/``ASFSearch5xxError("HTTP <status>: [...]")`` raised
    ``from`` the ``HTTPError``. With a non-JSON body (an HTML error page from a
    load balancer or WAF) ``response.json()`` fails first, so it is
    ``requests.exceptions.JSONDecodeError`` whose ``__context__`` chain leads to
    the ``HTTPError`` carrying the response. With a JSON body that has no
    ``errors`` key (a gateway's ``{"message": "Service Unavailable"}``) the
    ``['errors']`` lookup fails first, so it is ``KeyError('errors')`` with the
    ``HTTPError`` on ``__context__`` -- not an ASFSearchError at all.
    """
    import requests
    from asf_search.exceptions import ASFSearch4xxError, ASFSearch5xxError
    if body is None:
        body = json.dumps({"errors": [f"status {status}"]})
    response = cmr_response(status, body)
    try:
        response.raise_for_status()
    except requests.exceptions.HTTPError as exc:
        try:
            msg = f"HTTP {response.status_code}: {response.json()['errors']}"
            if 400 <= status <= 499:
                raise ASFSearch4xxError(msg) from exc
            raise ASFSearch5xxError(msg) from exc
        except Exception as err:      # noqa: BLE001 -- returning what was raised
            return err
    raise AssertionError(f"raise_for_status() did not raise for HTTP {status}")


def http_error(status: int, body: str = "") -> BaseException:
    """The ``requests.HTTPError`` that ``raise_for_status()`` raises for ``status``."""
    import requests
    try:
        cmr_response(status, body).raise_for_status()
    except requests.exceptions.HTTPError as exc:
        return exc
    raise AssertionError(f"raise_for_status() did not raise for HTTP {status}")


def chained_4xx_error(status: int, message: str = "Request rejected") -> BaseException:
    """``ASFSearch4xxError(message)`` raised ``from`` a real ``HTTPError(status)``.

    The message deliberately carries no ``HTTP <status>:`` prefix, so the status
    can only be found by walking the exception chain to the response.
    """
    from asf_search.exceptions import ASFSearch4xxError
    cause = http_error(status)
    try:
        raise ASFSearch4xxError(message) from cause
    except ASFSearch4xxError as err:
        return err


def truncated_json_error() -> BaseException:
    """``JSONDecodeError`` from a 200 whose JSON body was cut off in transit."""
    try:
        cmr_response(200, '{"items": [').json()
    except Exception as err:          # noqa: BLE001 -- returning what was raised
        return err
    raise AssertionError("truncated JSON decoded")


@dataclass
class SearchRecorder:
    calls: list[dict] = field(default_factory=list)
    sleeps: list[float] = field(default_factory=list)
    granule_calls: list[tuple] = field(default_factory=list)


def install_fake_asf(monkeypatch, outcomes: list[Any] | None = None,
                     granule_results: list[Any] | None = None) -> SearchRecorder:
    """Replace asf.search, asf.granule_search and InSARHub's time.sleep; return the recorder.

    ``outcomes`` scripts successive asf.search calls: an exception instance is
    raised, anything else is returned. Once it runs out (or if it is None) each
    call returns ``[]``, which search() reports as "does not return any result".

    ``granule_results`` is what every asf.granule_search call returns (a fresh
    list each time); None means ``[]``.
    """
    import asf_search
    from insarhub.downloader import asf_base

    real_sig = inspect.signature(asf_search.search)
    script = list(outcomes or [])
    rec = SearchRecorder()

    def fake_search(*args, **kwargs):
        # Record first: a call the real signature rejects still WAS a call, and
        # "asf.search was never reached" must not pass just because it raised.
        rec.calls.append(kwargs)
        real_sig.bind(*args, **kwargs)   # unknown keyword -> TypeError, like the real call
        if script:
            outcome = script.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        return []

    def fake_granule_search(*args, **kwargs):
        rec.granule_calls.append((args, kwargs))
        return list(granule_results or [])

    real_sleep = time.sleep

    def recording_sleep(seconds):
        caller = sys._getframe(1).f_globals.get("__name__", "")
        if caller.startswith("insarhub"):
            rec.sleeps.append(seconds)
            return
        real_sleep(seconds)

    monkeypatch.setattr(asf_base.asf, "search", fake_search)
    monkeypatch.setattr(asf_base.asf, "granule_search", fake_granule_search)
    monkeypatch.setattr(time, "sleep", recording_sleep)
    return rec
