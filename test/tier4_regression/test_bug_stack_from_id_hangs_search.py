"""Setting stack_from_id made every ASF search hang ~17 minutes, then crash.

Fixed in:   unreleased
Symptom:    `insarhub downloader --stack_from_id <scene> ...` (or --stack-from-id,
            a saved insarhub_config.json containing "stack_from_id", or a GUI
            API request carrying it in its config overrides) printed
                Search failed: got an unexpected keyword argument 'stack_from_id'
            ten times over ~17 minutes (waits of 2, 4, ... 512 s, with no attempt
            count or wait shown, so it looked hung) and then died with that
            TypeError. Every ASF downloader was affected: S1_SLC, S1_Burst,
            NISAR_GSLC, NISAR_RSLC and NISAR_GUNW.
Root cause: ASF_Base_Config.stack_from_id was declared and offered as a CLI flag
            (auto-generated from the dataclass), but no code ever read it.
            search() forwards asdict(config) minus _NON_SEARCH_FIELDS to
            asf.search(**opts), and asf_search 13's search() has no
            stack_from_id keyword, so the call raised TypeError. The retry loop
            caught every Exception, including that deterministic TypeError, and
            backed off 1022 s before re-raising.

The ways in were the CLI flag, a saved insarhub_config.json and the GUI API's
config overrides. The GUI settings form never rendered the field: it had a
``_ui_fields`` entry, but no ``_ui_groups`` group listed it.

The fix retires the field without breaking old workdirs (it is in
``ASF_Base_Config._retired_fields``): the dataclass field stays so saved configs
still load, it is never sent to asf_search, and the CLI no longer offers the
flag. What search() does with it depends on the path:

* AOI/parameter search: refused at once with a plain-text ValueError that
  points at relativeOrbit + frame / --stacks and granule_names. Ignoring it
  there would run a broader search than the "stack around this scene" the user
  asked for.
* granule-name search: one warning that it is retired and ignored, then the
  exact-name lookup runs. asf.granule_search fetches exactly the scenes named,
  so the field could not have changed the result, and saved configs carrying
  both fields keep working.

Values are the real Parowan, UT report: path 20, Jan-Feb 2020, reference
S1B_IW_SLC__1SDV_20200103T012546_20200103T012613_019646_02520B_305A.
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict

import pytest

from _asf_fakes import (PAROWAN_AOI, PAROWAN_END, PAROWAN_PATH, PAROWAN_REFERENCE,
                        PAROWAN_START, fake_product, install_fake_asf)

BUG = {
    "id": "stack-from-id-hangs-search",
    "fixed_in": "unreleased",
    "area": "downloader/search",
}

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _asf_downloaders():
    import insarhub.downloader  # noqa: F401  (registers the downloaders)
    from insarhub.core.registry import Downloader
    from insarhub.downloader.asf_base import ASF_Base_Downloader
    return sorted(n for n, c in Downloader._registry.items()
                  if issubclass(c, ASF_Base_Downloader))


ASF_DOWNLOADERS = _asf_downloaders()


def _create(name, tmp_path, **extra):
    from insarhub.core.registry import Downloader
    return Downloader.create(name, intersectsWith=PAROWAN_AOI, start=PAROWAN_START,
                             end=PAROWAN_END, relativeOrbit=PAROWAN_PATH,
                             stack_from_id=PAROWAN_REFERENCE, workdir=tmp_path, **extra)


def _assert_refusal_message(msg: str):
    """The refusal must name the field, say it is unsupported, and say what to use."""
    msg = _ANSI.sub("", msg)
    assert "stack_from_id" in msg, f"message does not name stack_from_id: {msg!r}"
    assert "not supported" in msg.lower(), f"message does not say 'not supported': {msg!r}"
    assert "relativeOrbit" in msg, f"message does not point to relativeOrbit: {msg!r}"
    assert "frame" in msg or "stacks" in msg, (
        f"message points to neither frame nor --stacks: {msg!r}")
    assert "granule_names" in msg, f"message does not point to granule_names: {msg!r}"


# ── Downloader ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", ASF_DOWNLOADERS)
def test_downloader_with_stack_from_id_can_still_be_created(name, tmp_path):
    """The field is retired but kept, so constructing a downloader with it set
    -- which is what reloading any old insarhub_config.json does -- must not
    raise. (Passes before the fix too; it guards the fix against simply deleting
    the dataclass field, which would break every saved workdir that has it.)"""
    dl = _create(name, tmp_path)
    assert dl.config.stack_from_id == PAROWAN_REFERENCE


@pytest.mark.parametrize("name", ASF_DOWNLOADERS)
def test_search_with_stack_from_id_fails_fast_without_querying_asf(name, tmp_path, monkeypatch):
    """search() refuses stack_from_id before any asf.search call and without a
    single backoff sleep. If this fails, the field is again forwarded to
    asf_search (TypeError) and/or retried -- the original ~17-minute hang."""
    rec = install_fake_asf(monkeypatch)
    dl = _create(name, tmp_path)

    with pytest.raises(Exception) as raised:
        dl.search()

    assert rec.calls == [], (
        f"asf.search was called {len(rec.calls)} time(s); stack_from_id must be "
        f"refused before any query (first call kwargs: {rec.calls[:1]})")
    assert rec.sleeps == [], f"search() backed off {rec.sleeps} s before failing"
    assert raised.type is ValueError, f"expected ValueError, got {raised.type.__name__}: {raised.value}"


@pytest.mark.parametrize("name", ASF_DOWNLOADERS)
def test_stack_from_id_refusal_names_the_alternatives(name, tmp_path, monkeypatch):
    """The error tells the user what to do instead, in plain text that leads
    with the field. If this fails, a user with an old config gets an error that
    does not say which field is wrong or what replaces it, or (ANSI codes) one
    the GUI job message shows with literal escape junk."""
    install_fake_asf(monkeypatch)
    dl = _create(name, tmp_path)

    with pytest.raises(ValueError) as raised:
        dl.search()

    msg = str(raised.value)
    assert "\x1b" not in msg, f"refusal carries ANSI codes: {msg!r}"
    assert msg.startswith("stack_from_id is not supported (retired config field)."), msg
    _assert_refusal_message(msg)


def _granule_product(name, example):
    """A granule_search hit for ``example`` that ``name``'s grouping accepts."""
    if name == "S1_Burst":
        # S1_Burst groups by fullBurstID; give it one so it does not fall back
        # to the granule name. Burst 020_041033_IW1 of the Parowan reference.
        return fake_product(example, burst={"fullBurstID": "020_041033_IW1"})
    return fake_product(example)


