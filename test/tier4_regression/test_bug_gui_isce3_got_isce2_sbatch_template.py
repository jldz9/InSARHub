"""The GUI gave ISCE3 workdirs ISCE2's sbatch_options.json template.

Fixed in:   unreleased
Changelog:  "Fixed the GUI writing ISCE2's sbatch template into ISCE3 workdirs"
Symptom:    The first GUI HPC submission (or sbatch-options edit) in an
            ISCE3_Burst/ISCE3_NISAR folder created sbatch_options.json with
            ISCE2's "01".."17" steps. None matched a real ISCE3 stage, so every
            stage silently ran on the "default" resources. The CLI got it right.
            The GUI also offered stage-forcing for ISCE2_S1 only.
Root cause: app/routes/processor.py looked behaviour up by processor NAME:
            GMTSAR_S1 had a special case, everything else fell through to
            ISCE2's template, and /api/processor-steps answered only for
            "ISCE2_S1". Both now ask the class (sbatch_template(),
            forceable_steps()), the same calls the CLI makes.
"""

from __future__ import annotations

import json

import pytest

BUG = {
    "id": "gui-isce3-got-isce2-sbatch-template",
    "fixed_in": "unreleased",
    "area": "app/processor",
}


@pytest.mark.parametrize("processor, stage", [("ISCE3_Burst", "cslc"),
                                              ("ISCE3_NISAR", "crop"),
                                              ("GMTSAR_S1", "align")])
def test_fresh_sbatch_options_use_the_processors_template(api_client, tmp_path,
                                                          processor, stage):
    folder = tmp_path / "stack"
    folder.mkdir()
    r = api_client.get("/api/folder-sbatch-options",
                       params={"path": str(folder), "processor": processor})
    assert r.status_code == 200, r.text
    opts = json.loads(r.json()["content"])
    assert "01" not in opts.get("_steps", {}), f"{processor} got ISCE2's numbered steps"
    from insarhub.core.registry import Processor
    assert opts == Processor._registry[processor].sbatch_template()


def test_gui_offers_isce3_stages_for_forcing(api_client):
    from insarhub.processor.isce3_burst import ISCE3_Burst

    steps = api_client.get("/api/processor-steps",
                           params={"processor": "ISCE3_Burst"}).json()["steps"]
    assert steps == list(ISCE3_Burst._IMPLEMENTED)
    assert api_client.get("/api/processor-steps",
                          params={"processor": "GMTSAR_S1"}).json()["steps"] == []
    isce2 = api_client.get("/api/processor-steps",
                           params={"processor": "ISCE2_S1"}).json()["steps"]
    assert isce2[0] == "run_01_unpack_topo_reference" and "run_16_unwrap" in isce2
