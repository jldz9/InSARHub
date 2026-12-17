"""Tier 2 -- every local processor honours the one LocalProcessor contract.

The CLI and the GUI call ISCE2_S1, GMTSAR_S1, ISCE3_Burst and ISCE3_NISAR the
same way, with no per-processor branches (see LocalProcessor's docstring).
Before that, each caller compensated for each processor: the GUI dropped
`steps` because GMTSAR_S1.submit() raised TypeError on it, the CLI had to
probe signatures before calling watch()/refresh(), and both looked processor
behaviour up by name -- which is how the GUI handed ISCE3 workdirs ISCE2's
sbatch template. This file is what keeps the contract from drifting again.
"""

from __future__ import annotations

import inspect
import re
import subprocess
import time
from pathlib import Path

import pytest

import _processors
from insarhub.core.base import LocalProcessor
from insarhub.core.registry import Processor

LOCAL = sorted(name for name, cls in Processor._registry.items()
               if isinstance(cls, type) and issubclass(cls, LocalProcessor))
SRC = Path(__file__).resolve().parents[2] / "src" / "insarhub"


def test_the_local_processors_are_all_here():
    assert {"ISCE2_S1", "GMTSAR_S1", "ISCE3_Burst", "ISCE3_NISAR"} <= set(LOCAL)


# ── signatures ───────────────────────────────────────────────────────────────

def _params(cls, method):
    return inspect.signature(getattr(cls, method)).parameters


@pytest.mark.parametrize("name", LOCAL)
def test_submit_takes_steps_and_force(name):
    p = _params(Processor._registry[name], "submit")
    assert p["steps"].default is None, f"{name}.submit(steps=None)"
    assert p["force"].default is False, f"{name}.submit(force=False)"


@pytest.mark.parametrize("name", LOCAL)
@pytest.mark.parametrize("method, kwargs", [
    ("refresh", {"ls"}),
    ("watch", {"refresh_interval"}),
    ("retry", set()),
    ("cancel", set()),
    ("save", set()),
])
def test_lifecycle_methods_share_one_signature(name, method, kwargs):
    params = _params(Processor._registry[name], method)
    missing = kwargs - set(params)
    assert not missing, f"{name}.{method} lacks {missing}"
    required = [n for n, prm in params.items()
                if n != "self" and prm.default is inspect.Parameter.empty
                and prm.kind not in (prm.VAR_POSITIONAL, prm.VAR_KEYWORD)]
    assert not required, f"{name}.{method}() must be callable with no arguments; requires {required}"


# ── declared behaviour ───────────────────────────────────────────────────────

@pytest.mark.parametrize("name", LOCAL)
def test_sbatch_template_is_the_processors_own(name):
    cls = Processor._registry[name]
    tmpl = cls.sbatch_template()
    assert "default" in tmpl and "manager" in tmpl
    isce2_numbered = "01" in tmpl.get("_steps", {})
    assert isce2_numbered == (name == "ISCE2_S1"), (
        f"{name} gets {'ISCE2' if isce2_numbered else 'a non-ISCE2'} step template")


def test_forceable_steps():
    from insarhub.processor.isce3_burst import ISCE3_Burst
    from insarhub.processor.isce3_nisar import ISCE3_NISAR

    isce2 = Processor._registry["ISCE2_S1"].forceable_steps()
    assert isce2[0] == "run_01_unpack_topo_reference" and len(isce2) == 16
    assert ISCE3_Burst.forceable_steps() == list(ISCE3_Burst._IMPLEMENTED)
    assert ISCE3_NISAR.forceable_steps() == list(ISCE3_NISAR._IMPLEMENTED)
    assert Processor._registry["GMTSAR_S1"].forceable_steps() == []


def test_prepare_pairs(monkeypatch):
    from insarhub.processor import gmtsar_s1

    raw = [["A", "B"], ["B", "C"]]
    assert Processor._registry["ISCE2_S1"].prepare_pairs(raw) == [("A", "B"), ("B", "C")]

    seen = {}
    monkeypatch.setattr(gmtsar_s1, "pairs_from_downloader", lambda pairs, slc_dir, orbit_dir:
                        seen.update(slc=slc_dir, orbit=orbit_dir) or
                        [(r + ".SAFE", "r.EOF", s + ".SAFE", "s.EOF") for r, s in pairs])
    out = gmtsar_s1.GMTSAR_S1.prepare_pairs(raw, slc_dir="/slc")
    assert out[0] == ("A.SAFE", "r.EOF", "B.SAFE", "s.EOF")
    assert seen == {"slc": "/slc", "orbit": "/slc"}, "orbit_dir defaults to slc_dir"
    four = [("a", "b", "c", "d")]
    assert gmtsar_s1.GMTSAR_S1.prepare_pairs(four, slc_dir="/slc") == four


# ── behaviour behind the signatures ──────────────────────────────────────────

