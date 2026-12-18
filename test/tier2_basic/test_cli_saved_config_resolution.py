"""Tier 2 -- how ``--config`` finds a role's saved config, for both roles.

``cli.main._resolve_saved_role_config`` (wrapped by ``_resolve_saved_dl_config``
and ``_resolve_saved_proc_config``) serves ``insarhub downloader --config``,
``insarhub processor ... submit --config`` (HyP3 and local) and both
``--list-options --config``. The contract pinned here:

* bare ``--config``: the workdir's own config first, then the first ``p*_f*``
  stack folder (string order) whose insarhub_config.json has a section for the
  role, then the first whose legacy flat file has one;
* a stack folder without that role's section does not count;
* when more than one stack folder counts, the first is still used, but stderr
  carries a ``[WARNING]`` naming the folder used, the ones passed over, and how
  to pick one (``-w <stack folder>`` / ``--config <path>``);
* the path returned (and printed as "Loaded/Showing saved config from ...") is
  the file the values were actually read from;
* ``--list-options --config`` shows exactly what submit would use;
* resolving never creates or rewrites a file.

The section-less stack folder and the --list-options disagreement were real
bugs; their exact inputs are pinned in tier4_regression/
(test_bug_saved_config_read_sectionless_stack_folder.py and
test_bug_processor_list_options_disagreed_with_submit.py).
"""
from __future__ import annotations

import pytest

from _saved_config import (STOPPED, downloader_section, listed_value, processor_section,
                           snapshot, stop_at_construction, write_json)
from insarhub.cli import main as cli_main
from insarhub.utils.local_processor_reload import _SAVED_CFG_SKIP


@pytest.fixture
def wd(tmp_path):
    d = tmp_path / "wd"
    d.mkdir()
    return d


@pytest.fixture
def unchanged(tmp_path):
    """Call ``unchanged()`` once the test's tree is set up; at teardown no file
    under tmp_path may have been created or removed since."""
    state: dict = {}

    def freeze():
        state["before"] = snapshot(tmp_path)

    yield freeze
    assert "before" in state, "test never called unchanged() after its setup"
    after = snapshot(tmp_path)
    assert after == state["before"], sorted(after ^ state["before"])


def _two_processor_stacks(wd):
    write_json(wd / "p100_f466" / "insarhub_config.json", processor_section(looks="10x2"))
    write_json(wd / "p20_f120" / "insarhub_config.json", processor_section(looks="20x4"))


# ── Several stack folders: first one, with a warning ─────────────────────────

def test_processor_multi_stack_uses_the_first_and_warns(wd, unchanged, capsys):
    """Two stack folders with processor settings: p100_f466 (first in string
    order) is used, and stderr says so, names p20_f120 as not used, and how to
    choose. If this fails, either scripts relying on the order break, or a
    user silently submits with another stack's settings."""
    _two_processor_stacks(wd)
    unchanged()
    values, path = cli_main._resolve_saved_proc_config("__default__", wd)
    err = capsys.readouterr().err
    assert values == {"looks": "10x2"}
    assert path == wd / "p100_f466" / "insarhub_config.json"
    for part in ("[WARNING]", "No saved processor config", "Using p100_f466",
                 "Not used: p20_f120", "-w <stack folder>", "--config <path>"):
        assert part in err, (part, err)


@pytest.mark.parametrize("processor", ["Hyp3_S1", "ISCE2_S1"])
def test_processor_submit_reports_the_stack_file_it_loaded(processor, wd, unchanged, cli, monkeypatch):
    """``processor -N <P> -w wd submit --config`` names the stack folder's file
    it really loaded, for the cloud and a local processor alike. If this
    fails, the "Loaded saved config from" line names <wd>/insarhub_config.json
    -- a file that does not exist."""
    _two_processor_stacks(wd)
    unchanged()
    stop_at_construction(monkeypatch)
    code, out, err = cli("processor", "-N", processor, "-w", str(wd), "submit",
                         "--config", "--pairs", "A,B")
    assert code == STOPPED, (code, out, err)
    assert f"Loaded saved config from {wd / 'p100_f466' / 'insarhub_config.json'}" in out, out
    assert "Not used: p20_f120" in err, err