@pytest.mark.parametrize("name", ASF_DOWNLOADERS)
def test_stack_from_id_is_warned_and_ignored_with_granule_names(name, tmp_path, monkeypatch,
                                                                 capsys):
    """granule_names takes its own path (asf.granule_search, an exact lookup of
    the named scenes; no config filter applies). With stack_from_id ALSO set --
    an old saved config carrying both -- search() warns ONCE that the field is
    retired and ignored, makes exactly one granule_search call with the
    extension-stripped names, never calls asf.search or sleeps, and returns the
    scenes. If this fails, either such a config is refused (a granule search
    that used to work now breaks for a field that cannot affect it), the field
    leaks into a query, or the user is not told it was ignored."""
    from insarhub.core.registry import Downloader

    example = Downloader._registry[name].granule_example or PAROWAN_REFERENCE
    product = _granule_product(name, example)
    rec = install_fake_asf(monkeypatch, granule_results=[product])
    dl = _create(name, tmp_path, granule_names=f"{example}.zip")
    assert dl.config.granule_names, "sanity: granule_names did not reach the config"
    capsys.readouterr()

    results = dl.search()

    out = _ANSI.sub("", capsys.readouterr().out)
    warned = [l for l in out.splitlines()
              if "stack_from_id" in l and "retired" in l and "ignored" in l]
    assert len(warned) == 1, f"expected one retired-and-ignored warning, got:\n{out}"
    assert sum("stack_from_id" in l for l in out.splitlines()) == 1, out
    assert rec.granule_calls == [(([example],), {})], rec.granule_calls
    assert rec.calls == [], f"asf.search was called {len(rec.calls)} time(s)"
    assert rec.sleeps == [], f"search() backed off {rec.sleeps} s"
    assert [p for group in results.values() for p in group] == [product]


@pytest.mark.parametrize("name", ASF_DOWNLOADERS)
def test_stack_from_id_is_never_a_search_field(name):
    """stack_from_id is excluded from the query by construction, not by luck.
    If this fails, a later edit to search()'s refusal could let the value slip
    through to asf.search again."""
    from insarhub.core.registry import Downloader
    assert "stack_from_id" in Downloader._registry[name]._NON_SEARCH_FIELDS


# ── Saved insarhub_config.json ───────────────────────────────────────────────

