# -*- coding: utf-8 -*-
"""
Shared job-file discovery / saved-processor-reload logic for local
processors (ISCE2_S1, GMTSAR_S1, ...), used by both the CLI (cli/main.py)
and the web GUI (app/routes/processor.py) so job-file naming conventions,
saved-config field filtering, and per-processor method-signature
differences are handled identically in both places instead of drifting
apart (which is exactly how GMTSAR_S1 ended up broken in the GUI while
already fixed on the CLI).
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

logger = logging.getLogger(__name__)

_GROUP_KEY_RE = re.compile(r"p(\d+)_f(\d+)")


def _parse_group_key(key: str) -> tuple[int, int] | None:
    """Parse 'p100_f466' → (100, 466); return None if key doesn't match pattern."""
    m = _GROUP_KEY_RE.fullmatch(key)
    return (int(m.group(1)), int(m.group(2))) if m else None


def _read_config_json(cfg_path: Path) -> dict:
    """Read a JSON config file and return {field: value}, empty dict if missing or unreadable."""
    if not cfg_path.exists():
        return {}
    try:
        return json.loads(cfg_path.read_text())
    except Exception:
        return {}


# Identity/reference fields to strip when reading a saved role-config section —
# distinct from _SAVED_CFG_SKIP (per-invocation flags never persisted at all).
_ROLE_CONFIG_STRIP_FIELDS = {"workdir", "name", "saved_job_path"}

# Extra fields stripped when loading from a saved config file (runtime-only
# flags that must not carry over from a previous run's saved state). Mirrors
# cli/main.py's _SUBMIT_SKIP_FIELDS | {"hpc_mode", "dry_run"} | _RUNTIME_ONLY_FIELDS
# without importing from cli/main.py (this module is imported by the CLI, not
# the other way around).
# ``container`` is NOT stripped: it must survive reload so a GUI retry re-runs
# inside the same image (the GUI has no flag to re-pass it). An explicit
# ``container`` argument to _load_local_processor overrides the saved value.
_SAVED_CFG_SKIP = {
    "name", "workdir", "pairs", "saved_job_path",
    "earthdata_credentials_pool", "project_name", "name_prefix",
    "sbatch_options_per_step",
    "hpc_mode", "dry_run",
}


def _read_proc_config_from_folder(folder: Path) -> dict:
    """Read processor config from insarhub_config.json (or legacy formats), else fallback processor_config.json."""
    from insarhub.utils.config_io import read_insarhub_config
    data = read_insarhub_config(folder)
    cfg = data.get("processor", {}).get("config", {})
    if cfg:
        return {k: v for k, v in cfg.items() if k not in _ROLE_CONFIG_STRIP_FIELDS}
    raw = _read_config_json(folder / "processor_config.json")
    return {k: v for k, v in raw.items() if k not in _ROLE_CONFIG_STRIP_FIELDS}


def _find_subfolder_config(workdir: Path, filename: str) -> Path | None:
    """Return the config file path from the first p*_f* subfolder that has it."""
    if not workdir.is_dir():
        return None
    for subdir in sorted(workdir.iterdir()):
        if subdir.is_dir() and _parse_group_key(subdir.name):
            cfg = subdir / filename
            if cfg.exists():
                return cfg
    return None


def _find_jobs_file(workdir: Path, pattern: str, subdir: str | None = None) -> Path | None:
    """Return the first matching jobs JSON file.

    Search order:
      1. workdir/ directly
      2. workdir/<subdir>/      ← e.g. "isce" for ISCE2_S1, "gmtsar" for
                                   GMTSAR_S1 (processor_cls.JOBS_SUBDIR)
      3. workdir/<p*_f*>/
      4. workdir/<p*_f*>/<subdir>/

    `subdir` generalizes what used to be a hardcoded ISCEPaths(...).isce_dir
    lookup -- found via a real gap: GMTSAR_S1's gmtsar_jobs.json lives under
    gmtsar/, which the old hardcoded isce/ lookup could never find.
    """
    for p in sorted(workdir.glob(pattern)):
        return p
    if subdir:
        sub = workdir / subdir
        if sub.is_dir():
            for p in sorted(sub.glob(pattern)):
                return p
    for d in sorted(workdir.iterdir()):
        # Skip entries we cannot stat rather than aborting the scan. A workdir
        # can legitimately contain sockets, dangling symlinks or other-user
        # files -- e.g. running from /tmp hit a VS Code SSH agent socket and
        # took down `refresh` with PermissionError before it ever reached the
        # "no jobs file" message it should have printed.
        try:
            is_dir = d.is_dir()
        except OSError:
            continue
        if is_dir and _parse_group_key(d.name):
            for p in sorted(d.glob(pattern)):
                return p
            if subdir:
                nested = d / subdir
                if nested.is_dir():
                    for p in sorted(nested.glob(pattern)):
                        return p
    return None


