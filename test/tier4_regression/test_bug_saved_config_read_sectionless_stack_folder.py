"""Bare --config died with "Invalid override parameters ... 'processor'" (or 'downloader') in a workdir with mixed stack folders.

Fixed in:   unreleased
Symptom:    In a workdir whose first p*_f* stack folder had been written by
            only one role -- e.g. p100_f466/insarhub_config.json holding a
            processor section and just the ``{"downloader": {"type": "S1_SLC"}}``
            marker -- ``insarhub downloader -w <wd> --config`` failed with
                ValueError: Invalid override parameters: ... unexpected
                keyword argument 'processor'
            even though p20_f120 held a perfectly good downloader config, and
            ``insarhub processor ... submit --config`` failed the same way
            with 'downloader' in the mirror case. With ONLY the section-less
            folder present, the command crashed with the same ValueError
            instead of saying no saved config was found.
Root cause: The bare --config fallback took the first stack folder that HAD an
            insarhub_config.json, and when that file had no section for the
            role it read the whole file as a flat config -- so its top-level
            keys "processor"/"downloader"/"updated_at" became config
            overrides. insarhub_config.json is always role-sectioned, so that
            raw read never yielded usable values. The fix
            (``_resolve_saved_role_config``) only counts a stack folder that
            really holds the role's config and moves on to the next one.

Searches and processor construction are stubbed right after the config is
resolved and applied (test/_saved_config.py), so nothing touches the network
and nothing is written.
"""
from __future__ import annotations

import pytest

from _saved_config import (STOPPED, downloader_section, processor_section, snapshot,
                           stop_at_construction, write_json)

BUG = {
    "id": "saved-config-read-sectionless-stack-folder",
    "fixed_in": "unreleased",
    "area": "cli/config",
}


@pytest.fixture
def wd(tmp_path):
    d = tmp_path / "wd"
    d.mkdir()
    return d


def _processor_only_stack(wd):
    """p100_f466: what a processor run leaves -- a processor section plus the
    downloader *type* marker, but no downloader config."""
    write_json(wd / "p100_f466" / "insarhub_config.json",
               {"processor": {"type": "Hyp3_S1", "config": {"looks": "10x2"}},
                "downloader": {"type": "S1_SLC"}})


def test_downloader_skips_a_stack_folder_without_a_downloader_config(wd, tmp_path, cli, capsys,
                                                                     monkeypatch):
    _processor_only_stack(wd)
    write_json(wd / "p20_f120" / "insarhub_config.json", downloader_section(relativeOrbit=20, frame=120))
    before = snapshot(tmp_path)

    # The user's command first: on the old code this raised the ValueError.
    seen = stop_at_construction(monkeypatch)
    code, out, err = cli("downloader", "-N", "S1_SLC", "-w", str(wd), "--config")
    assert code == STOPPED, (code, out, err)
    assert (seen["downloader_config"].relativeOrbit, seen["downloader_config"].frame) == (20, 120)
    assert f"Loaded saved config from {wd / 'p20_f120' / 'insarhub_config.json'}" in out, out
    assert "[WARNING]" not in err, "p100_f466 could never have been used"

    from insarhub.cli.main import _resolve_saved_dl_config
    values, path = _resolve_saved_dl_config("__default__", wd)
    assert (values, path) == ({"relativeOrbit": 20, "frame": 120},
                              wd / "p20_f120" / "insarhub_config.json")
    assert "processor" not in values
    assert "[WARNING]" not in capsys.readouterr().err
    assert snapshot(tmp_path) == before


def test_downloader_with_only_the_sectionless_folder_says_nothing_was_found(wd, tmp_path, cli):
    _processor_only_stack(wd)
    before = snapshot(tmp_path)

    code, out, err = cli("downloader", "-w", str(wd), "--config")
    assert code == 1, (code, out, err)
    assert (f"--config specified but no saved downloader config found in {wd} "
            f"or its p*_f* stack folders") in err, err

    from insarhub.cli.main import _resolve_saved_dl_config
    assert _resolve_saved_dl_config("__default__", wd) == ({}, wd / "insarhub_config.json")
    assert snapshot(tmp_path) == before


def test_processor_skips_a_stack_folder_without_a_processor_config(wd, tmp_path, cli, monkeypatch):
    write_json(wd / "p100_f466" / "insarhub_config.json",
               downloader_section(relativeOrbit=100, frame=466))
    write_json(wd / "p20_f120" / "insarhub_config.json", processor_section(looks="20x4"))
    before = snapshot(tmp_path)

    seen = stop_at_construction(monkeypatch)
    code, out, err = cli("processor", "-N", "Hyp3_S1", "-w", str(wd), "submit",
                         "--config", "--pairs", "A,B")
    assert code == STOPPED, (code, out, err)
    assert seen["processor_config"].looks == "20x4"
    assert f"Loaded saved config from {wd / 'p20_f120' / 'insarhub_config.json'}" in out, out

    from insarhub.cli.main import _resolve_saved_proc_config
    assert _resolve_saved_proc_config("__default__", wd) == (
        {"looks": "20x4"}, wd / "p20_f120" / "insarhub_config.json")
    assert snapshot(tmp_path) == before
