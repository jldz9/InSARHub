"""ISCE3_Burst's QOS clamp on --worker never reached the submitted managers.

Fixed in:   unreleased
Changelog:  "Fixed ISCE3_Burst/ISCE3_NISAR HPC submissions ignoring the QOS clamp"
Symptom:    On a partition whose QOS caps submitted jobs per user, submit
            printed "--worker 12 exceeds what partition ... allows ... Reducing
            to N", yet every manager still ran 12 children at once. sbatch then
            refused the first child past the cap, and the stage was abandoned
            partway through -- exactly what the clamp exists to prevent.
Root cause: _submit_hpc built every manager script (which bakes
            MAX_CONCURRENT into its text) BEFORE querying the QOS limit and
            lowering max_concurrent; the lowered value only reached the
            printed plan. The clamp now runs before any script is built.
"""

from __future__ import annotations

import re
import subprocess

import _processors

BUG = {
    "id": "isce3-qos-clamp-after-build",
    "fixed_in": "unreleased",
    "area": "processor/hpc",
}


def test_managers_use_the_clamped_window(tmp_path, monkeypatch, capsys):
    from insarhub.utils import slurm_manager
    from insarhub.utils.hpc import load_or_init_sbatch_options

    p = _processors.make_isce3(tmp_path / "wd", hpc_mode=True, max_concurrent_hpc=12)
    monkeypatch.setattr(p, "hpc_phases", lambda stage: [
        ("", [f"run-stage-unit {stage} {i}" for i in range(20)])])
    monkeypatch.setattr(p, "_check_child_interpreter", lambda tag: None)
    monkeypatch.setattr(p, "_check_no_live_jobs", lambda tag, stages, force: None)
    monkeypatch.setattr(p, "_hpc_env_lines", lambda: [])
    monkeypatch.setattr(slurm_manager, "manager_walltime", lambda partition=None: "1-00:00:00")
    # A QOS allowing 6 submitted jobs: 1 for the manager, 1 chain headroom -> 4.
    monkeypatch.setattr(slurm_manager, "qos_max_submit_jobs", lambda part=None: (6, "normal"))
    monkeypatch.setattr(subprocess, "run", lambda cmd, *a, **kw:
                        subprocess.CompletedProcess(cmd, 0, stdout="Submitted batch job 7\n"))
    load_or_init_sbatch_options(p.workdir, default_template=p.SBATCH_DEFAULT_TEMPLATE)

    p._submit_hpc(["static", "ifg"])

    assert "Reducing to 4" in capsys.readouterr().out
    managers = sorted((p.workdir / "hpc").rglob("manager.sbatch"))
    assert len(managers) == 2
    for m in managers:
        assert re.search(r"^MAX_CONCURRENT=4$", m.read_text(), re.M), m