def _jobs_glob(processor_name: str) -> tuple[str, str | None]:
    """(pattern, subdir) for this processor's saved-job file, from its own
    JOBS_FILE/JOBS_SUBDIR class attributes -- see LocalProcessor in core/base.py."""
    from insarhub import Processor
    processor_cls = Processor._registry[processor_name]
    jobs_file = getattr(processor_cls, "JOBS_FILE", None) or "isce_jobs.json"
    pattern = f"{Path(jobs_file).stem}*.json"
    return pattern, getattr(processor_cls, "JOBS_SUBDIR", None)


def _load_local_processor(processor_name: str, workdir: Path, jobs_path: Path,
                           hpc_mode: bool = False, dry_run: bool = False,
                           container: str | None = None):
    """Instantiate a local processor from a saved jobs file without needing pairs."""
    import dataclasses
    from insarhub import Processor
    processor_cls = Processor._registry[processor_name]
    cfg_cls = getattr(processor_cls, "default_config", None)
    if cfg_cls is not None:
        saved_cfg = _read_proc_config_from_folder(workdir)
        overrides = {k: v for k, v in saved_cfg.items() if k not in _SAVED_CFG_SKIP}
        overrides["workdir"] = str(workdir)
        overrides["saved_job_path"] = str(jobs_path)
        overrides["hpc_mode"] = hpc_mode or bool(saved_cfg.get("hpc_mode", False))
        overrides["dry_run"] = dry_run
        # Explicit container wins over the saved one; a None means "keep the
        # persisted value" so a GUI retry re-runs inside the same image.
        if container is not None:
            overrides["container"] = container
        valid = {f.name for f in dataclasses.fields(cfg_cls)}
        # sbatch_options.json is the source of truth for per-step resources
        # and is deliberately not persisted in the config, so it must be read
        # back here. Without it ISCE2_S1's HPC retry() rebuilt every manager
        # from an empty dict -- Slurmjob_Config defaults: partition "all",
        # 1 CPU, 4G, 4h, no account. Read-only: never create the file here.
        sbatch_path = Path(workdir) / "sbatch_options.json"
        if "sbatch_options_per_step" in valid and sbatch_path.is_file():
            try:
                overrides["sbatch_options_per_step"] = json.loads(sbatch_path.read_text())
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("could not read %s (%s); using default SLURM resources",
                               sbatch_path, exc)
        cfg = cfg_cls(**{k: v for k, v in overrides.items() if k in valid})
    else:
        cfg = None
    # A job file can legitimately be empty or truncated: submit() creates it
    # before there is anything to record, and a process killed mid-write leaves
    # a 0-byte or partial file behind. Both used to raise JSONDecodeError here
    # and take down `refresh`/`watch`/`cancel` -- the very commands you reach
    # for when a run has gone wrong. Treat unreadable as "no jobs recorded yet".
    raw_text = jobs_path.read_text().strip() if jobs_path.exists() else ""
    if not raw_text:
        saved = {}
    else:
        try:
            saved = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            logger.warning("%s is not valid JSON (%s); treating as empty. "
                           "Job state will be rebuilt from status markers.",
                           jobs_path, exc)
            saved = {}
    # ISCE wraps its saved jobs as {"jobs": {...}, "workdir": ...}; other
    # local processors (e.g. GMTSAR_S1.save()) write the jobs dict directly
    # at the top level, no wrapper. Handle both shapes.
    jobs = list((saved["jobs"] if "jobs" in saved else saved).values())
    if jobs and all("stage" in j and "pair" not in j for j in jobs):
        # GMTSAR_S1 stack_mode: gmtsar_jobs.json is keyed by stack stage
        # (align_F1, intf_F1, merge, ...), not by real scene-pair -- there's
        # no pair-tuple to reconstruct. retry()/refresh()/cancel() for
        # stack_mode never touch self.pairs (see GMTSAR_S1._rediscover_state()),
        # so a single placeholder satisfies __init__'s non-empty/4-tuple
        # validation without ever being used. (Found via a real retry() crash:
        # the step-shaped fallback below produced (j["step"], j["step"]),
        # KeyError'ing on "step" since stack-stage entries have neither key.)
        pairs = [("_", "_", "_", "_")]
    else:
        # ISCE's saved jobs are keyed by step name (no real "pair" concept);
        # other local processors (e.g. GMTSAR_S1 pair mode) store the real
        # pair tuple under "pair" -- prefer that when present instead of
        # assuming ISCE's step-based shape (found via a real gap: this used
        # to always rebuild (j["step"], j["step"]), which is meaningless for
        # GMTSAR_S1's 4-tuple pairs and would crash its pairs-arity validation).
        # Prefer a real "pair" tuple (GMTSAR pair mode); ISCE stores step names
        # under "step". Skip entries with neither -- GMTSAR pair mode also stores
        # coarse-step rows (step:unzip/dem/p2p, {"stage","status"}) that are NOT
        # pairs and would otherwise KeyError on "step".
        pairs = []
        for j in jobs:
            if not isinstance(j, dict):
                continue
            if "pair" in j:
                pairs.append(tuple(j["pair"]))
            elif "step" in j:
                pairs.append((j["step"], j["step"]))
    return processor_cls(pairs=pairs or [("_", "_")], config=cfg)