# ── The file actually read is the one reported ───────────────────────────────

def test_flat_processor_config_is_reported_as_its_own_file(wd, unchanged):
    """If this fails, values from a legacy processor_config.json are reported
    as coming from an insarhub_config.json that is not there."""
    write_json(wd / "processor_config.json", {"looks": "20x4"})
    unchanged()
    assert cli_main._resolve_saved_proc_config("__default__", wd) == (
        {"looks": "20x4"}, wd / "processor_config.json")


def test_config_path_reports_the_sectioned_file_next_to_it(wd, unchanged):
    """``--config wd/other.json`` takes the role section of the
    insarhub_config.json next to it, and reports that file. If this fails, the
    message names other.json although its contents were never used."""
    write_json(wd / "insarhub_config.json", processor_section(looks="10x2"))
    unchanged()
    values, path = cli_main._resolve_saved_proc_config(str(wd / "other.json"), wd)
    assert values == {"looks": "10x2"}
    assert path == wd / "insarhub_config.json"


@pytest.mark.parametrize("filename, content", [
    ("downloader_config.json", {"relativeOrbit": 20, "frame": 120}),
    ("insarhub_workflow.json", downloader_section(relativeOrbit=20, frame=120)),
], ids=["legacy-downloader_config", "legacy-insarhub_workflow"])
def test_legacy_downloader_file_is_reported_as_its_own_file(filename, content, wd, unchanged, cli):
    """A workdir with only a legacy file: the resolver and ``--list-options
    --config`` both name that file. If this fails, the listing points users at
    an insarhub_config.json they cannot find."""
    write_json(wd / filename, content)
    unchanged()
    values, path = cli_main._resolve_saved_dl_config("__default__", wd)
    assert values == {"relativeOrbit": 20, "frame": 120}
    assert path == wd / filename

    code, out, err = cli("downloader", "-N", "S1_SLC", "-w", str(wd), "--list-options", "--config")
    assert code == 0, err
    assert f"[INFO] Showing saved config from {wd / filename}" in out, out
    assert listed_value(out, "relativeOrbit") == "20", out


# ── When other stack folders do not count, no warning ────────────────────────

@pytest.mark.parametrize("role", ["processor", "downloader"])
def test_no_warning_when_the_other_stack_folders_lack_the_role(role, wd, unchanged, capsys):
    """p100_f466 has the role's config; p20_f120 has only the OTHER role's,
    and p30_f1 only a bare marker. Neither could have been picked, so there is
    nothing ambiguous to warn about. If this fails, every multi-role workdir
    prints a warning about folders --config would never read."""
    mine, other = ((processor_section(looks="10x2"), downloader_section(relativeOrbit=20, frame=120))
                   if role == "processor" else
                   (downloader_section(relativeOrbit=100, frame=466), processor_section(looks="20x4")))
    write_json(wd / "p100_f466" / "insarhub_config.json", mine)
    write_json(wd / "p20_f120" / "insarhub_config.json", other)
    write_json(wd / "p30_f1" / "insarhub_config.json", {role: {"type": "S1_SLC" if role == "downloader" else "Hyp3_S1"}})
    unchanged()

    resolve = cli_main._resolve_saved_proc_config if role == "processor" else cli_main._resolve_saved_dl_config
    values, path = resolve("__default__", wd)
    assert path == wd / "p100_f466" / "insarhub_config.json"
    assert values
    assert "[WARNING]" not in capsys.readouterr().err


