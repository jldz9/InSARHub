"""Tier 2 -- how the local processors run work in the background, and stop it.

ISCE2_S1, ISCE3_Burst and GMTSAR_S1 all detach their work the same way: fork,
start a new session, point fds 1/2 at ``executor.log``, record the child in
``executor.pid``, and let the parent return. Container runs do the same around
``docker run``/apptainer. ``cancel()`` reverses it by signalling that PID's
process group, or by ``scancel`` on an HPC run.

These tests run the real fork rather than reading the source, so they prove the
behaviour whichever module the mechanism lives in.
"""

from __future__ import annotations

import contextlib
import io
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import _processors

posix_only = pytest.mark.skipif(os.name != "posix", reason="needs os.fork")


# ── helpers ──────────────────────────────────────────────────────────────────

def _wait_child(pid_file: Path, timeout: float = 20.0) -> int:
    """Reap the forked executor named in *pid_file*; return its pid."""
    pid = int(pid_file.read_text().strip())
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        done, _status = os.waitpid(pid, os.WNOHANG)
        if done:
            return pid
        time.sleep(0.05)
    os.kill(pid, signal.SIGKILL)
    raise AssertionError(f"forked executor {pid} did not finish in {timeout}s")


def _work(marker: Path, fail: bool = False):
    def run(*_a, **_kw):
        print("WORK-RAN")  # unflushed on purpose: os._exit() must not lose it
        if fail:
            raise RuntimeError("boom")
        marker.write_text("done")
    return run


def _isce2(tmp_path, monkeypatch, **cfg):
    return _processors.make_isce2(tmp_path / "wd", monkeypatch, **cfg)


def _isce3(tmp_path, monkeypatch, **cfg):
    return _processors.make_isce3(tmp_path / "wd", **cfg)


def _gmtsar(tmp_path, monkeypatch, **cfg):
    return _processors.make_gmtsar(tmp_path / "wd", monkeypatch, **cfg)


def _start_local(p, work) -> None:
    """Kick off each processor's local background run with *work* as the payload."""
    name = type(p).__name__
    if name == "ISCE2_S1":
        p._step_executor = work
        p._start_local_background(["run_01_x"])
    elif name == "ISCE3_Burst":
        p._run_stages = work
        p._start_local_background(["dem"])
    else:
        p._run_local_or_sync(work)


FACTORIES = {"isce2": _isce2, "isce3": _isce3, "gmtsar": _gmtsar}


# ── local background runs ────────────────────────────────────────────────────