def _write_old_stack_config(folder, downloader="S1_SLC"):
    """An insarhub_config.json as an earlier version wrote it, stack_from_id set."""
    from insarhub.core.registry import Downloader
    from insarhub.utils.config_io import write_insarhub_config

    cfg_cls = Downloader._registry[downloader].default_config
    cfg = {k: v for k, v in asdict(cfg_cls(workdir=folder)).items() if k != "workdir"}
    cfg.update(intersectsWith=PAROWAN_AOI, start=PAROWAN_START, end=PAROWAN_END,
               relativeOrbit=PAROWAN_PATH, stack_from_id=PAROWAN_REFERENCE)
    folder.mkdir(parents=True, exist_ok=True)
    write_insarhub_config(folder, {"downloader": {"type": downloader, "config": cfg}})
    saved = json.loads((folder / "insarhub_config.json").read_text())
    assert saved["downloader"]["config"]["stack_from_id"] == PAROWAN_REFERENCE
    return saved["downloader"]["config"]


def test_saved_config_with_stack_from_id_reloads(tmp_path):
    """An old workdir's config still turns back into a downloader. (Passes before
    the fix too; it pins that the retirement keeps old workdirs loadable.)"""
    from insarhub.core.registry import Downloader

    saved = _write_old_stack_config(tmp_path / "p20_f118")
    dl = Downloader.create("S1_SLC", workdir=tmp_path / "p20_f118",
                           **{k: v for k, v in saved.items() if k != "name"})
    assert dl.config.stack_from_id == PAROWAN_REFERENCE


def test_cli_search_from_saved_config_with_stack_from_id_fails_fast(cli, tmp_path, monkeypatch):
    """`insarhub downloader -w <stack> --config` on an old workdir exits non-zero
    with the refusal, immediately. If this fails, re-running a search in any
    workdir saved with stack_from_id hangs ~17 minutes again."""
    rec = install_fake_asf(monkeypatch)
    stack = tmp_path / "p20_f118"
    _write_old_stack_config(stack)

    code, out, err = cli("downloader", "-N", "S1_SLC", "-w", str(stack), "--config")

    assert rec.calls == [], f"asf.search was called {len(rec.calls)} time(s)"
    assert rec.sleeps == [], f"search() backed off {rec.sleeps} s"
    assert code != 0, f"expected a non-zero exit\nstdout:\n{out}\nstderr:\n{err}"
    _assert_refusal_message(err)


def test_failed_config_search_leaves_saved_config_byte_identical(cli, tmp_path, monkeypatch):
    """The refusal is the user's cue to edit their config, so the CLI must not
    touch it: after the failed `--config` search, insarhub_config.json is
    byte-for-byte what it was. If this fails, the failed run rewrote the file
    (re-stamped it, stripped or reordered keys, or saved the overrides), so the
    user's saved state changed under a command that did nothing."""
    install_fake_asf(monkeypatch)
    stack = tmp_path / "p20_f118"
    _write_old_stack_config(stack)
    saved = stack / "insarhub_config.json"
    before = saved.read_bytes()

    code, out, err = cli("downloader", "-N", "S1_SLC", "-w", str(stack), "--config")

    assert code != 0, f"sanity: the search was expected to be refused\n{out}\n{err}"
    _assert_refusal_message(err)
    assert saved.read_bytes() == before, (
        "insarhub_config.json changed during a refused search:\n"
        f"before: {before.decode()}\nafter:  {saved.read_text()}")


@pytest.mark.parametrize("config_form", ["path", "bare"])
def test_cli_list_options_with_saved_config_hides_stack_from_id(config_form, cli, tmp_path):
    """`--list-options --config PATH` and bare `--list-options --config` (which
    reads <workdir>/insarhub_config.json, the same file a bare-`--config` search
    reads) both print the saved values of an old workdir. The saved
    stack_from_id is deliberately left in the file, so the listing must skip it
    by field name, not because the value is unset. If this fails, the listing
    advertises a value (and flag) the CLI now rejects."""
    stack = tmp_path / "p20_f118"
    _write_old_stack_config(stack)
    config_args = (["--config", str(stack / "insarhub_config.json")]
                   if config_form == "path" else ["--config"])

    code, out, err = cli("downloader", "-N", "S1_SLC", "-w", str(stack),
                         "--list-options", *config_args)

    assert code == 0, err
    rel_orbit = [l for l in out.splitlines() if l.strip().startswith("--relativeOrbit ")]
    assert rel_orbit and rel_orbit[0].split()[-1] == str(PAROWAN_PATH), (
        f"sanity: the saved config was not read (relativeOrbit line: {rel_orbit}):\n{out}")
    assert "stack_from_id" not in out and "stack-from-id" not in out, out
    assert PAROWAN_REFERENCE not in out, "the saved stack_from_id VALUE was printed"


