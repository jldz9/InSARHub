"""Tier 2 -- one token rule for every granule-name source.

``parse_scene_names_from_file`` (CLI ``--granule-file`` and the GUI's
``/api/parse-granule-file`` upload) applies the same rule to a text file, each
CSV cell (after ``csv.reader`` unquotes it) and each XLSX cell, and the GUI
paste box splits on the same ``[\\s,]+``:

1. split on runs of whitespace and commas;
2. strip whitespace, then surrounding ``"``/``'``, then whitespace again;
3. skip a token that is empty or starts with ``#`` (per token, not per line);
4. strip one extension (``Path.stem``);
5. keep it if it matches ``_SCENE_NAME_RE``;
6. deduplicate, first-seen order.

Nothing surviving is a ``ValueError``. The comma-separated .txt that the GUI
rejected with a 422 is pinned in
tier4_regression/test_bug_granule_txt_comma_separated_rejected.py.
"""
from __future__ import annotations

import pytest

from insarhub.utils.tool import parse_scene_names_from_file

A = "S1A_IW_SLC__1SDV_20230101T010101_20230101T010128_046583_059529_ABCD"
B = "S1B_IW_SLC__1SDV_20210202T020202_20210202T020229_025432_030789_EF01"
C = "S1A_IW_SLC__1SDV_20230113T010101_20230113T010128_046758_05AA1A_1234"


def _write(tmp_path, name: str, text: str):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize("name, text, expected", [
    pytest.param("names.csv", f'"{A} {B}"\n"{C}\n{A}"\n', [A, B, C],
                 id="csv-cells-hold-several-names-and-newlines"),
    pytest.param("names.csv", f'name,size\n"{A}.zip",12\n"{B}",13\n', [A, B],
                 id="csv-header-sizes-and-extensions"),
    pytest.param("names.txt", f"#{B}\n{A}.SAFE '{C}.zip'\n", [A, C],
                 id="txt-hash-token-skipped-quotes-and-extensions-stripped"),
    pytest.param("names.txt", f"# {A}\n", [A],
                 id="txt-hash-marks-a-token-not-a-line"),
])
def test_text_and_csv_follow_the_one_token_rule(tmp_path, name, text, expected):
    """Every format splits on whitespace/commas, unquotes, skips ``#`` tokens,
    drops one extension and dedupes in order. If this fails, the same list of
    names parses differently depending on whether the user saved it as .txt or
    .csv, or pasted it -- names silently go missing or a header word sneaks in."""
    assert parse_scene_names_from_file(str(_write(tmp_path, name, text))) == expected


def test_xlsx_cells_follow_the_same_rule(tmp_path):
    """XLSX cells: header words and numbers are dropped, a cell holding
    ``B, C`` yields both names, ``.zip`` is stripped. If this fails, a
    spreadsheet export loses names that the same text in a .csv keeps."""
    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.Workbook()
    ws = wb.active
    for row in (["granule", "note"], [f"{A}.zip", None], [f"{B}, {C}", 5]):
        ws.append(row)
    path = tmp_path / "names.xlsx"
    wb.save(path)
    assert parse_scene_names_from_file(str(path)) == [A, B, C]


def test_text_without_any_granule_name_is_a_value_error(tmp_path):
    """Nothing that looks like a granule is an error, not an empty search. If
    this fails, ``hello, world`` reaches ASF as a (failing or empty) lookup
    instead of telling the user the file has no names."""
    with pytest.raises(ValueError):
        parse_scene_names_from_file(str(_write(tmp_path, "names.txt", "hello, world")))