def test_gmtsar_rejects_steps_with_a_reason(tmp_path, monkeypatch):
    p = _processors.make_gmtsar(tmp_path / "wd", monkeypatch)
    for kwargs in ({"steps": ["merge"]}, {"force": True}):
        with pytest.raises(ValueError, match="whole pipeline"):
            p.submit(**kwargs)


def test_gmtsar_save_returns_its_path(tmp_path, monkeypatch):
    p = _processors.make_gmtsar(tmp_path / "wd", monkeypatch)
    path = p.save()
    assert isinstance(path, Path) and path.is_file()


def _isce3_jobs(statuses):
    return {s: {"stage": s, "status": st} for s, st in statuses.items()}


def test_isce3_watch_blocks_until_nothing_runs(tmp_path, monkeypatch):
    """It used to refresh once and return, unlike every other processor."""
    p = _processors.make_isce3(tmp_path / "wd")
    seq = iter([{"dem": "RUNNING", "ifg": "PENDING"},
                {"dem": "SUCCEEDED", "ifg": "RUNNING"},
                {"dem": "SUCCEEDED", "ifg": "SUCCEEDED"}])
    calls = []
    monkeypatch.setattr(p, "refresh", lambda ls=None: calls.append(1) or _isce3_jobs(next(seq)))
    monkeypatch.setattr(time, "sleep", lambda s: None)
    jobs = p.watch(refresh_interval=0)
    assert len(calls) == 3
    assert {j["status"] for j in jobs.values()} == {"SUCCEEDED"}


def test_isce3_watch_returns_when_pending_work_was_never_started(tmp_path, monkeypatch):
    p = _processors.make_isce3(tmp_path / "wd")
    monkeypatch.setattr(p, "refresh", lambda ls=None: _isce3_jobs({"dem": "PENDING"}))
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("must not wait"))
    p.watch(refresh_interval=0)


def test_isce3_watch_waits_for_a_live_executor(tmp_path, monkeypatch):
    """Right after submit the forked executor exists before any stage says RUNNING."""
    p = _processors.make_isce3(tmp_path / "wd")
    proc = subprocess.Popen(["sleep", "30"]) if Path("/bin/sleep").exists() else None
    if proc is None:
        pytest.skip("needs /bin/sleep")
    try:
        p._paths.executor_pid.write_text(str(proc.pid))
        seq = iter([{"dem": "PENDING"}, {"dem": "SUCCEEDED"}])

        def refresh(ls=None):
            jobs = _isce3_jobs(next(seq))
            if jobs["dem"]["status"] == "SUCCEEDED":
                proc.kill()
                proc.wait()
            return jobs

        monkeypatch.setattr(p, "refresh", refresh)
        monkeypatch.setattr(time, "sleep", lambda s: None)
        assert p.watch(refresh_interval=0)["dem"]["status"] == "SUCCEEDED"
    finally:
        if proc.poll() is None:
            proc.kill()


def test_isce2_force_reruns_succeeded_steps(tmp_path, monkeypatch):
    """force=True ignores skip_existing for this call; default still skips."""
    from insarhub.processor import isce2_s1
    from insarhub.utils.status import _write_status

    p = _processors.make_isce2(tmp_path / "wd", monkeypatch)
    monkeypatch.setattr(isce2_s1, "_prepare_dem", lambda cfg, wd: tmp_path / "dem.wgs84")
    monkeypatch.setattr(p, "_resolve_aux_dir", lambda: tmp_path)

    def run_files(dem, aux, pairs=None):
        p._run_files_dir.mkdir(parents=True, exist_ok=True)
        for name in ("run_01_a", "run_02_b"):
            (p._run_files_dir / name).write_text("echo hi\n")

    monkeypatch.setattr(p, "_generate_run_files", run_files)
    started = []
    monkeypatch.setattr(p, "_start_local_background", lambda steps: started.append(steps))

    run_files(None, None)
    _write_status(p._run_files_dir, "run_01_a", "SUCCEEDED")
    p.submit()
    assert started[-1] == ["run_02_b"]
    p.submit(force=True)
    assert started[-1] == ["run_01_a", "run_02_b"]


# ── no processor names in the callers ────────────────────────────────────────

CALLERS = [SRC / "cli" / "main.py", SRC / "app" / "routes" / "processor.py"]
NAME_CHECK = re.compile(r"""(==|!=)\s*["'](ISCE2_S1|GMTSAR_S1|ISCE3_Burst|ISCE3_NISAR)["']""")


@pytest.mark.parametrize("path", CALLERS, ids=lambda p: p.name)
def test_callers_do_not_branch_on_processor_names(path):
    """Behaviour belongs on the class (sbatch_template, forceable_steps,
    prepare_pairs); a name check in a caller is how the GUI and CLI drifted."""
    hits = [f"{i}: {line.strip()}"
            for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
            if NAME_CHECK.search(line)]
    assert not hits, f"{path.name} branches on a processor name:\n" + "\n".join(hits)
