"""Tier 2 -- the SLURM tier-3 driver's own logic, without a cluster.

tier3_e2e/_slurm.py only ever runs on a login node, for hours at a time. A bug
in its polling or site-option handling would surface as a wasted cluster run,
so its decisions are pinned here against fake squeue output and fake statuses.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tier3_e2e"))

import _slurm  # noqa: E402


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setenv("INSARHUB_SLURM_POLL", "0")
    monkeypatch.setattr(_slurm.time, "sleep", lambda s: None)


# ── sbatch_options.json ──────────────────────────────────────────────────────

def test_site_options_reach_every_job(tmp_path, monkeypatch):
    (tmp_path / "sbatch_options.json").write_text(json.dumps({
        "_steps": {"dem": "doc"},
        "default": {"partition": "all", "time": "02:00:00"},
        "dem": {"partition": "all", "time": "08:00:00", "mem": "64G"},
        "manager": {"partition": "all"},
    }))
    monkeypatch.setenv("INSARHUB_SLURM_PARTITION", "compute")
    monkeypatch.setenv("INSARHUB_SLURM_MANAGER_PARTITION", "long")
    monkeypatch.setenv("INSARHUB_SLURM_ACCOUNT", "proj01")
    monkeypatch.setenv("INSARHUB_SLURM_OPTIONS", '{"time": "04:00:00"}')

    opts = _slurm.apply_site_options(tmp_path)

    assert opts["_steps"] == {"dem": "doc"}, "metadata entries are left alone"
    assert opts["default"] == {"partition": "compute", "time": "04:00:00", "account": "proj01"}
    # A stage keeps its own sizing except what the site overrides globally.
    assert opts["dem"] == {"partition": "compute", "mem": "64G", "account": "proj01"}
    assert opts["manager"] == {"partition": "long"}
    for key in ("17", "sbas"):          # analyzer keys exist before the analyzer runs
        assert opts[key]["partition"] == "compute"
    assert json.loads((tmp_path / "sbatch_options.json").read_text()) == opts


# ── squeue ───────────────────────────────────────────────────────────────────

def test_live_jobs_only_counts_this_workdir(tmp_path, monkeypatch):
    mine, other = tmp_path / "run", tmp_path / "other"
    mine.mkdir()
    other.mkdir()
    out = (f"11|i02_mgr|{mine}\n12|i02_0000|{mine}/isce\n"
           f"13|i02_mgr|{other}\n14|unrelated|/home/x\n")
    monkeypatch.setattr(subprocess, "run", lambda cmd, *a, **kw:
                        subprocess.CompletedProcess(cmd, 0, out, ""))
    assert _slurm.live_jobs(mine) == {"11": "i02_mgr", "12": "i02_0000"}


# ── the wait loop ────────────────────────────────────────────────────────────

def _script(monkeypatch, polls):
    """Feed wait_for_processor one (statuses, live_jobs) pair per poll."""
    seq = iter(polls)
    state = {}

    def statuses(proc, wd):
        state["cur"] = next(seq)
        return dict(state["cur"][0])

    monkeypatch.setattr(_slurm, "processor_statuses", statuses)
    monkeypatch.setattr(_slurm, "live_jobs", lambda wd: dict(state["cur"][1]))
    monkeypatch.setattr(_slurm, "tail_logs", lambda wd: "<logs>")
    submits = []
    monkeypatch.setattr(_slurm, "submit", lambda proc, wd, steps=(), extra=():
                        submits.append(list(steps)))
    return submits


def _wait(tmp_path, **kw):
    return _slurm.wait_for_processor("P", tmp_path, deadline=float("inf"), **kw)


def test_wait_returns_when_everything_succeeded(tmp_path, monkeypatch):
    _script(monkeypatch, [
        ({"a": "RUNNING", "b": "PENDING"}, {"1": "x_mgr"}),
        ({"a": "SUCCEEDED", "b": "SUCCEEDED"}, {}),
    ])
    assert _wait(tmp_path) == {"a": "SUCCEEDED", "b": "SUCCEEDED"}


def test_wait_raises_on_failure_with_logs(tmp_path, monkeypatch):
    _script(monkeypatch, [({"a": "FAILED", "b": "PENDING"}, {"1": "x_mgr"})])
    with pytest.raises(AssertionError, match=r"FAILED \['a'\][\s\S]*<logs>"):
        _wait(tmp_path)


def test_wait_survives_a_chain_handover(tmp_path, monkeypatch):
    """One empty poll between managers is normal; it must not be read as a stall."""
    _script(monkeypatch, [
        ({"a": "SUCCEEDED", "b": "PENDING"}, {}),             # old manager gone ...
        ({"a": "SUCCEEDED", "b": "RUNNING"}, {"2": "y_mgr"}),  # ... next one queued
        ({"a": "SUCCEEDED", "b": "SUCCEEDED"}, {}),
    ])
    assert _wait(tmp_path)["b"] == "SUCCEEDED"


def test_wait_resubmits_deferred_isce3_stages(tmp_path, monkeypatch):
    submits = _script(monkeypatch, [
        ({"dem": "SUCCEEDED", "ifg": "PENDING"}, {}),
        ({"dem": "SUCCEEDED", "ifg": "PENDING"}, {}),          # idle twice -> resubmit
        ({"dem": "SUCCEEDED", "ifg": "RUNNING"}, {"3": "b_ifg_mgr"}),
        ({"dem": "SUCCEEDED", "ifg": "SUCCEEDED"}, {}),
    ])
    _wait(tmp_path, resubmit_deferred=True)
    assert submits == [["ifg"]]


def test_wait_reports_a_stalled_chain(tmp_path, monkeypatch):
    _script(monkeypatch, [
        ({"a": "SUCCEEDED", "b": "PENDING"}, {}),
        ({"a": "SUCCEEDED", "b": "PENDING"}, {}),
    ])
    with pytest.raises(AssertionError, match=r"queue is empty but \['b'\] never finished"):
        _wait(tmp_path)
