"""`processor --list-options --config` showed different values than `submit --config` loaded.

Fixed in:   unreleased
Symptom:    In a workdir whose own insarhub_config.json held processor settings
            (looks 10x2) while a stack folder held a legacy
            processor_config.json (looks 20x4, phase_filter_parameter 0.9),
                insarhub processor -N Hyp3_S1 -w <wd> --list-options --config
            listed 20x4 / 0.9 -- the stack folder's legacy values -- while
            ``submit --config`` in the same workdir submitted with 10x2. The
            same happened with the sectioned config in the first stack folder
            and a legacy file in a later one. The preview a user checks before
            spending HyP3 credits showed settings that would not be used.
Root cause: cmd_processor's --list-options branch resolved --config with its
            own copy of the lookup, which only knew the legacy
            processor_config.json (workdir, then the first p*_f* folder that
            had one). Submit read the sectioned insarhub_config.json first.
            Both now call ``_resolve_saved_proc_config``, and the listing also
            drops the runtime-only keys submit drops (_SAVED_CFG_SKIP).
"""
from __future__ import annotations

from _saved_config import listed_value, processor_section, snapshot, write_json

BUG = {
    "id": "processor-list-options-disagreed-with-submit",
    "fixed_in": "unreleased",
    "area": "cli/processor",
}


def _list_options(cli, wd):
    code, out, err = cli("processor", "-N", "Hyp3_S1", "-w", str(wd), "--list-options", "--config")
    assert code == 0, err
    return out, err


def test_workdir_config_wins_over_a_stack_folders_legacy_file(cli, tmp_path):
    wd = tmp_path / "wdC1"
    write_json(wd / "insarhub_config.json", processor_section(looks="10x2"))
    write_json(wd / "p100_f466" / "processor_config.json",
               {"looks": "20x4", "phase_filter_parameter": 0.9})
    before = snapshot(tmp_path)

    out, _ = _list_options(cli, wd)

    # What submit --config uses: the workdir's own sectioned config.
    assert listed_value(out, "looks") == "10x2", out
    assert listed_value(out, "phase_filter_parameter") != "0.9", out
    assert f"[INFO] Showing saved config from {wd / 'insarhub_config.json'}" in out, out
    assert snapshot(tmp_path) == before


def test_first_stack_folders_sectioned_config_wins_over_a_later_legacy_file(cli, tmp_path):
    wd = tmp_path / "wdC2"
    write_json(wd / "p100_f466" / "insarhub_config.json", processor_section(looks="10x2"))
    write_json(wd / "p20_f120" / "processor_config.json",
               {"looks": "20x4", "phase_filter_parameter": 0.9})
    before = snapshot(tmp_path)

    out, err = _list_options(cli, wd)

    assert listed_value(out, "looks") == "10x2", out
    assert listed_value(out, "phase_filter_parameter") != "0.9", out
    assert (f"[INFO] Showing saved config from "
            f"{wd / 'p100_f466' / 'insarhub_config.json'}") in out, out
    assert "[WARNING]" in err and "Not used: p20_f120" in err, err
    assert snapshot(tmp_path) == before
