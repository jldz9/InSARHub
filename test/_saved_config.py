"""Helpers for tests of the CLI's saved-config resolution (``--config``).

``insarhub downloader --config`` and ``insarhub processor ... submit --config``
(and both ``--list-options --config``) read a role's saved config from the
workdir or its ``p*_f*`` stack folders. These helpers build such trees and stop
the command right after it has resolved and applied the config, so nothing
reaches the network and nothing is written.
"""
from __future__ import annotations

import json
from pathlib import Path

#: Exit code the stubs below use, so a test can tell "stopped where intended"
#: from any real exit.
STOPPED = 97


def write_json(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    return path


def processor_section(**config) -> dict:
    return {"processor": {"type": "Hyp3_S1", "config": config}}


def downloader_section(**config) -> dict:
    return {"downloader": {"type": "S1_SLC", "config": config}}


def snapshot(root: Path) -> set[str]:
    """Every path under root, for "nothing was created" checks."""
    return {str(p.relative_to(root)) for p in root.rglob("*")}


def listed_value(out: str, field: str) -> str | None:
    """The value column of ``--<field>`` in a --list-options listing."""
    for line in out.splitlines():
        parts = line.split()
        if parts and parts[0] == f"--{field}":
            return parts[-1]
    return None


def stop_at_construction(monkeypatch) -> dict:
    """Stop processor submits and downloader searches once the config is built.

    Hyp3Base.__init__ and ISCE2_S1.__init__ (construction happens after the
    saved config is resolved and merged) and S1_SLC.search record what they
    were given and exit with STOPPED. Returns the record.
    """
    from insarhub import Downloader, Processor
    from insarhub.processor.hyp3_base import Hyp3Base

    seen: dict = {}

    def stop_processor(self, config=None, **kwargs):
        seen["processor_config"] = config
        raise SystemExit(STOPPED)

    def stop_search(self, *args, **kwargs):
        seen["downloader_config"] = self.config
        raise SystemExit(STOPPED)

    monkeypatch.setattr(Hyp3Base, "__init__", stop_processor)
    monkeypatch.setattr(Processor._registry["ISCE2_S1"], "__init__", stop_processor)
    monkeypatch.setattr(Downloader._registry["S1_SLC"], "search", stop_search)
    return seen
