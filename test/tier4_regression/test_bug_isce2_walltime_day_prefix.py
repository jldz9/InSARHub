"""ISCE2 HPC mis-read SLURM walltimes that carry a day prefix.

Fixed in:   unreleased
Changelog:  "Fixed ISCE2_S1 mis-reading day-prefixed SLURM walltimes"
Symptom:    `--hpc-mode --dry-run` flagged every step whose sbatch_options.json
            time was `1-00:00:00` (or any `D-...`) with "time=0? / time
            invalid", and left it out of the estimated total. A group of
            steps sharing one task script with times like `2-12` (2 days
            12 hours, valid SLURM) was submitted with a walltime about two
            days too short, so the cluster killed it partway through.
Root cause: ISCE2_Base carried two private walltime parsers besides the
            correct one in slurm_manager. `_parse_time_secs` (dry run) knew no
            day prefix, so int("1-00") raised and it returned 0;
            `_parse_time_s` (group merge) read the bare number after `D-` as
            minutes, but SLURM reads it as hours once a day prefix is present.
            Both were replaced by slurm_manager.walltime_seconds.
"""

from __future__ import annotations

import pytest

import _processors

BUG = {
    "id": "isce2-walltime-day-prefix",
    "fixed_in": "unreleased",
    "area": "processor/hpc",
}


@pytest.mark.parametrize("text, seconds", [
    ("1-00:00:00", 86400),
    ("2-12", 2 * 86400 + 12 * 3600),        # days-hours
    ("2-12:30", 2 * 86400 + 12 * 3600 + 30 * 60),
    ("90", 90 * 60),                        # bare number = minutes
    ("30:00", 30 * 60),                     # MM:SS
    ("04:00:00", 4 * 3600),
    ("UNLIMITED", None),
    ("garbage", None),
])
def test_walltime_seconds(text, seconds):
    from insarhub.utils.slurm_manager import walltime_seconds
    assert walltime_seconds(text) == seconds


def test_group_walltime_honours_days_hours(tmp_path, monkeypatch):
    p = _processors.make_isce2(tmp_path / "wd", monkeypatch)
    merged = p._merge_group_cfg([{"time": "2-12"}, {"time": "02:00:00"}])
    assert merged["time"] == "2-14:00:00"


def test_group_walltime_unparseable_counts_as_default(tmp_path, monkeypatch):
    p = _processors.make_isce2(tmp_path / "wd", monkeypatch)
    merged = p._merge_group_cfg([{"time": "soon"}, {"time": "01:00:00"}])
    assert merged["time"] == "03:00:00"


def test_dry_run_accepts_day_walltime(tmp_path, monkeypatch, capsys):
    p = _processors.make_isce2(tmp_path / "wd", monkeypatch, sbatch_options_per_step={
        "default": {"time": "1-00:00:00", "cpus_per_task": 2, "mem": "8G"}})
    run_file = p._run_files_dir / "run_01_unpack_topo_reference"
    run_file.parent.mkdir(parents=True, exist_ok=True)
    run_file.write_text("SentinelWrapper.py -c cfg_0\n")
    p.jobs["run_01_unpack_topo_reference"] = {"script": str(run_file)}
    monkeypatch.setattr(p, "_dry_run_path_checks", lambda: True)

    p._hpc_dry_run_summary(["run_01_unpack_topo_reference"])
    out = capsys.readouterr().out
    assert "time invalid" not in out
    assert "Estimated wall time ≈ 1-00:00:00" in out
