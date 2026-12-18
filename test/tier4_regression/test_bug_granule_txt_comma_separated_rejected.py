"""Uploading a comma-separated .txt of granule names in the GUI failed with HTTP 422.

Fixed in:   unreleased
Symptom:    A names.txt holding ``<A>,<B>`` -- the form the GUI's own paste box
            accepts, and the form the old in-browser parser accepted -- came
            back from ``POST /api/parse-granule-file`` as
            ``422 No valid scene names found``, so the granule search could not
            be started from that file.
Root cause: parse_scene_names_from_file() split plain text with ``str.split()``
            (whitespace only), so ``A,B`` stayed one token, failed
            ``_SCENE_NAME_RE`` and was dropped; with nothing left it raised
            ValueError, which the route turns into a 422. The fix applies one
            token rule (split on ``[\\s,]+``) to text, CSV cells and XLSX cells.
"""
from __future__ import annotations

BUG = {
    "id": "granule-txt-comma-separated-rejected",
    "fixed_in": "unreleased",
    "area": "utils/granule-parsing gui/search",
}

A = "S1A_IW_SLC__1SDV_20230101T010101_20230101T010128_046583_059529_ABCD"
B = "S1B_IW_SLC__1SDV_20210202T020202_20210202T020229_025432_030789_EF01"
FAILING_INPUT = f"{A},{B}\n"


def test_comma_separated_txt_parses_to_both_names(tmp_path):
    from insarhub.utils.tool import parse_scene_names_from_file

    path = tmp_path / "names.txt"
    path.write_text(FAILING_INPUT)
    assert parse_scene_names_from_file(str(path)) == [A, B]


def test_gui_upload_of_the_comma_separated_txt_returns_both_names(api_client):
    response = api_client.post(
        "/api/parse-granule-file",
        files={"file": ("names.txt", FAILING_INPUT.encode(), "text/plain")},
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"names": [A, B], "count": 2}
