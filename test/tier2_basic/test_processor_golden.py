"""Tier 2 -- golden snapshots of the scripts the local processors generate.

Most of the HPC behaviour of ISCE2_S1, ISCE3_Burst and GMTSAR_S1 is TEXT: sbatch
child scripts and the bash sliding-window managers that submit them. If a
refactor leaves that text byte-identical, it left the HPC behaviour identical,
and no SLURM cluster is needed to prove it.

Each case drives the real generator against a tmp workdir, gathers every file
it wrote into one snapshot, and compares it with ``golden/<case>.txt``.

Updating a snapshot is a deliberate act, never a side effect: run

    INSARHUB_UPDATE_GOLDEN=1 pytest test/tier2_basic/test_processor_golden.py

and review the diff of ``golden/`` like any other code change. A missing
snapshot fails rather than being written silently.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import _processors

GOLDEN_DIR = Path(__file__).parent / "golden"
UPDATE = bool(os.environ.get("INSARHUB_UPDATE_GOLDEN"))

# The generated files are bash + #SBATCH scripts for a Linux cluster, with
# POSIX paths baked in; on Windows the paths differ in every line.
pytestmark = pytest.mark.skipif(os.name != "posix", reason="SLURM scripts are POSIX-only")

FIXED_PATH = "/usr/local/bin:/usr/bin:/bin"
MANAGER_WALLTIME = "7-00:00:00"


# ── snapshot plumbing ────────────────────────────────────────────────────────

def _normalise(text: str, tmp_path: Path, extra: dict[str, str] | None = None) -> str:
    """Strip everything that varies between machines and runs."""
    for old, new in (extra or {}).items():
        text = text.replace(old, new)
    text = text.replace(str(tmp_path), "<TMP>")
    text = text.replace(sys.executable, "<PYTHON>")
    return text


def _assert_bash_parses(script: Path) -> None:
    """A snapshot only proves the text is unchanged; this proves it is valid bash."""
    bash = shutil.which("bash")
    if bash is None:
        return
    r = subprocess.run([bash, "-n", str(script)], capture_output=True, text=True)
    assert r.returncode == 0, f"{script.name} is not valid bash:\n{r.stderr}"


def _collect(root: Path, tmp_path: Path, extra: dict[str, str] | None = None) -> str:
    """Every file under *root*, sorted, as one reviewable text blob."""
    chunks = []
    for f in sorted(p for p in root.rglob("*") if p.is_file()):
        if f.suffix == ".sbatch":
            _assert_bash_parses(f)
        rel = f.relative_to(tmp_path).as_posix()
        chunks.append(f"=== {_normalise(rel, tmp_path, extra)} ===\n"
                      f"{_normalise(f.read_text(), tmp_path, extra)}")
    return "\n".join(chunks)


def _check(case: str, actual: str) -> None:
    golden = GOLDEN_DIR / f"{case}.txt"
    if UPDATE:
        golden.parent.mkdir(parents=True, exist_ok=True)
        golden.write_text(actual)
        return
    assert golden.exists(), (
        f"no golden snapshot for {case!r}; generate it with "
        f"INSARHUB_UPDATE_GOLDEN=1 and review the new file")
    expected = golden.read_text()
    assert actual == expected, (
        f"{case}: generated scripts differ from {golden.name}. If the change is "
        f"intended, regenerate with INSARHUB_UPDATE_GOLDEN=1 and review the diff.")


@pytest.fixture
def fixed_env(monkeypatch):
    """Pin the inputs generated scripts read from the environment."""
    from insarhub.utils import slurm_manager

    monkeypatch.setenv("PATH", FIXED_PATH)
    monkeypatch.delenv("PYTHONPATH", raising=False)
    # A manager's walltime is the partition maximum, read from `sinfo`.
    monkeypatch.setattr(slurm_manager, "manager_walltime",
                        lambda partition=None: MANAGER_WALLTIME)
    from insarhub.processor import isce2_base
    monkeypatch.setattr(isce2_base, "manager_walltime",
                        lambda partition=None: MANAGER_WALLTIME, raising=False)


CHILD_KWARGS = {"time": "04:00:00", "cpus_per_task": 4, "mem": "16G",
                "partition": "normal", "account": "proj01"}


# ── the shared builder (every processor's HPC path goes through it) ─────────

def test_shared_sliding_window_manager(tmp_path, fixed_env):
    from insarhub.utils.slurm_manager import build_sliding_window_manager

    d = tmp_path / "phase"
    (d / "logs").mkdir(parents=True)
    (d / "sbatch").mkdir()
    build_sliding_window_manager(
        job_name_base="b_demo",
        commands=["run-a --idx 0", "run-a --idx 1", "run-a --idx 2"],
        log_dir=d / "logs", sbatch_dir=d / "sbatch", max_concurrent=2,
        slurm_kwargs=dict(CHILD_KWARGS),
        env_lines=['export PATH="/opt/x/bin:$PATH"'],
        write_status_fn='write_status() { echo "$1" > "$LOG_DIR/status"; }',
        manager_partition="long",
        next_manager_script=tmp_path / "next" / "manager.sbatch",
        next_job_id_file=tmp_path / "next" / "chained_job_id.txt",
        file_prefix="demo", label="demo",
    )
    _check("shared_sliding_window_manager", _collect(d, tmp_path))


# ── ISCE2_S1 ─────────────────────────────────────────────────────────────────

ISCE2_SBATCH = {
    "default": {"partition": "normal", "account": "proj01",
                "time": "02:00:00", "cpus_per_task": 2, "mem": "8G"},
    "02": {"time": "1-00:00:00", "cpus_per_task": 8, "mem": "32G"},
    "03": {"time": "03:30:00", "cpus_per_task": 4, "mem": "48G"},
    "manager": {"partition": "long"},
}


def _isce2(tmp_path, monkeypatch):
    p = _processors.make_isce2(tmp_path / "wd", monkeypatch,
                               hpc_mode=True, max_concurrent_hpc=3,
                               sbatch_options_per_step=json.loads(json.dumps(ISCE2_SBATCH)))
    return p


def _isce2_step(p, step: str, cmds: list[str]) -> None:
    """Register a step the way ISCE2_S1.submit() does: a run file + log dir."""
    script = p._run_files_dir / step
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("\n".join(cmds) + "\n")
    log_dir = p._run_files_dir / f"{step}_logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    p.jobs[step] = {"script": str(script), "log_dir": str(log_dir)}


def test_isce2_cmd_sbatch_script(tmp_path, monkeypatch, fixed_env):
    p = _isce2(tmp_path, monkeypatch)
    step = "run_01_unpack_topo_reference"
    log_dir = p._run_files_dir / f"{step}_logs"
    log_dir.mkdir(parents=True)
    p._build_cmd_sbatch_script(step, "<PYTHON> SentinelWrapper.py -c cfg_0", 0, log_dir,
                               p._sbatch_opts_for_step(step))
    _check("isce2_cmd_sbatch_script", _collect(p._run_files_dir, tmp_path))


def test_isce2_step_manager(tmp_path, monkeypatch, fixed_env):
    p = _isce2(tmp_path, monkeypatch)
    step = "run_02_unpack_secondary_slc"
    log_dir = p._run_files_dir / f"{step}_logs"
    sbatch_dir = p._run_files_dir / f"{step}_sbatch"
    log_dir.mkdir(parents=True)
    sbatch_dir.mkdir(parents=True)
    p._build_step_manager_script(
        step, [f"<PYTHON> SentinelWrapper.py -c cfg_{i}" for i in range(4)],
        log_dir, p._sbatch_opts_for_step(step), sbatch_dir, max_concurrent=3,
        next_manager_script=p._run_files_dir / "run_03_x_sbatch" / "manager.sbatch",
        next_job_id_file=p._run_files_dir / "run_03_x_logs" / "chained_job_id.txt",
    )
    _check("isce2_step_manager", _collect(p._run_files_dir, tmp_path))


def test_isce2_group_manager(tmp_path, monkeypatch, fixed_env):
    """Two consecutive steps with equal command counts share one group manager."""
    p = _isce2(tmp_path, monkeypatch)
    steps = ["run_02_unpack_secondary_slc", "run_03_average_baseline"]
    for s in steps:
        _isce2_step(p, s, [f"SentinelWrapper.py -c {s}_cfg_{i} &" for i in range(3)])
    task_dir = p._run_files_dir / f"{steps[0]}_group"
    task_dir.mkdir()
    merged = p._merge_group_cfg([p._sbatch_opts_for_step(s) for s in steps])
    p._build_group_manager_script(
        steps, task_dir, max_concurrent=3, merged_cfg=merged, n_cmds=3,
        next_manager_script=p._run_files_dir / "run_04_x_sbatch" / "manager.sbatch",
        next_job_id_file=p._run_files_dir / "run_04_x_logs" / "chained_job_id.txt",
    )
    _check("isce2_group_manager", _collect(task_dir, tmp_path))


def test_isce2_group_resources(tmp_path, monkeypatch):
    """A group task takes the max cores/memory and the SUM of walltimes."""
    p = _isce2(tmp_path, monkeypatch)
    merged = p._merge_group_cfg([p._sbatch_opts_for_step("run_02_a"),
                                 p._sbatch_opts_for_step("run_03_b")])
    assert merged["cpus_per_task"] == 8
    assert merged["mem"] == "48G"
    assert merged["time"] == "1-03:30:00"


# ── ISCE3_Burst: a full HPC submission, sbatch mocked ───────────────────────

def test_isce3_hpc_submission(tmp_path, monkeypatch, fixed_env):
    from insarhub.utils import slurm_manager
    from insarhub.utils.hpc import load_or_init_sbatch_options

    p = _processors.make_isce3(tmp_path / "wd", hpc_mode=True, max_concurrent_hpc=4)
    phases = {
        "static": [("geo", [f"<PYTHON> -m insarhub run-stage-unit static {i}" for i in range(3)]),
                   ("mosaic", ["<PYTHON> -m insarhub run-stage-unit static"])],
        "ifg": [("", ["<PYTHON> -m insarhub run-stage-unit ifg"])],
    }
    monkeypatch.setattr(p, "hpc_phases", lambda stage: phases[stage])
    monkeypatch.setattr(p, "_check_child_interpreter", lambda tag: None)
    monkeypatch.setattr(p, "_check_no_live_jobs", lambda tag, stages, force: None)
    monkeypatch.setattr(p, "_hpc_env_lines", lambda: ['export PATH="/opt/isce3/bin:$PATH"'])
    monkeypatch.setattr(slurm_manager, "qos_max_submit_jobs", lambda part=None: (None, None))

    load_or_init_sbatch_options(p.workdir, default_template=p.SBATCH_DEFAULT_TEMPLATE)
    submitted = []

    def fake_run(cmd, *a, **kw):
        submitted.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="Submitted batch job 4242\n")

    monkeypatch.setattr(subprocess, "run", fake_run)
    p._submit_hpc(["static", "ifg"])

    assert len(submitted) == 1, "only the first phase's manager is submitted"
    tag = p._job_prefix()
    _check("isce3_hpc_submission",
           _collect(p.workdir / "hpc", tmp_path, extra={tag: "b_<SITE>_"}))


# ── the group manager actually runs (fake SLURM on PATH) ────────────────────

FAKE_SLURM = {
    # Runs the child to completion right away; its output must not leak into
    # the manager's $(sbatch ...) capture, where the job id is parsed from.
    "sbatch": '#!/bin/bash\n'
              'n=$(( $(cat "$FAKE_DIR/jid" 2>/dev/null || echo 100) + 1 )); echo $n > "$FAKE_DIR/jid"\n'
              'bash "$1" >/dev/null 2>&1\n'
              'echo "Submitted batch job $n"\n',
    "squeue": "#!/bin/bash\nexit 0\n",                        # every job already left the queue
    "sacct": '#!/bin/bash\necho "${FAKE_SACCT_STATE:-COMPLETED}"\n',
    "sleep": "#!/bin/bash\nexit 0\n",                         # the manager polls every 30s
}


def _run_group_manager(tmp_path, monkeypatch, commands_by_step, sacct_state="COMPLETED"):
    fake = tmp_path / "fakebin"
    fake.mkdir()
    for name, body in FAKE_SLURM.items():
        (fake / name).write_text(body)
        (fake / name).chmod(0o755)

    p = _isce2(tmp_path, monkeypatch)
    steps = list(commands_by_step)
    for s in steps:
        _isce2_step(p, s, commands_by_step[s])
    task_dir = p._run_files_dir / f"{steps[0]}_group"
    task_dir.mkdir()
    n = len(commands_by_step[steps[0]])
    script = p._build_group_manager_script(
        steps, task_dir, max_concurrent=2,
        merged_cfg=p._merge_group_cfg([p._sbatch_opts_for_step(s) for s in steps]), n_cmds=n)

    env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}",
           "FAKE_DIR": str(fake), "FAKE_SACCT_STATE": sacct_state}
    r = subprocess.run(["bash", str(script)], capture_output=True, text=True,
                       env=env, timeout=60)
    return p, steps, task_dir, r


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_isce2_group_manager_runs_every_task(tmp_path, monkeypatch):
    p, steps, task_dir, r = _run_group_manager(tmp_path, monkeypatch, {
        "run_02_a": [f"echo a{i}" for i in range(3)],
        "run_03_b": [f"echo b{i}" for i in range(3)],
    })
    assert r.returncode == 0, r.stdout + r.stderr
    for s in steps:
        log_dir = Path(p.jobs[s]["log_dir"])
        assert sorted(f.name for f in log_dir.glob("cmd_*.done")) == [
            "cmd_0000.done", "cmd_0001.done", "cmd_0002.done"]
    assert len((task_dir / "submitted_child_jobs.txt").read_text().split()) == 3
    assert "group status: SUCCEEDED" in r.stdout


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_isce2_group_manager_reports_failure(tmp_path, monkeypatch):
    # sacct claims COMPLETED, so only the task's OWN markers can report this.
    p, steps, task_dir, r = _run_group_manager(tmp_path, monkeypatch, {
        "run_02_a": ["echo ok", "sh -c 'exit 3'", "echo ok"],
        "run_03_b": ["echo ok", "echo ok", "echo ok"],
    }, sacct_state="COMPLETED")
    assert r.returncode == 1
    assert "group status: FAILED" in r.stdout
    assert (task_dir / "cmd_0001.fail").read_text().strip() == "3"
    # The failing step names the failing command, with its exit code ...
    failed_step_log = Path(p.jobs["run_02_a"]["log_dir"])
    assert (failed_step_log / "cmd_0001.fail").read_text().strip() == "3"
    # ... and the step after it in that task never ran.
    assert not (Path(p.jobs["run_03_b"]["log_dir"]) / "cmd_0001.done").exists()
