# InSARHub: working with the project subagents

Agent definitions live in `.claude/agents/`. Each owns a fixed set of paths and reports what other owners need, never editing outside its area. Route work to the owner of the code being changed:

| Agent | Owns | Model / effort |
|---|---|---|
| `processor-engineer` | `src/insarhub/processor/`, `core/base.py`, `core/registry.py`, `utils/slurm_manager.py`, `utils/hpc.py`, `utils/status.py`, `utils/container.py`, `Slurmjob_Config` in `utils/tool.py` | opus / xhigh |
| `interface-engineer` | `src/insarhub/cli/`, `main.py`, `app/` (not `frontend/`), `commands/`, `__init__.py` (public exports), `core/engine.py`, `core/exceptions.py`, `core/logging.py`, `_logsetup.py`, `utils/local_processor_reload.py`, `utils/config_io.py`, `utils/batch.py` | opus / high |
| `science-engineer` | `src/insarhub/downloader/`, `analyzer/`, `config/`, `utils/pair_quality/`, the rest of `utils/tool.py`, `utils/postprocess.py`, `stack_io.py`, `ionex.py`, `addon.py`, `apis.py`, `defaults.py` | opus / high |
| `frontend-engineer` | `src/insarhub/app/frontend/` (React/TS) | sonnet / high |
| `build-engineer` | `pyproject.toml`, `environment.yml`, `recipe/`, `docker/`, `.github/workflows/`, `scripts/` (not READMEs), `_version.py` | sonnet / high |
| `test-engineer` | `test/` (all tiers, golden snapshots) | opus / high |
| `docs-writer` | English docs: `docs/**/*.md` (not `.zh.md`), `README.md`, `CONTRIBUTING.md`, `test/README.md`, `scripts/*/README.md` | sonnet / high |
| `docs-translator` | Chinese mirrors: `docs/**/*.zh.md`, `README.zh.md` | sonnet / high |
| `changelog-keeper` | `CHANGELOG.md` | sonnet / medium |
| `code-reviewer` | read-only review of a diff | opus / high |
| `slurm-runner` | **runs** real-data e2e tests on the SMI cluster (cashew) over SSH: sync, build envs, submit `scripts/slurm_e2e`, check results. Never edits the repo; submits only with the user's explicit approval | sonnet / medium |

## Order for a typical change
1. **Bug fix:** `test-engineer` writes the failing tier-4 regression test.
2. The owning engineer(s) make the change. Run independent areas in parallel, e.g. processor-engineer and frontend-engineer.
3. `test-engineer` adds or updates tests and runs the fast gate (`pytest -m "basic or regression"`).
4. `code-reviewer` reviews the full diff. Route each finding back to its named owner.
5. Then the records:
   - `docs-writer` updates the English docs, then `docs-translator` mirrors its handoff into Chinese
   - `changelog-keeper` records the change; it can run alongside the docs agents
6. Real-data check on the cluster: `slurm-runner` (dry run by default; submit only when the user approves).
7. Commits and pushes are the user's call. No agent commits or pushes.

## Shared rules
- No processor-name branches in the CLI or GUI; behaviour is declared on the class (LocalProcessor contract in `core/base.py`).
- Processors never fork themselves (`processor/_runtime.py`); SLURM code goes through `utils/slurm_manager.py`.
- Public Python, CLI and GUI surfaces stay backward-compatible. Rename with an alias plus a deprecation.
- Fast gate: `~/miniforge3/envs/dev/bin/python -m pytest -m "basic or regression" -q -p no:cacheprovider`. Real-data checks are `scripts/slurm_e2e/` (SLURM partition `smi_all`) and `pytest -m "e2e and slurm"`.
