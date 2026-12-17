"""Driving a full workflow through the GUI's HTTP API, the way the frontend does.

The sequence is the browser's, route for route (ScenePanel.tsx, NetworkEditor.tsx,
JobQueueDrawer.tsx):

    /api/add-job                 create the p<path>_f<frame> (or burst) folder
    /api/folder-select-pairs     pair-based processors only
    /api/folder-download         scenes into <folder>/slc
    /api/folder-download-orbit   Sentinel-1 only
    /api/folder-process          submit (local, or hpc_mode=True for SLURM)
    poll                         /api/folder-hyp3-action or /api/folder-local-action
    /api/folder-init-analyzer -> /api/analyzer-steps -> /api/folder-run-analyzer

Every long operation returns a job id the frontend polls on /api/jobs/{id}. For
/api/folder-process that job only means "submitted"; the processing itself is
followed through the processor's own refresh.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

import _backends
from _harness import processor_statuses, stack_for

JOB_POLL = 10


class GuiError(AssertionError):
    pass


def post(client, path: str, payload: dict, params: dict | None = None) -> dict:
    r = client.post(path, json=payload, params=params)
    if r.status_code >= 400:
        raise GuiError(f"POST {path} -> {r.status_code}: {r.text[:800]}")
    return r.json()


def get(client, path: str, **params) -> dict:
    r = client.get(path, params=params)
    if r.status_code >= 400:
        raise GuiError(f"GET {path} -> {r.status_code}: {r.text[:800]}")
    return r.json()


def wait_job(client, started: dict, timeout: int, what: str, allow_error: bool = False) -> dict:
    """Poll /api/jobs/{id} like the frontend; return the final job state."""
    job_id = started.get("job_id")
    if not job_id:
        return started
    deadline = time.monotonic() + timeout
    while True:
        job = get(client, f"/api/jobs/{job_id}")
        status = str(job.get("status", "")).lower()
        if status == "done":
            return job
        if status == "error":
            if allow_error:
                return job
            raise GuiError(f"{what} failed: {job.get('message')}")
        if time.monotonic() > deadline:
            raise TimeoutError(f"{what} still {status} after {timeout}s: {job.get('message')}")
        time.sleep(JOB_POLL)


# ── stages ───────────────────────────────────────────────────────────────────

def add_job(client, workflow: str, root: Path) -> Path:
    spec, stack = _backends.WORKFLOWS[workflow], stack_for(workflow)
    body = {"workdir": str(root), "relativeOrbit": stack.rel_orbit,
            "start": stack.start, "end": stack.end, "wkt": stack.aoi_wkt,
            "downloaderType": spec["downloader"]}
    if spec["downloader"] == "S1_Burst":
        # "020_041033_IW1" -> burst 41033 in subswath IW1
        _path, burst, subswath = stack.burst_ids[0].split("_")
        body.update(subswath=subswath, burst_id=int(burst))
    else:
        body["frame"] = stack.frame
    folder = Path(post(client, "/api/add-job", body)["path"])
    assert folder.is_dir(), f"/api/add-job did not create {folder}"
    return folder


def download(client, workflow: str, folder: Path) -> None:
    spec = _backends.WORKFLOWS[workflow]
    from insarhub.core.registry import Processor
    if not getattr(Processor._registry[spec["processor"]], "builds_own_network", False):
        wait_job(client, post(client, "/api/folder-select-pairs", {"folder_path": str(folder)}),
                 timeout=3600, what="pair selection")
        assert sorted(folder.glob("stack_p*_f*.json")), "pair selection wrote no stack file"
    wait_job(client, post(client, "/api/folder-download", {"folder_path": str(folder)}),
             timeout=7200, what="download")
    if spec["downloader"].startswith("S1_") and spec["processor"] != "Hyp3_S1":
        wait_job(client, post(client, "/api/folder-download-orbit", {"folder_path": str(folder)}),
                 timeout=3600, what="orbit download")


def submit(client, processor: str, folder: Path, config: dict | None = None,
           on_bootstrap=None) -> dict:
    """POST /api/folder-process; in HPC mode handle the sbatch_options.json stop.

    The first HPC submission in a folder writes a default sbatch_options.json
    and stops with an error asking the user to review it -- exactly what a GUI
    user sees. *on_bootstrap(folder)* plays the user editing the file.
    """
    body = {"folder_path": str(folder), "processor_type": processor,
            "processor_config": dict(config or {})}
    job = wait_job(client, post(client, "/api/folder-process", body),
                   timeout=1800, what="submission", allow_error=True)
    if job["status"] == "error" and "sbatch_options.json" in str(job.get("message")):
        assert (folder / "sbatch_options.json").exists()
        if on_bootstrap:
            on_bootstrap(folder)
        job = wait_job(client, post(client, "/api/folder-process", body),
                       timeout=1800, what="submission")
    elif job["status"] == "error":
        raise GuiError(f"submission failed: {job.get('message')}")
    return job


def _local_job_file(client, processor: str, folder: Path) -> str | None:
    files = get(client, "/api/folder-local-jobs", path=str(folder), processor=processor)["files"]
    return files[0]["name"] if files else None


def wait_local(client, processor: str, folder: Path, timeout: int, *, hpc: bool = False,
               poll: int = 60, live_jobs=None, resubmit=None) -> dict:
    """Follow processing through the GUI's own refresh until every stage SUCCEEDED.

    The GUI refresh (POST /api/folder-local-action) is exercised on every poll;
    the decision is taken from the same statuses that refresh computes.
    With *live_jobs*/*resubmit* (HPC), an empty queue with stages still pending
    is resubmitted -- what a GUI user does for ISCE3's deferred stages.
    """
    deadline = time.monotonic() + timeout
    idle = 0
    while True:
        job_file = _local_job_file(client, processor, folder)
        if job_file:
            wait_job(client, post(client, "/api/folder-local-action", {
                "folder_path": str(folder), "job_file": job_file,
                "processor_type": processor, "action": "refresh"}),
                timeout=600, what="refresh")
        statuses = processor_statuses(processor, folder, hpc_mode=hpc)
        failed = sorted(k for k, v in statuses.items() if v == "FAILED")
        if failed:
            raise GuiError(f"{processor}: FAILED {failed}: {statuses}")
        if statuses and all(v == "SUCCEEDED" for v in statuses.values()):
            return statuses
        if live_jobs is not None:
            idle = 0 if live_jobs(folder) else idle + 1
            if idle >= 2:
                if resubmit is None:
                    raise GuiError(f"{processor}: queue empty, still {statuses}")
                resubmit()
                idle = 0
        if time.monotonic() > deadline:
            raise TimeoutError(f"{processor}: not finished after {timeout}s: {statuses}")
        time.sleep(poll)


def wait_hyp3(client, folder: Path, timeout: int, poll: int = 120) -> None:
    """Refresh HyP3 jobs through the GUI until all SUCCEEDED, then download them."""
    deadline = time.monotonic() + timeout
    while True:
        files = get(client, "/api/folder-hyp3-jobs", path=str(folder))["files"]
        assert files, "no hyp3 job file after submission"
        job_file = files[0]["name"]
        msg = wait_job(client, post(client, "/api/folder-hyp3-action", {
            "folder_path": str(folder), "job_file": job_file, "action": "refresh"}),
            timeout=600, what="hyp3 refresh")["message"]
        summary = msg.splitlines()[0]          # "<n> jobs — <k> succeeded, ..."
        if "failed" in summary.lower():
            raise GuiError(f"HyP3 jobs failed: {summary}")
        counts = summary.split("—", 1)[-1]
        if "succeeded" in counts and all("succeeded" in c for c in counts.split(",")):
            break
        if time.monotonic() > deadline:
            raise TimeoutError(f"HyP3 not done after {timeout}s: {summary}")
        time.sleep(poll)
    job = wait_job(client, post(client, "/api/folder-hyp3-action", {
        "folder_path": str(folder), "job_file": job_file, "action": "download"}),
        timeout=7200, what="hyp3 download")
    assert re.search(r"(?<!\d)0 failed", job["message"]), job["message"]


def analyze(client, analyzer: str, folder: Path, config: dict | None = None) -> dict:
    post(client, "/api/folder-init-analyzer", {"folder_path": str(folder),
                                               "analyzer_type": analyzer})
    if config:
        r = client.patch("/api/folder-config", params={"path": str(folder)},
                         json={"analyzer_config": config})
        if r.status_code >= 400:
            raise GuiError(f"PATCH /api/folder-config -> {r.status_code}: {r.text[:400]}")
    steps = get(client, "/api/analyzer-steps", analyzer_type=analyzer)["steps"]
    assert steps, f"/api/analyzer-steps returned no steps for {analyzer}"
    return wait_job(client, post(client, "/api/folder-run-analyzer", {
        "folder_path": str(folder), "analyzer_type": analyzer, "steps": steps}),
        timeout=7200, what="analysis")
