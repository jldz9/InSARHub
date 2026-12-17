"""The GUI ran dolphin time-series analysis locally even in HPC mode.

Fixed in:   unreleased
Changelog:  "Fixed GUI dolphin analysis ignoring hpc_mode"
Symptom:    With hpc_mode on, "Run analysis" in the GUI for ISCE3_Dolphin_S1_PL
            or ISCE3_Dolphin_NISAR_PL ran the whole inversion inside the web
            server process -- on a login node, if that is where the GUI ran --
            instead of submitting one SLURM job. The CLI submitted it.
Root cause: routes/analyzer.py returned through the "self-contained analyzer"
            branch (analyzer.run()) before reaching the hpc_mode check, so only
            the MintPy analyzers ever got to submit_hpc().
"""

from __future__ import annotations

BUG = {
    "id": "gui-dolphin-hpc-ran-locally",
    "fixed_in": "unreleased",
    "area": "app/analyzer",
}


def test_dolphin_analysis_is_submitted_to_slurm(api_client, tmp_path, monkeypatch):
    from insarhub.analyzer.isce3_dolphin_s1_pl import ISCE3_Dolphin_S1_PL
    from insarhub.utils.config_io import write_insarhub_config

    folder = tmp_path / "stack"
    folder.mkdir()
    write_insarhub_config(folder, {"analyzer": {"type": "ISCE3_Dolphin_S1_PL",
                                                "config": {"hpc_mode": True}}})
    monkeypatch.setattr(ISCE3_Dolphin_S1_PL, "submit_hpc", lambda self, steps=None: "4242")

    def ran_here(self, *a, **kw):
        raise AssertionError("analysis ran inside the web server, not on SLURM")

    monkeypatch.setattr(ISCE3_Dolphin_S1_PL, "run", ran_here)

    started = api_client.post("/api/folder-run-analyzer", json={
        "folder_path": str(folder), "analyzer_type": "ISCE3_Dolphin_S1_PL", "steps": []})
    assert started.status_code == 200, started.text
    job = api_client.get(f"/api/jobs/{started.json()['job_id']}").json()
    assert job["status"] == "done", job
    assert "HPC job submitted: 4242" in job["message"]
