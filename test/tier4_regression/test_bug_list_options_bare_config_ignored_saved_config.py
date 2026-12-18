"""`--list-options --config` (bare) showed defaults although a saved config existed.

Fixed in:   unreleased
Symptom:    `insarhub downloader -N S1_SLC -w DIR --list-options --config` printed
                [INFO] No saved config found. Showing defaults.
            and listed the dataclass defaults for a workdir whose
            insarhub_config.json the search path of the very same command
            (`insarhub downloader -w DIR --config`) loaded fine. --config's help
            says "omit the value to use <workdir>/insarhub_config.json", so the
            listing contradicted both the help and the search it was meant to
            preview.
Root cause: cmd_downloader resolved --config twice. The search path looked for
            insarhub_config.json (then legacy downloader_config.json) in the
            workdir and then in p*_f* subfolders; the --list-options branch had
            its own copy that only looked for the legacy downloader_config.json.
            Both now call cli.main._resolve_saved_dl_config().

Pinned as a strict xfail in tier2_basic/test_cli_contract.py until the fix
landed; moved here as a regression once it did.
"""
from __future__ import annotations

import json
from dataclasses import asdict

import pytest

BUG = {
    "id": "list-options-bare-config-ignored-saved-config",
    "fixed_in": "unreleased",
    "area": "cli/downloader",
}

SAVED_PATH = 20      # a relativeOrbit value no default config has


def _saved_s1_slc_config(workdir):
    """S1_SLC defaults with relativeOrbit=20, as the downloader saves them."""
    from insarhub.core.registry import Downloader
    cfg = asdict(Downloader._registry["S1_SLC"].default_config(workdir=workdir))
    cfg.pop("workdir")
    cfg["relativeOrbit"] = SAVED_PATH
    return cfg


def _rel_orbit_value(out: str) -> str | None:
    line = [l for l in out.splitlines() if l.strip().startswith("--relativeOrbit ")]
    return line[0].split()[-1] if line else None


@pytest.mark.parametrize("where", ["workdir", "p20_f118"])
def test_bare_config_lists_the_saved_insarhub_config(where, cli, tmp_path):
    """Bare --config finds insarhub_config.json in the workdir, or in its first
    p*_f* stack folder (where `insarhub downloader --download` saves it), shows
    its values, and says which file they came from. If this fails, the listing
    again shows defaults the search would not use."""
    from insarhub.utils.config_io import write_insarhub_config

    folder = tmp_path if where == "workdir" else tmp_path / where
    folder.mkdir(exist_ok=True)
    write_insarhub_config(folder, {"downloader": {"type": "S1_SLC",
                                                  "config": _saved_s1_slc_config(folder)}})

    code, out, err = cli("downloader", "-N", "S1_SLC", "-w", str(tmp_path),
                         "--list-options", "--config")

    assert code == 0, err
    assert "No saved config found" not in out, out
    assert f"[INFO] Showing saved config from {folder / 'insarhub_config.json'}" in out, out
    assert _rel_orbit_value(out) == str(SAVED_PATH), out


def test_bare_config_still_lists_a_legacy_downloader_config(cli, tmp_path):
    """A workdir from before insarhub_config.json (only downloader_config.json)
    keeps listing its saved values. (Passes before the fix too; it guards the
    fix against trading the legacy format for the new one instead of reading
    both.)"""
    (tmp_path / "downloader_config.json").write_text(
        json.dumps(_saved_s1_slc_config(tmp_path)))

    code, out, err = cli("downloader", "-N", "S1_SLC", "-w", str(tmp_path),
                         "--list-options", "--config")

    assert code == 0, err
    assert "No saved config found" not in out, out
    assert _rel_orbit_value(out) == str(SAVED_PATH), out
