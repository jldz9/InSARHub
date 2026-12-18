"""dis_scan() crashed before searching: "Invalid override parameters ... 'bbox'".

Fixed in:   unreleased
Symptom:    Every call to insarhub.utils.batch.dis_scan() without precomputed
            `results` died at once with
                ValueError: Invalid override parameters: S1_SLC_Config.__init__()
                            got an unexpected keyword argument 'bbox'
            so the quick-look displacement scan never reached the ASF search.
Root cause: dis_scan() still called Downloader.create(downloader, bbox=bbox, ...).
            Commit e17f27c removed the bbox field from the downloader configs in
            favour of intersectsWith (which accepts a WKT string or a
            [W, S, E, N] list and is normalised to WKT by the downloader), but
            dis_scan() was not updated. Registry.create() turns the unknown
            override into that ValueError.
            The fix converts bbox to WKT with _to_wkt() (as the CLI's --AOI
            does), which brought two more inputs into play: _to_wkt() rejects a
            [W, S, E, N] of numpy scalars (np.float32 / np.int64, what a bbox
            from numpy or geopandas usually is) with "All elements in BBox list
            must be int or float.", and a bbox given as a WKT string must be
            passed through, not iterated as a sequence of numbers. dis_scan now
            casts numeric bboxes to float and passes strings through.

The test lets the real Downloader.create() run -- that is where the bug lived --
and stops at search(), so there is no network.
"""
from __future__ import annotations

import numpy as np
import pytest

BUG = {
    "id": "dis-scan-bbox-override",
    "fixed_in": "unreleased",
    "area": "utils/batch",
}

PAROWAN_BBOX = [-112.98, 37.82, -112.80, 38.00]      # W, S, E, N
PAROWAN_WKT = ("POLYGON ((-112.98 37.82, -112.8 37.82, -112.8 38, -112.98 38, "
               "-112.98 37.82))")
INT_BBOX = [-113, 37, -112, 38]

# (bbox as passed to dis_scan, the bounds the AOI must have)
BBOX_FORMS = [
    pytest.param(PAROWAN_BBOX, PAROWAN_BBOX, id="list-of-float"),
    pytest.param(PAROWAN_WKT, PAROWAN_BBOX, id="wkt-string"),
    pytest.param([np.float32(v) for v in PAROWAN_BBOX], PAROWAN_BBOX, id="np.float32"),
    pytest.param(np.array(PAROWAN_BBOX, dtype=np.float64), PAROWAN_BBOX, id="np.float64-array"),
    pytest.param([np.int64(v) for v in INT_BBOX], INT_BBOX, id="np.int64"),
]


class _ReachedSearch(Exception):
    def __init__(self, downloader):
        super().__init__("search() reached")
        self.downloader = downloader


@pytest.mark.parametrize("bbox,bounds", BBOX_FORMS)
def test_dis_scan_builds_its_downloader_with_intersects_with(bbox, bounds, monkeypatch, tmp_path):
    """dis_scan's bbox -- a list of floats, a WKT string, or numpy scalars --
    reaches the downloader as a valid WKT intersectsWith with the right bounds,
    and the downloader is built without error. If this fails, dis_scan() is
    again passing an override the downloader configs do not have, or chokes on
    a WKT or numpy bbox, and dies before it searches anything."""
    from shapely import wkt

    from insarhub.utils import batch

    created: list[dict] = []
    real_create = batch.Downloader.create

    def spy_create(name, config=None, **overrides):
        created.append(dict(overrides))
        return real_create(name, config, **overrides)

    def stop_at_search(self):
        raise _ReachedSearch(self)

    monkeypatch.setattr(batch.Downloader, "create", spy_create)
    monkeypatch.setattr(batch.Downloader._registry["S1_SLC"], "search", stop_at_search)

    try:
        batch.dis_scan(bbox=bbox, start="2020-01-01", end="2020-02-15",
                       flightDirection="ASCENDING", downloader="S1_SLC",
                       output_dir=tmp_path)
    except _ReachedSearch as reached:
        dl = reached.downloader
    except (ValueError, TypeError) as exc:
        pytest.fail(f"dis_scan() could not build its downloader: {type(exc).__name__}: {exc}")
    else:
        pytest.fail("dis_scan() returned without ever calling search()")

    assert created and "bbox" not in created[0], (
        f"dis_scan() still passes bbox= to Downloader.create: {created[0]}")
    assert not hasattr(dl.config, "bbox")

    assert isinstance(dl.config.intersectsWith, str), repr(dl.config.intersectsWith)
    aoi = wkt.loads(dl.config.intersectsWith)
    assert aoi.is_valid and aoi.geom_type == "Polygon", dl.config.intersectsWith
    assert list(aoi.bounds) == pytest.approx(bounds, abs=1e-5), (
        f"the AOI did not reach intersectsWith: {dl.config.intersectsWith!r}")
    assert (dl.config.start, dl.config.end, dl.config.flightDirection) == (
        "2020-01-01", "2020-02-15", "ASCENDING")
