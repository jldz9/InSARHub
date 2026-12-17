"""ISCE2_S1 HPC retry resubmitted every step with default SLURM resources.

Fixed in:   unreleased
Changelog:  "Fixed ISCE2_S1 HPC retry ignoring sbatch_options.json"
Symptom:    `insarhub processor -N ISCE2_S1 -w W --hpc-mode retry` (or Retry in
            the GUI) rebuilt the managers for the failed steps with partition
            "all", 1 CPU, 4G, 4h and no account, whatever sbatch_options.json
            said -- on most clusters an immediate sbatch rejection, otherwise
            jobs starved of the memory/walltime the user had configured.
Root cause: sbatch_options_per_step is deliberately not persisted in
            insarhub_config.json (sbatch_options.json is the source of truth),
            and _load_local_processor -- the reload path behind refresh, retry,
            cancel and watch -- never read the file back. GMTSAR_S1 and
            ISCE3_Burst re-read it themselves at submit time; ISCE2_S1 relies
            on the config, so its retry saw an empty dict.
Found by:   writing the SLURM tier-3 cancel/retry test.
"""

from __future__ import annotations

import json

import _processors

BUG = {
    "id": "isce2-hpc-retry-loses-sbatch-options",
    "fixed_in": "unreleased",
    "area": "processor/hpc",
}

SITE = {"default": {"partition": "compute", "account": "proj01", "mem": "32G"},
        "02": {"time": "1-00:00:00"}}


def _reload(workdir, monkeypatch):
    from insarhub.utils.local_processor_reload import _load_local_processor

    p = _processors.make_isce2(workdir, monkeypatch)    # patches backend lookups
    p.jobs["run_02_unpack_secondary_slc"] = {"status": "FAILED", "slurm_job_ids": ["10"]}
    p.save(silent=True)
    (workdir / "sbatch_options.json").write_text(json.dumps(SITE))
    return _load_local_processor("ISCE2_S1", workdir, workdir / "isce" / "isce_jobs.json",
                                 hpc_mode=True)


def test_reloaded_processor_sees_sbatch_options(tmp_path, monkeypatch):
    p = _reload(tmp_path / "wd", monkeypatch)
    assert p.config.sbatch_options_per_step == SITE
    opts = p._sbatch_opts_for_step("run_02_unpack_secondary_slc")
    assert opts["partition"] == "compute"
    assert opts["account"] == "proj01"
    assert opts["time"] == "1-00:00:00"


def test_reload_never_creates_the_file(tmp_path, monkeypatch):
    from insarhub.utils.local_processor_reload import _load_local_processor

    wd = tmp_path / "wd"
    p = _processors.make_isce2(wd, monkeypatch)
    p.jobs["run_01_x"] = {"status": "PENDING"}
    p.save(silent=True)
    _load_local_processor("ISCE2_S1", wd, wd / "isce" / "isce_jobs.json")
    assert not (wd / "sbatch_options.json").exists()
