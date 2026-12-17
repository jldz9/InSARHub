"""Tier 3 (SLURM) -- every local processor's full workflow on a real cluster.

The local-mode tier 3 runs never use ``--hpc-mode``, so the code a cluster
actually runs -- generated sbatch scripts, sliding-window managers, manager
chains, deferred ISCE3 stages, analyzer jobs, cancel and retry -- had no
real-data coverage at all. Each test here runs the same minimal Parowan stack
as the other tier 3 tests (see _harness.py), entirely through the CLI a user
types on a login node:

    download (login node, needs network)
      -> processor --hpc-mode submit   (bootstrap writes sbatch_options.json)
      -> processor --hpc-mode submit   (real; polled until every stage SUCCEEDED)
      -> analyzer  --hpc-mode run      (one sbatch job; must end COMPLETED)

Run on a cluster login node, from an environment that also exists on the
compute nodes (child jobs re-enter through this interpreter), with the work
directory on a filesystem the compute nodes share:

    INSARHUB_E2E_DIR=/shared/scratch/$USER/insarhub-e2e \\
    INSARHUB_SLURM_PARTITION=compute INSARHUB_SLURM_ACCOUNT=myproj \\
        pytest -m "e2e and slurm" -v                 # everything (many hours)
        pytest -m "e2e and slurm" -k isce2 -v        # one processor

Site settings and limits are documented in _slurm.py. HyP3 is not here: it
processes in ASF's cloud and has no --hpc-mode.
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path

import pytest

import _backends
import _gui
import _slurm
from _harness import assert_produced, assert_workflow_recorded, stack_for
from test_e2e_cli import download, stack_dir

pytestmark = [pytest.mark.e2e, pytest.mark.slurm,
              pytest.mark.needs_network, pytest.mark.needs_creds]


# ── fixtures ─────────────────────────────────────────────────────────────────

@pytest.fixture(scope="session")
def slurm_cluster():
    """Skip -- loudly and specifically -- unless this is a usable login node."""
    missing = _slurm.missing_slurm_tools()
    if missing:
        pytest.skip(f"not a SLURM login node: {', '.join(missing)} not on PATH")
    if not os.environ.get("INSARHUB_E2E_DIR"):
        pytest.skip("set INSARHUB_E2E_DIR to a directory on a filesystem the compute "
                    "nodes share -- the default temp dir is local to this node")


@pytest.fixture
def slurm_stack(slurm_cluster, require_workflow, workflow_dir, slc_cache):
    """Download one workflow's minimal stack into its own SLURM workdir.

    Sentinel-1 SLC scenes are linked from the shared cache first, so the three
    S1_SLC workflows here (and the local tier 3 runs) download them once: the
    downloader skips any file already present at full size.
    """

    def _make(workflow: str, label: str | None = None) -> Path:
        require_workflow(workflow)
        spec, stack = _backends.WORKFLOWS[workflow], stack_for(workflow)
        root = workflow_dir(f"slurm_{label or workflow}")
        if spec["downloader"] == "S1_SLC" and stack.frame is not None:
            cache = slc_cache(spec, stack)
            _link_into(cache, root / f"p{stack.rel_orbit}_f{stack.frame}" / "slc")
            download(workflow, spec, stack, root)
            _link_into(root / f"p{stack.rel_orbit}_f{stack.frame}" / "slc", cache)
        else:
            download(workflow, spec, stack, root)
        return stack_dir(root, stack)

    return _make


def _link_into(src: Path, dest: Path) -> None:
    """Symlink every scene/orbit in *src* into *dest* that *dest* lacks."""
    if not src.is_dir():
        return
    dest.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        if item.suffix.lower() in (".zip", ".safe", ".eof"):
            target = dest / item.name
            if not target.exists() and not target.is_symlink():
                target.symlink_to(item.resolve())


def _spec(workflow):
    return _backends.WORKFLOWS[workflow]


# ── ISCE2_S1 ─────────────────────────────────────────────────────────────────

def _dry_run_reads_walltimes(out: str) -> None:
    # Regression: day-prefixed walltimes ("1-00:00:00") were reported invalid.
    assert "time invalid" not in out, out
    assert "Estimated wall time" in out, out


@pytest.mark.needs_isce2
@pytest.mark.needs_mintpy
def test_isce2_full_workflow_on_slurm(slurm_stack):
    spec = _spec("isce2_s1")
    sdir = slurm_stack("isce2_s1")

    statuses = _slurm.run_processor(spec["processor"], sdir,
                                    dry_run_check=_dry_run_reads_walltimes)
    assert statuses, "no steps were recorded"

    # Every manager -- single-step and step-group -- goes through the shared
    # sliding-window builder now, so none may carry the old "_grp" name.
    managers = sorted(sdir.rglob("manager.sbatch"))
    assert managers, "HPC submit generated no manager scripts"
    for m in managers:
        name = re.search(r"--job-name=(\S+)", m.read_text()).group(1)
        assert name.endswith("_mgr"), f"{m}: job-name {name}"

    _slurm.run_analyzer(spec["analyzer"], sdir)
    assert_workflow_recorded(sdir, processor=spec["processor"], analyzer=spec["analyzer"])
    assert_produced(sdir, "filt*.unw*", minimum=2)
    assert_produced(sdir, "*timeseries*.h5")


@pytest.mark.needs_isce2
def test_isce2_cancel_then_retry_on_slurm(slurm_stack):
    """Cancel mid-run must leave nothing queued; retry must then finish the run.

    Cancelled while a manager is actively submitting children: the window in
    which the old cancel (children first, from one up-front read) orphaned jobs.
    Retry then has to rebuild the managers with the SITE's resources -- it used
    to fall back to partition "all" because the reload never read
    sbatch_options.json.
    """
    spec = _spec("isce2_s1")
    sdir = slurm_stack("isce2_s1", label="isce2_s1_cancel")
    proc = spec["processor"]

    _slurm.bootstrap_sbatch_options(proc, sdir)
    _slurm.submit(proc, sdir)
    _slurm.wait_until_children_run(sdir)
    _slurm.cancel_and_confirm_empty(proc, sdir)
    statuses = _slurm.processor_statuses(proc, sdir)
    assert "FAILED" in statuses.values(), f"cancel marked nothing FAILED: {statuses}"

    _slurm._cli("processor", "-N", proc, "-w", str(sdir), "--hpc-mode", "retry",
                workdir=sdir, timeout=3600)
    partition = os.environ.get("INSARHUB_SLURM_PARTITION")
    if partition:
        for m in sdir.rglob("*.sbatch"):
            header = m.read_text()
            if "--partition=" in header and "manager" not in m.name:
                assert f"--partition={partition}" in header, f"{m} lost the site partition"
    _slurm.wait_for_processor(proc, sdir, deadline=time.monotonic() + _slurm.timeout())


# ── GMTSAR_S1 ────────────────────────────────────────────────────────────────

@pytest.mark.needs_gmtsar
@pytest.mark.needs_mintpy
def test_gmtsar_pairs_full_workflow_on_slurm(slurm_stack):
    """Pair mode: one manager fanning every pair out as its own child job."""
    spec = _spec("gmtsar_s1")
    sdir = slurm_stack("gmtsar_s1", label="gmtsar_s1_pairs")

    _slurm.run_processor(spec["processor"], sdir)
    _slurm.run_analyzer(spec["analyzer"], sdir)
    assert_workflow_recorded(sdir, processor=spec["processor"], analyzer=spec["analyzer"])


@pytest.mark.needs_gmtsar
@pytest.mark.needs_mintpy
def test_gmtsar_stack_full_workflow_on_slurm(slurm_stack):
    """Stack mode: one chained manager per stage (align -> topo -> intf -> merge)."""
    spec = _spec("gmtsar_s1")
    sdir = slurm_stack("gmtsar_s1", label="gmtsar_s1_stack")

    _slurm.run_processor(spec["processor"], sdir, extra=("--stack-mode",))
    _slurm.run_analyzer(spec["analyzer"], sdir)
    assert_workflow_recorded(sdir, processor=spec["processor"], analyzer=spec["analyzer"])
    assert_produced(sdir, "*timeseries*.h5")


@pytest.mark.needs_gmtsar
def test_gmtsar_stack_cancel_on_slurm(slurm_stack):
    spec = _spec("gmtsar_s1")
    sdir = slurm_stack("gmtsar_s1", label="gmtsar_s1_stack_cancel")
    proc = spec["processor"]

    _slurm.bootstrap_sbatch_options(proc, sdir, extra=("--stack-mode",))
    _slurm.submit(proc, sdir, extra=("--stack-mode",))
    _slurm.wait_until_children_run(sdir)
    _slurm.cancel_and_confirm_empty(proc, sdir)


# ── ISCE3_Burst / ISCE3_NISAR ────────────────────────────────────────────────

@pytest.mark.needs_isce3
def test_isce3_burst_full_workflow_on_slurm(slurm_stack):
    """Stages whose inputs do not exist yet are deferred and submitted again."""
    spec = _spec("isce3_burst")
    sdir = slurm_stack("isce3_burst")

    _slurm.run_processor(spec["processor"], sdir, resubmit_deferred=True)
    _check_qos_window(sdir)
    _slurm.run_analyzer(spec["analyzer"], sdir)
    assert_workflow_recorded(sdir, processor=spec["processor"], analyzer=spec["analyzer"])


@pytest.mark.needs_isce3
def test_isce3_nisar_full_workflow_on_slurm(slurm_stack):
    spec = _spec("isce3_nisar")
    sdir = slurm_stack("isce3_nisar")

    _slurm.run_processor(spec["processor"], sdir, resubmit_deferred=True)
    _check_qos_window(sdir)
    _slurm.run_analyzer(spec["analyzer"], sdir)
    assert_workflow_recorded(sdir, processor=spec["processor"], analyzer=spec["analyzer"])


@pytest.mark.needs_isce3
def test_isce3_burst_cancel_on_slurm(slurm_stack):
    spec = _spec("isce3_burst")
    sdir = slurm_stack("isce3_burst", label="isce3_burst_cancel")
    proc = spec["processor"]

    _slurm.bootstrap_sbatch_options(proc, sdir)
    _slurm.submit(proc, sdir)
    _slurm.wait_until_children_run(sdir)
    _slurm.cancel_and_confirm_empty(proc, sdir)


def _check_qos_window(sdir: Path) -> None:
    """Managers must carry the window the QOS allows, not the raw --worker.

    Only checkable where the partition has a submit cap; elsewhere the window
    is simply --worker.
    """
    from insarhub.utils.slurm_manager import qos_max_submit_jobs

    limit, _qos = qos_max_submit_jobs(os.environ.get("INSARHUB_SLURM_PARTITION"))
    expected = _slurm.workers() if limit is None else min(_slurm.workers(), max(1, limit - 2))
    for m in sdir.rglob("manager.sbatch"):
        window = int(re.search(r"^MAX_CONCURRENT=(\d+)$", m.read_text(), re.M).group(1))
        assert window <= expected, f"{m}: MAX_CONCURRENT={window}, QOS allows {expected}"


# ── the same workflows driven through the GUI ────────────────────────────────

GUI_SLURM = [
    pytest.param("isce2_s1", {}, id="isce2_s1",
                 marks=[pytest.mark.needs_isce2, pytest.mark.needs_mintpy]),
    pytest.param("gmtsar_s1", {}, id="gmtsar_s1_pairs",
                 marks=[pytest.mark.needs_gmtsar, pytest.mark.needs_mintpy]),
    pytest.param("gmtsar_s1", {"stack_mode": True}, id="gmtsar_s1_stack",
                 marks=[pytest.mark.needs_gmtsar, pytest.mark.needs_mintpy]),
    pytest.param("isce3_burst", {}, id="isce3_burst", marks=pytest.mark.needs_isce3),
    pytest.param("isce3_nisar", {}, id="isce3_nisar", marks=pytest.mark.needs_isce3),
]


@pytest.mark.parametrize("workflow, extra", GUI_SLURM)
def test_full_workflow_on_slurm_via_gui(workflow, extra, request, slurm_cluster,
                                        require_workflow, workflow_dir, live_api,
                                        monkeypatch):
    """hpc_mode through the browser's routes: the GUI's first submit stops to
    have sbatch_options.json reviewed, then the processor runs as SLURM
    managers and the analysis as one SLURM job.

    Run from inside the stack folder: the GUI calls sbatch from its own working
    directory, which is how _slurm.live_jobs tells this run's jobs apart.
    """
    require_workflow(workflow)
    spec = _spec(workflow)
    proc = spec["processor"]
    folder = _gui.add_job(live_api, workflow,
                          workflow_dir(f"slurm_gui_{request.node.callspec.id}"))
    monkeypatch.chdir(folder)

    _gui.download(live_api, workflow, folder)
    cfg = {"hpc_mode": True, "max_concurrent_hpc": _slurm.workers(), **extra}
    _gui.submit(live_api, proc, folder, cfg, on_bootstrap=_slurm.apply_site_options)

    deferred = proc.startswith("ISCE3")
    _gui.wait_local(live_api, proc, folder, timeout=_slurm.timeout(), hpc=True,
                    poll=_slurm.poll_interval(), live_jobs=_slurm.live_jobs,
                    resubmit=(lambda: _gui.submit(live_api, proc, folder, cfg))
                    if deferred else None)

    _slurm.apply_site_options(folder)
    job = _gui.analyze(live_api, spec["analyzer"], folder, config={"hpc_mode": True})
    m = re.search(r"HPC job submitted: (\d+)", str(job.get("message")))
    assert m, f"the GUI ran the analysis instead of submitting it: {job.get('message')}"
    _slurm.wait_slurm_job(m.group(1), folder, spec["analyzer"])
    assert_workflow_recorded(folder, processor=proc, analyzer=spec["analyzer"])
