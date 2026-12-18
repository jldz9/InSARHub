"""hyp3_s1_batch_check() aborted with "No job found" on every folder dis_scan() had submitted from.

Fixed in:   unreleased
Symptom:    Checking a dis_scan() output tree with hyp3_s1_batch_check() died
            with ``ValueError: No job found in .../insarhub_config.json`` before
            refreshing anything, and wrote an insarhub_config.json into
            whatever directory the caller ran it from.
Root cause: It loaded every ``*.json`` under the root as a HyP3 job file. Every
            folder a Hyp3 processor was built in also holds the
            insarhub_config.json workflow marker, which has no ``job_ids``, so
            Hyp3Base raised. And it built each processor without ``workdir``,
            so workdir defaulted to the cwd: the marker was written there, and
            a saved out_dir outside the cwd was discarded. The fix only loads
            files with ``job_ids`` and builds each processor with
            ``workdir=<job file's folder>``.
"""
from __future__ import annotations

import json

BUG = {
    "id": "batch-check-loaded-config-marker-as-job-file",
    "fixed_in": "unreleased",
    "area": "utils/batch",
}


class _FakeHyP3Client:
    def costs(self):
        return {"INSAR_GAMMA": {"cost_table": {"20x4": 10}}}


def test_batch_check_refreshes_the_job_file_and_skips_the_marker(monkeypatch, tmp_path):
    from insarhub.processor.hyp3_base import Hyp3Base
    from insarhub.utils import batch

    stack = tmp_path / "root" / "p"
    (stack / "hyp3").mkdir(parents=True)
    (stack / "quicklook_hyp3_x.json").write_text(json.dumps(
        {"job_ids": {"u": ["j1"]}, "out_dir": (stack / "hyp3").as_posix()}))
    (stack / "insarhub_config.json").write_text(json.dumps(
        {"processor": {"type": "Hyp3_S1"}, "downloader": {"type": "S1_SLC"}}))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    refreshed: list = []

    def fake_authorize(self, pool=None):
        self.client = _FakeHyP3Client()

    def fake_refresh(self):
        refreshed.append((self.config.workdir, dict(self.job_ids)))
        return {}

    monkeypatch.setattr(Hyp3Base, "_hyp3_authorize", fake_authorize)
    monkeypatch.setattr(Hyp3Base, "refresh", fake_refresh)

    batch.hyp3_s1_batch_check(str(tmp_path / "root"))

    assert len(refreshed) == 1, refreshed
    workdir, job_ids = refreshed[0]
    assert str(workdir) == str(stack)
    assert job_ids == {"u": ["j1"]}
    assert not (elsewhere / "insarhub_config.json").exists()
    assert list(elsewhere.iterdir()) == []
