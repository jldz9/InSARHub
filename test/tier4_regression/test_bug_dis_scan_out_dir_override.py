"""dis_scan() searched and selected pairs, then crashed at submit: "Invalid override parameters ... 'out_dir'".

Fixed in:   unreleased
Symptom:    With the bbox crash fixed (test_bug_dis_scan_bbox_override.py),
            dis_scan() ran the full ASF search and pair selection and then died
            on the first stack it tried to submit with
                ValueError: Invalid override parameters: Hyp3_S1_Config.__init__()
                            got an unexpected keyword argument 'out_dir'
            so no quick-look job was ever submitted. Its success message also
            named a ``hyp3_long_p<P>f<F>.json`` file that was never written.
Root cause: dis_scan() built each processor with Processor.create(processor,
            out_dir=...). The HyP3 configs have no ``out_dir`` field -- the
            processor root is ``workdir`` and products land under
            Hyp3Paths(workdir).output_dir -- so Registry.create() refused the
            override. The message hardcoded the old file name instead of
            printing what save() returned. The fix passes workdir= and prints
            save()'s path.

HyP3 auth, submission, the search and pair selection are faked; the real
Processor.create(), Hyp3_S1 construction and save() run.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

BUG = {
    "id": "dis-scan-out-dir-override",
    "fixed_in": "unreleased",
    "area": "utils/batch",
}


def _pairs(n: int, path: int) -> list[tuple[str, str]]:
    return [(f"S1A_IW_SLC__1SDV_2020{i:04d}_ref_p{path}", f"S1A_IW_SLC__1SDV_2020{i:04d}_sec_p{path}")
            for i in range(n)]


class _FakeHyP3Client:
    def costs(self):
        return {"INSAR_GAMMA": {"cost_table": {"20x4": 10}}}

    def prepare_insar_job(self, granule1, granule2, name=None, **kwargs):
        return {"job_type": "INSAR_GAMMA", "name": name,
                "job_parameters": {"granules": [granule1, granule2], **kwargs}}


def test_dis_scan_submits_the_stack_with_enough_pairs(monkeypatch, tmp_path, capsys):
    """One stack with 12 pairs is submitted from
    <output_dir>/dis_scan/quicklook_p100f466 and its job file saved there; the
    1-pair stack is skipped; the message names the file actually written."""
    from insarhub.processor.hyp3_base import Hyp3Base
    from insarhub.utils import batch

    submits: list = []

    def fake_authorize(self, pool=None):
        self.client = _FakeHyP3Client()

    def fake_submit_queue(self, job_queue, force=False):
        submits.append(self.config.workdir)
        jobs = [SimpleNamespace(job_id=f"job-{i}", job_parameters=j["job_parameters"])
                for i, j in enumerate(job_queue)]
        return {"u": jobs}

    monkeypatch.setattr(Hyp3Base, "_hyp3_authorize", fake_authorize)
    monkeypatch.setattr(Hyp3Base, "_submit_job_queue", fake_submit_queue)
    monkeypatch.setattr(batch, "select_pairs",
                        lambda *a, **k: ({(100, 466): _pairs(12, 100), (20, 120): _pairs(1, 20)}, {}, {}))
    monkeypatch.setattr(batch.Downloader._registry["S1_SLC"], "search",
                        lambda self, *a, **k: {(100, 466): [], (20, 120): []})
    monkeypatch.setattr(batch.time, "sleep", lambda s: None)

    try:
        batch.dis_scan(output_dir=tmp_path)
    except (ValueError, TypeError) as exc:
        pytest.fail(f"dis_scan() crashed before submitting: {type(exc).__name__}: {exc}")

    stack_dir = tmp_path / "dis_scan" / "quicklook_p100f466"
    assert len(submits) == 1, submits
    assert str(submits[0]) == str(stack_dir), submits
    assert (stack_dir / "quicklook_hyp3_p100f466.json").is_file()
    assert not (tmp_path / "dis_scan" / "quicklook_p20f120").exists()
    out = capsys.readouterr().out
    assert "hyp3_long" not in out, out
    assert str(stack_dir / "quicklook_hyp3_p100f466.json") in out, out