# ── CLI flags ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("flag", ["--stack_from_id", "--stack-from-id"])
def test_cli_rejects_stack_from_id_flag_as_unknown(flag, cli, tmp_path, monkeypatch):
    """The flag is no longer generated, so it is rejected like any typo -- before
    a downloader is built or ASF is queried. If this fails, the CLI still offers
    an option that cannot work, and using it starts the search instead of
    failing on the spot."""
    rec = install_fake_asf(monkeypatch)

    code, out, err = cli("downloader", "-N", "S1_SLC", "-w", str(tmp_path),
                         "--AOI", PAROWAN_AOI, "--start", PAROWAN_START,
                         "--end", PAROWAN_END, "--relativeOrbit", str(PAROWAN_PATH),
                         flag, PAROWAN_REFERENCE)

    assert rec.calls == [], f"the search ran ({len(rec.calls)} asf.search call(s)) instead of rejecting {flag}"
    assert rec.sleeps == [], f"search() backed off {rec.sleeps} s"
    assert code != 0
    assert "Unknown flags" in err, f"{flag} was not rejected as an unknown flag:\n{err}"
    assert flag in err, f"the error does not name {flag}:\n{err}"


def test_cli_list_options_no_longer_offers_stack_from_id(cli, tmp_path):
    """`--list-options` is how users discover config flags. If this fails, it
    still advertises stack_from_id, which the CLI now rejects."""
    code, out, err = cli("downloader", "-N", "S1_SLC", "-w", str(tmp_path), "--list-options")

    assert code == 0, err
    assert "relativeOrbit" in out, "sanity: --list-options printed no fields at all"
    assert "stack_from_id" not in out and "stack-from-id" not in out


# ── GUI ──────────────────────────────────────────────────────────────────────

def test_gui_search_with_stack_from_id_override_errors_fast(api_client, tmp_path, monkeypatch):
    """POST /api/search with stack_from_id in overrides finishes as an error job
    naming the field, without querying ASF or backing off. If this fails, the
    GUI's search spinner runs ~17 minutes before showing a TypeError."""
    rec = install_fake_asf(monkeypatch)
    west, south, east, north = -112.98, 37.82, -112.80, 38.00

    started = api_client.post("/api/search", json={
        "west": west, "south": south, "east": east, "north": north,
        "wkt": PAROWAN_AOI,
        "start": PAROWAN_START, "end": PAROWAN_END,
        "workdir": str(tmp_path),
        "downloaderType": "S1_SLC",
        "overrides": {"relativeOrbit": PAROWAN_PATH, "stack_from_id": PAROWAN_REFERENCE},
    })
    assert started.status_code == 200, started.text
    job = api_client.get(f"/api/jobs/{started.json()['job_id']}").json()

    assert rec.calls == [], f"asf.search was called {len(rec.calls)} time(s)"
    assert rec.sleeps == [], f"search() backed off {rec.sleeps} s"
    assert job["status"] == "error", job
    _assert_refusal_message(job["message"])


def test_gui_folder_download_with_saved_stack_from_id_errors_fast(api_client, tmp_path,
                                                                  monkeypatch):
    """POST /api/folder-download re-runs the search from a job folder's saved
    insarhub_config.json. For an old folder saved with stack_from_id the job
    must end as an error carrying the refusal, with no ASF query and no
    backoff. If this fails, "Download" on an old job in the GUI queue either
    hangs ~17 minutes or downloads a broader search than the folder describes."""
    rec = install_fake_asf(monkeypatch)
    folder = tmp_path / "p20_f118"
    _write_old_stack_config(folder)

    started = api_client.post("/api/folder-download", json={"folder_path": str(folder)})
    assert started.status_code == 200, started.text
    job = api_client.get(f"/api/jobs/{started.json()['job_id']}").json()

    assert rec.calls == [], f"asf.search was called {len(rec.calls)} time(s)"
    assert rec.granule_calls == [], f"asf.granule_search was called: {rec.granule_calls}"
    assert rec.sleeps == [], f"search() backed off {rec.sleeps} s"
    assert job["status"] == "error", job
    _assert_refusal_message(job["message"])


def test_gui_no_longer_offers_stack_from_id(api_client):
    """The settings form is built from /api/workflows field metadata, and its
    defaults seed /api/settings downloader_config, which add-job and
    download-stack apply to every new stack. If this fails, the GUI API
    advertises stack_from_id (a form field could render it, and its default
    would be copied into every new stack's config), though an AOI search now
    refuses it."""
    workflows = api_client.get("/api/workflows").json()
    offered = {name: [f["key"] for f in meta["fields"]]
               for name, meta in workflows["downloaders"].items()}
    assert offered, "sanity: /api/workflows lists no downloaders"
    assert not {n for n, keys in offered.items() if "stack_from_id" in keys}

    settings = api_client.get("/api/settings").json()
    assert "stack_from_id" not in settings["downloader_config"]