def test_legacy_only_stacks_keep_their_order_and_warn(wd, unchanged, capsys):
    """Pass 2 (stack folders holding only a legacy downloader_config.json)
    still picks p100_f466 first, and now warns about p20_f120. If this fails,
    the fallback order that existing scripts rely on changed."""
    write_json(wd / "p100_f466" / "downloader_config.json", {"relativeOrbit": 100, "frame": 466})
    write_json(wd / "p20_f120" / "downloader_config.json", {"relativeOrbit": 20, "frame": 120})
    unchanged()
    values, path = cli_main._resolve_saved_dl_config("__default__", wd)
    err = capsys.readouterr().err
    assert (values, path) == ({"relativeOrbit": 100, "frame": 466},
                              wd / "p100_f466" / "downloader_config.json")
    assert "[WARNING]" in err and "Using p100_f466" in err and "Not used: p20_f120" in err, err


# ── Processor --list-options --config shows what submit would use ────────────

def test_processor_list_options_values_equal_the_resolved_values(wd, unchanged, cli):
    """Every saved field the listing shows has the value the resolver returns,
    except the runtime-only keys submit drops (_SAVED_CFG_SKIP), which show
    their defaults. If this fails, --list-options previews values submit
    would not use."""
    saved = {"looks": "10x2", "phase_filter_parameter": 0.9, "include_dem": False,
             "dry_run": True, "project_name": "from-an-old-run"}
    write_json(wd / "insarhub_config.json", processor_section(**saved))
    unchanged()
    values, _ = cli_main._resolve_saved_proc_config("__default__", wd)
    assert values == saved, "sanity: the resolver returns the section as saved"

    code, out, err = cli("processor", "-N", "Hyp3_S1", "-w", str(wd), "--list-options", "--config")
    assert code == 0, err
    checked = 0
    for key, value in values.items():
        if key in _SAVED_CFG_SKIP:
            continue
        assert listed_value(out, key) == str(value), (key, out)
        checked += 1
    assert checked == 3


def test_processor_list_options_drops_runtime_only_keys(wd, unchanged, cli):
    """A saved ``dry_run: true`` is a leftover of one run, and submit ignores
    it; the listing shows the default. If this fails, the listing suggests
    every submit from this folder would be a dry run."""
    write_json(wd / "insarhub_config.json", processor_section(looks="10x2", dry_run=True))
    unchanged()
    code, out, err = cli("processor", "-N", "Hyp3_S1", "-w", str(wd), "--list-options", "--config")
    assert code == 0, err
    assert listed_value(out, "looks") == "10x2", out
    assert listed_value(out, "dry_run") == "False", out


def test_processor_list_options_on_an_empty_workdir_shows_defaults(wd, unchanged, cli):
    """If this fails, listing an empty workdir errors (like a submit would) or
    creates a config file in a folder the user only inspected."""
    unchanged()
    code, out, err = cli("processor", "-N", "Hyp3_S1", "-w", str(wd), "--list-options", "--config")
    assert code == 0, err
    assert "[INFO] No saved config found. Showing defaults." in out, out


# ── Nothing saved: role-specific error ───────────────────────────────────────

@pytest.mark.parametrize("argv, role", [
    (["downloader", "-N", "S1_SLC"], "downloader"),
    (["processor", "-N", "Hyp3_S1", "submit"], "processor"),
    (["processor", "-N", "ISCE2_S1", "submit"], "processor"),
], ids=["downloader", "Hyp3_S1-submit", "ISCE2_S1-submit"])
def test_bare_config_with_nothing_saved_fails_with_a_role_specific_message(argv, role, wd, unchanged,
                                                                           cli, monkeypatch):
    """Exit 1, and the message names the role and where it looked. If this
    fails, the user is told no insarhub_config.json exists in a workdir that
    has one (without this role's section), or the command runs unconfigured."""
    unchanged()
    stop_at_construction(monkeypatch)
    if argv[0] == "processor":
        argv = [*argv[:3], "-w", str(wd), argv[3], "--config", "--pairs", "A,B"]
    else:
        argv = [*argv, "-w", str(wd), "--config"]
    code, out, err = cli(*argv)
    assert code == 1, (code, out, err)
    assert (f"--config specified but no saved {role} config found in {wd} "
            f"or its p*_f* stack folders") in err, err