@posix_only
@pytest.mark.parametrize("which", sorted(FACTORIES))
def test_local_run_detaches_and_logs(which, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("INSARHUB_CONTAINER_CHILD", raising=False)
    p = FACTORIES[which](tmp_path, monkeypatch)
    marker = tmp_path / "ran"
    _start_local(p, _work(marker))

    out = capsys.readouterr().out
    assert "running in background (PID" in out
    pid = _wait_child(p._paths.executor_pid)
    assert pid != os.getpid(), "the work must run in a forked child"
    assert marker.read_text() == "done"


# Python-level output of the forked child. dup2 only re-points fds 1/2; when
# sys.stdout had been replaced (pytest, Jupyter) print() kept writing to the
# replacement and executor.log never saw it, and os._exit() skipped flushing,
# so buffered lines were lost even when sys.stdout was the real fd 1.
# (Regression record: tier4_regression/test_bug_executor_output_lost.py.)


@posix_only
@pytest.mark.parametrize("which", sorted(FACTORIES))
def test_local_run_python_output_reaches_log(which, tmp_path, monkeypatch):
    monkeypatch.delenv("INSARHUB_CONTAINER_CHILD", raising=False)
    p = FACTORIES[which](tmp_path, monkeypatch)
    _start_local(p, _work(tmp_path / "ran"))
    _wait_child(p._paths.executor_pid)
    assert "WORK-RAN" in p._paths.executor_log.read_text()


@posix_only
@pytest.mark.parametrize("which", sorted(FACTORIES))
def test_local_run_failure_lands_in_log(which, tmp_path, monkeypatch):
    """os._exit() never flushes Python's stderr, so the child must log it itself."""
    monkeypatch.delenv("INSARHUB_CONTAINER_CHILD", raising=False)
    p = FACTORIES[which](tmp_path, monkeypatch)
    _start_local(p, _work(tmp_path / "ran", fail=True))
    _wait_child(p._paths.executor_pid)
    log = p._paths.executor_log.read_text()
    assert "[executor] local run failed: boom" in log
    assert "Traceback" in log


@posix_only
@pytest.mark.parametrize("which", sorted(FACTORIES))
def test_local_run_survives_replaced_stdout(which, tmp_path, monkeypatch):
    """The fork bug: sys.stdout.fileno() raises once stdout is replaced
    (pytest capture, Jupyter, redirect_stdout), killing the child before any work."""
    monkeypatch.delenv("INSARHUB_CONTAINER_CHILD", raising=False)
    p = FACTORIES[which](tmp_path, monkeypatch)
    marker = tmp_path / "ran"
    with contextlib.redirect_stdout(io.StringIO()):
        _start_local(p, _work(marker))
    _wait_child(p._paths.executor_pid)
    assert marker.read_text() == "done"


@pytest.mark.parametrize("which", sorted(FACTORIES))
def test_container_child_runs_inline(which, tmp_path, monkeypatch):
    """Inside a container the run must NOT fork again: the container's main
    process exiting right after the fork would tear the container down."""
    monkeypatch.setenv("INSARHUB_CONTAINER_CHILD", "1")
    p = FACTORIES[which](tmp_path, monkeypatch)
    marker = tmp_path / "ran"
    _start_local(p, _work(marker))
    assert marker.read_text() == "done", "work ran synchronously in this process"
    assert not p._paths.executor_pid.exists()


# ── container launches ───────────────────────────────────────────────────────

def _fake_wrap(monkeypatch, script: str):
    """Replace the docker/apptainer wrapper with a plain shell snippet that
    echoes the command it was asked to run."""
    from insarhub.utils import container
    seen = {}

    def wrap(image, cmd, workdir):
        seen["cmd"] = cmd
        return f"echo 'CMD:{cmd}'; {script}"

    monkeypatch.setattr(container, "wrap_container_cmd", wrap)
    return seen


def _launch_container(p) -> None:
    name = type(p).__name__
    if name == "ISCE3_Burst":
        p._reinvoke_via_container(steps=["dem"])
    else:
        p._reinvoke_via_container("submit")


@posix_only
@pytest.mark.parametrize("which", sorted(FACTORIES))
def test_container_launch_runs_cli_inside_image(which, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("INSARHUB_CONTAINER_CHILD", raising=False)
    p = FACTORIES[which](tmp_path, monkeypatch, container="example/insarhub:test")
    _fake_wrap(monkeypatch, "exit 0")
    _launch_container(p)
    assert "Container executor running in background (PID" in capsys.readouterr().out

    pid = _wait_child(p._paths.executor_pid)
    log = p._paths.executor_log.read_text()
    assert f"CMD:INSARHUB_CONTAINER_CHILD=1" in log
    assert f"insarhub processor -N {type(p).name} -w {p.workdir} submit" in log
    if which in ("isce2", "isce3"):
        # The host-side liveness marker is the FORKED child's pid.
        assert f"INSARHUB_HOST_PID={pid}" in log


@posix_only
def test_isce3_container_that_never_starts_marks_stage_failed(tmp_path, monkeypatch):
    """docker exit 125 = image missing. Without this the stage sits PENDING forever."""
    monkeypatch.delenv("INSARHUB_CONTAINER_CHILD", raising=False)
    p = _isce3(tmp_path, monkeypatch, container="example/missing:tag")
    _fake_wrap(monkeypatch, "exit 125")
    _launch_container(p)
    _wait_child(p._paths.executor_pid)
    assert p._get_status("dem") == "FAILED"


@posix_only
def test_isce3_container_failure_reason_reaches_log(tmp_path, monkeypatch):
    monkeypatch.delenv("INSARHUB_CONTAINER_CHILD", raising=False)
    p = _isce3(tmp_path, monkeypatch, container="example/missing:tag")
    _fake_wrap(monkeypatch, "exit 125")
    _launch_container(p)
    _wait_child(p._paths.executor_pid)
    assert "missing or misnamed" in p._paths.executor_log.read_text()


# ── cancel(): local executor ─────────────────────────────────────────────────

def _sleeper(pid_file: Path) -> subprocess.Popen:
    """A real detached process group standing in for a running executor."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                            start_new_session=True)
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text(str(proc.pid))
    return proc


@posix_only
@pytest.mark.parametrize("which", sorted(FACTORIES))
def test_cancel_terminates_local_executor(which, tmp_path, monkeypatch, capsys):
    p = FACTORIES[which](tmp_path, monkeypatch)
    monkeypatch.setattr(type(p), "_live_job_names", staticmethod(lambda: {}), raising=False)
    proc = _sleeper(p._paths.executor_pid)
    try:
        p.cancel()
        assert proc.wait(timeout=10) == -signal.SIGTERM
    finally:
        if proc.poll() is None:
            proc.kill()
    assert not p._paths.executor_pid.exists()
    assert "SIGTERM" in capsys.readouterr().out


@posix_only
@pytest.mark.parametrize("which", sorted(FACTORIES))
def test_cancel_with_finished_executor(which, tmp_path, monkeypatch, capsys):
    p = FACTORIES[which](tmp_path, monkeypatch)
    monkeypatch.setattr(type(p), "_live_job_names", staticmethod(lambda: {}), raising=False)
    proc = _sleeper(p._paths.executor_pid)
    proc.kill()
    proc.wait()
    p.cancel()
    assert "finished" in capsys.readouterr().out
    assert not p._paths.executor_pid.exists()


@posix_only
def test_isce3_cancel_marks_running_stage_failed(tmp_path, monkeypatch):
    p = _isce3(tmp_path, monkeypatch)
    monkeypatch.setattr(type(p), "_live_job_names", staticmethod(lambda: {}))
    p._set_status("dem", "RUNNING")
    proc = _sleeper(p._paths.executor_pid)
    try:
        p.cancel()
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert p._get_status("dem") == "FAILED"


# ── cancel(): SLURM ──────────────────────────────────────────────────────────

def test_isce3_cancel_scancels_managers_then_children(tmp_path, monkeypatch):
    """Recorded chain ids and live managers first, then a FRESH queue read.

    The fake queue plays a manager that submits child 204 just before it dies;
    a single up-front read of the queue would leave 204 running unmanaged.
    """
    p = _isce3(tmp_path, monkeypatch)
    phase = p._hpc_dir() / "dem"
    phase.mkdir(parents=True)
    (phase / "chained_job_id.txt").write_text("101\n")
    prefix = p._job_prefix()
    queue = {"102": f"{prefix}ifg_mgr", "202": f"{prefix}dem_0000",
             "303": "someone_elses_job"}
    monkeypatch.setattr(type(p), "_live_job_names", staticmethod(lambda: dict(queue)))
    calls = []

    def fake_run(cmd, *a, **kw):
        calls.append(cmd)
        if cmd[:1] == ["scancel"] and "102" in cmd:
            queue["204"] = f"{prefix}ifg_0003"
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    p.cancel()
    assert calls == [["scancel", "101", "102"], ["scancel", "202", "204"]]


def test_isce2_cancel_scancels_manager_and_children(tmp_path, monkeypatch):
    """Managers first, then the children -- re-read AFTER the managers are gone.

    The fake scancel plays a manager that submits one more child (13) in the
    moment before it dies; reading the child list up front would orphan it.
    """
    p = _isce2(tmp_path, monkeypatch)
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    children = log_dir / "submitted_child_jobs.txt"
    children.write_text("11\n12\n")
    p.jobs["run_01_x"] = {"slurm_job_ids": ["10"], "hpc_manager": True,
                          "log_dir": str(log_dir), "status": "RUNNING"}
    calls = []

    def fake_run(cmd, *a, **kw):
        calls.append(cmd)
        if cmd == ["scancel", "10"]:
            children.write_text("11\n12\n13\n")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    p.cancel()
    assert calls == [["scancel", "10"], ["scancel", "11", "12", "13"]]
    assert p.jobs["run_01_x"]["status"] == "FAILED"


def test_isce2_cancel_finds_chained_manager(tmp_path, monkeypatch):
    """A manager submitted by the chain is only recorded in its job_id_file
    until refresh() runs -- cancel must not need a refresh first."""
    p = _isce2(tmp_path, monkeypatch)
    first, second = tmp_path / "g1", tmp_path / "g2"
    first.mkdir()
    second.mkdir()
    (second / "chained_job_id.txt").write_text("20\n")
    p.jobs["run_01_x"] = {"slurm_job_ids": ["10"], "hpc_manager": True,
                          "log_dir": str(first), "status": "SUCCEEDED"}
    p.jobs["run_02_y"] = {"slurm_job_ids": [], "hpc_manager": True,
                          "log_dir": str(second), "status": "PENDING",
                          "job_id_file": str(second / "chained_job_id.txt")}
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, *a, **kw: calls.append(cmd)
                        or subprocess.CompletedProcess(cmd, 0, "", ""))
    monkeypatch.setattr(time, "sleep", lambda s: None)
    p.cancel()
    assert calls == [["scancel", "10", "20"]]
    assert p.jobs["run_02_y"]["status"] == "FAILED"


# ── squeue parsing ───────────────────────────────────────────────────────────

def _live_job_name_readers():
    from insarhub.processor.gmtsar_s1 import GMTSAR_S1
    from insarhub.processor.isce3_base import ISCE3_Base
    return {"isce3": ISCE3_Base._live_job_names, "gmtsar": GMTSAR_S1._live_job_names}


@pytest.mark.parametrize("which", ["isce3", "gmtsar"])
def test_live_job_names_parses_squeue(which, monkeypatch):
    out = "101 b_ab12_dem_mgr\n102 name with spaces\n\nbad-line\n"
    monkeypatch.setattr(subprocess, "run", lambda cmd, *a, **kw:
                        subprocess.CompletedProcess(cmd, 0, out, ""))
    assert _live_job_name_readers()[which]() == {
        "101": "b_ab12_dem_mgr", "102": "name with spaces"}


@pytest.mark.parametrize("which", ["isce3", "gmtsar"])
@pytest.mark.parametrize("failure", ["nonzero", "missing"])
def test_live_job_names_without_squeue(which, failure, monkeypatch):
    def run(cmd, *a, **kw):
        if failure == "missing":
            raise FileNotFoundError("squeue")
        return subprocess.CompletedProcess(cmd, 1, "", "slurm_load_jobs error")
    monkeypatch.setattr(subprocess, "run", run)
    assert _live_job_name_readers()[which]() == {}
