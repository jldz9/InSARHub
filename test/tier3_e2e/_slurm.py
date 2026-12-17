"""Driving the local processors on a real SLURM cluster, for tier 3.

The local-mode tier 3 tests never touch ``--hpc-mode``: no sbatch scripts, no
managers, no chains, no cancel. That is exactly the code a cluster runs, so
this module drives the same CLI commands a user types on a login node --

    insarhub processor -N X -w W --hpc-mode submit
    insarhub processor -N X -w W --hpc-mode cancel / retry
    insarhub analyzer  -N Y -w W --hpc-mode run

-- and waits on SLURM itself, not on ``watch``: ``watch`` loops for ISCE2 and
GMTSAR but returns after one refresh for ISCE3, and ISCE3 additionally defers
stages whose inputs do not exist yet, which then need a second submit.

Site settings come from the environment, so nothing cluster-specific is
committed:

    INSARHUB_SLURM_PARTITION          partition for every job (required by most sites)
    INSARHUB_SLURM_ACCOUNT            --account, if your site needs one
    INSARHUB_SLURM_QOS                --qos, if your site needs one
    INSARHUB_SLURM_MANAGER_PARTITION  long-walltime partition for managers
                                      (defaults to INSARHUB_SLURM_PARTITION)
    INSARHUB_SLURM_OPTIONS            JSON merged into every stage, e.g.
                                      '{"time": "04:00:00", "mem": "32G"}'
    INSARHUB_SLURM_WORKERS            --worker, concurrent child jobs (default 4)
    INSARHUB_SLURM_TIMEOUT            seconds per processor/analyzer run (default 21600)
    INSARHUB_SLURM_POLL               seconds between status polls (default 60)
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import _harness
from _harness import run_cli

TERMINAL = {"SUCCEEDED", "FAILED"}

# Entries of sbatch_options.json that are documentation, not job settings.
_META_PREFIX = "_"

# Step keys an analyzer adds on first --hpc-mode run (mintpy_base: "17" on an
# ISCE2/HyP3 workdir, "sbas" on GMTSAR; dolphin_base: "sbas"). Created up front
# so they inherit the site partition instead of a template's "all".
_ANALYZER_KEYS = ("17", "sbas")


# ── cluster + site configuration ─────────────────────────────────────────────

def missing_slurm_tools() -> list[str]:
    return [t for t in ("sbatch", "squeue", "sacct", "scancel") if shutil.which(t) is None]


def workers() -> int:
    return int(os.environ.get("INSARHUB_SLURM_WORKERS", "4"))


def timeout() -> int:
    return int(os.environ.get("INSARHUB_SLURM_TIMEOUT", "21600"))


def poll_interval() -> int:
    return int(os.environ.get("INSARHUB_SLURM_POLL", "60"))


def apply_site_options(workdir: Path) -> dict:
    """Point every job in sbatch_options.json at this site's partition/account.

    Every entry is patched, not just ``default``: processor templates give
    stages and managers their own ``partition`` (often ``"all"``), which would
    otherwise override the site default.
    """
    path = Path(workdir) / "sbatch_options.json"
    opts = json.loads(path.read_text())
    for key in _ANALYZER_KEYS:
        opts.setdefault(key, {})

    partition = os.environ.get("INSARHUB_SLURM_PARTITION")
    manager_partition = os.environ.get("INSARHUB_SLURM_MANAGER_PARTITION") or partition
    site = {k: v for k, v in (("account", os.environ.get("INSARHUB_SLURM_ACCOUNT")),
                              ("qos", os.environ.get("INSARHUB_SLURM_QOS"))) if v}
    extra = json.loads(os.environ.get("INSARHUB_SLURM_OPTIONS") or "{}")

    for key, entry in opts.items():
        if key.startswith(_META_PREFIX) or not isinstance(entry, dict):
            continue
        if key == "manager":
            if manager_partition:
                entry["partition"] = manager_partition
            continue
        if partition:
            entry["partition"] = partition
        entry.update(site)
        if key == "default":
            entry.update(extra)
        else:
            # A stage's own time/mem would override the site override above.
            for k in extra:
                entry.pop(k, None)
    path.write_text(json.dumps(opts, indent=2))
    return opts


# ── what is running ──────────────────────────────────────────────────────────

def live_jobs(workdir: Path) -> dict[str, str]:
    """``{job_id: job_name}`` for this user's queued/running jobs submitted from *workdir*.

    Every job of a run -- first manager, chained managers, children -- is
    submitted with the stack folder as its working directory (the CLI is run
    there, and each manager inherits it), so squeue's %Z isolates one run from
    anything else the user has queued.
    """
    r = subprocess.run(["squeue", "--me", "-h", "-o", "%i|%j|%Z"],
                       capture_output=True, text=True, timeout=60)
    root = str(Path(workdir).resolve())
    out = {}
    for line in r.stdout.splitlines():
        parts = line.strip().split("|", 2)
        if len(parts) == 3 and str(Path(parts[2]).resolve()).startswith(root):
            out[parts[0]] = parts[1]
    return out


def sacct_state(job_id: str) -> str:
    r = subprocess.run(["sacct", "-j", job_id, "-X", "-n", "-P", "-o", "State"],
                       capture_output=True, text=True, timeout=60)
    lines = [l.strip() for l in r.stdout.splitlines() if l.strip()]
    return lines[0].split()[0] if lines else "UNKNOWN"


def processor_statuses(processor: str, workdir: Path) -> dict[str, str]:
    """Statuses as an ``--hpc-mode refresh`` sees them (live SLURM state included)."""
    return _harness.processor_statuses(processor, workdir, hpc_mode=True)


def tail_logs(workdir: Path, n_files: int = 6, n_lines: int = 40) -> str:
    """The newest SLURM/manager logs, for a failure message you can act on."""
    logs = [p for p in Path(workdir).rglob("*") if p.is_file() and p.suffix in (".out", ".err", ".log")
            and ("slurm" in p.name or "manager" in p.name or p.name == "executor.log")]
    logs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    chunks = []
    for p in logs[:n_files]:
        text = p.read_text(errors="replace").splitlines()[-n_lines:]
        chunks.append(f"--- {p} ---\n" + "\n".join(text))
    return "\n".join(chunks) or "(no SLURM logs found)"


# ── driving a processor ──────────────────────────────────────────────────────

def _cli(*argv, workdir, timeout=3600):
    return run_cli(*argv, workdir=Path(workdir), timeout=timeout)


def bootstrap_sbatch_options(processor: str, workdir: Path, extra=()) -> dict:
    """First ``--hpc-mode submit`` writes sbatch_options.json and stops for review.

    That stop is part of the user-facing flow, so it is exercised rather than
    side-stepped: it must exit 0 having submitted nothing.
    """
    path = Path(workdir) / "sbatch_options.json"
    if not path.exists():
        _cli("processor", "-N", processor, "-w", str(workdir), "--hpc-mode", "submit",
             *extra, workdir=workdir, timeout=900)
        assert path.exists(), "first --hpc-mode submit did not write sbatch_options.json"
        assert not live_jobs(workdir), "the bootstrap submit must not queue anything"
    return apply_site_options(workdir)


def submit(processor: str, workdir: Path, *, steps=(), extra=()) -> subprocess.CompletedProcess:
    argv = ["processor", "-N", processor, "-w", str(workdir), "--hpc-mode", "submit",
            "--worker", str(workers()), *extra]
    if steps:
        argv += ["--step", *steps]
    return _cli(*argv, workdir=workdir, timeout=3600)


def wait_for_processor(processor: str, workdir: Path, *, deadline: float,
                       resubmit_deferred: bool = False, extra=()) -> dict[str, str]:
    """Poll until every step/stage/pair has SUCCEEDED; raise on FAILED.

    "Nothing pending in SLURM" is only trusted after two consecutive polls --
    at a chain handover the finishing manager is gone a moment before the next
    one is queued. When the queue is idle and stages are still PENDING:

    * ISCE3 (resubmit_deferred): those stages were deferred because their
      inputs did not exist at submit time; submit them now.
    * anyone else: the chain stopped without failing anything -- a bug.
    """
    idle_polls = 0
    rounds = 0
    while True:
        statuses = processor_statuses(processor, workdir)
        failed = sorted(k for k, s in statuses.items() if s == "FAILED")
        if failed:
            raise AssertionError(
                f"{processor}: FAILED {failed}\nstatuses: {statuses}\n{tail_logs(workdir)}")
        if statuses and all(s == "SUCCEEDED" for s in statuses.values()):
            assert not live_jobs(workdir), "all SUCCEEDED but jobs are still queued"
            return statuses

        live = live_jobs(workdir)
        idle_polls = 0 if live else idle_polls + 1
        if idle_polls >= 2:
            pending = [k for k, s in statuses.items() if s not in TERMINAL]
            if resubmit_deferred and pending and rounds < 8:
                rounds += 1
                print(f"[slurm-e2e] {processor}: submitting deferred stage(s) {pending}")
                submit(processor, workdir, steps=pending, extra=extra)
                idle_polls = 0
            else:
                raise AssertionError(
                    f"{processor}: SLURM queue is empty but {pending} never finished\n"
                    f"statuses: {statuses}\n{tail_logs(workdir)}")
        if time.monotonic() > deadline:
            raise TimeoutError(
                f"{processor}: not finished after {timeout()}s\nstatuses: {statuses}\n"
                f"live: {live}\n{tail_logs(workdir)}")
        time.sleep(poll_interval())


def run_processor(processor: str, workdir: Path, *, extra=(), resubmit_deferred=False,
                  dry_run_check=None) -> dict[str, str]:
    """bootstrap -> (optional dry run) -> submit -> wait. Returns final statuses."""
    bootstrap_sbatch_options(processor, workdir, extra)
    if dry_run_check is not None:
        out = _cli("processor", "-N", processor, "-w", str(workdir), "--hpc-mode", "submit",
                   "--dry-run", "--worker", str(workers()), *extra, workdir=workdir).stdout
        dry_run_check(out)
        assert not live_jobs(workdir), "--dry-run queued jobs"
    submit(processor, workdir, extra=extra)
    return wait_for_processor(processor, workdir, deadline=time.monotonic() + timeout(),
                              resubmit_deferred=resubmit_deferred, extra=extra)


# ── driving an analyzer ──────────────────────────────────────────────────────

def run_analyzer(analyzer: str, workdir: Path) -> str:
    """``--hpc-mode run`` submits ONE sbatch job and records it in ``*_job.json``."""
    apply_site_options(workdir)
    before = {p: p.stat().st_mtime for p in Path(workdir).rglob("*_job.json")}
    _cli("analyzer", "-N", analyzer, "-w", str(workdir), "--hpc-mode", "run",
         workdir=workdir, timeout=1800)
    records = [p for p in Path(workdir).rglob("*_job.json")
               if p not in before or p.stat().st_mtime > before[p]]
    assert records, f"{analyzer} --hpc-mode run wrote no *_job.json"
    record = json.loads(max(records, key=lambda p: p.stat().st_mtime).read_text())
    job_id = str(record["job_id"])
    wait_slurm_job(job_id, workdir, analyzer, log=record.get("log"))
    return job_id


def wait_slurm_job(job_id: str, workdir: Path, label: str, log: str | None = None) -> None:
    """Block until *job_id* leaves the queue; it must end COMPLETED."""
    deadline = time.monotonic() + timeout()
    while _queued(job_id):
        if time.monotonic() > deadline:
            raise TimeoutError(f"{label} job {job_id} still queued after {timeout()}s")
        time.sleep(poll_interval())
    state = sacct_state(job_id)
    log_text = (Path(log).read_text(errors="replace")[-4000:]
                if log and Path(log).exists() else "(no log)")
    assert state == "COMPLETED", (
        f"{label} job {job_id} ended {state}\n{tail_logs(workdir)}\n--- {log} ---\n{log_text}")


def _queued(job_id: str) -> bool:
    r = subprocess.run(["squeue", "-h", "-j", job_id], capture_output=True, text=True)
    return bool(r.stdout.strip())


# ── cancel ───────────────────────────────────────────────────────────────────

def wait_until_children_run(workdir: Path, minimum: int = 1, limit: int = 3600) -> dict:
    """Block until a manager has started submitting children -- the moment a
    cancel is most likely to orphan one."""
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        live = live_jobs(workdir)
        children = {j: n for j, n in live.items() if not n.endswith("_mgr")}
        if len(children) >= minimum:
            return live
        time.sleep(15)
    raise TimeoutError(f"no child jobs appeared under {workdir} within {limit}s")


def cancel_and_confirm_empty(processor: str, workdir: Path, settle: int = 120) -> None:
    _cli("processor", "-N", processor, "-w", str(workdir), "--hpc-mode", "cancel",
         workdir=workdir, timeout=600)
    deadline = time.monotonic() + settle
    while time.monotonic() < deadline:
        if not live_jobs(workdir):
            return
        time.sleep(10)
    raise AssertionError(f"jobs survived cancel: {live_jobs(workdir)}")
