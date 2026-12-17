# Real-data end-to-end runs on a SLURM cluster

One conda env per backend, one SLURM job per processor. Each job runs that
processor's **full workflow on the minimal Parowan stack** (4 Sentinel-1 scenes
over a known subsidence basin, 3–5 interferograms), from search through
time-series analysis, using the tier-3 tests in `test/tier3_e2e/`. By default
every workflow runs twice: once through the **CLI** and once through the
**GUI's HTTP routes**.

| Job (`WORKFLOW`) | Env | Workflow |
|---|---|---|
| `hyp3_s1` | `insarhub-e2e-hyp3` | S1_SLC → **real HyP3 job submission** (spends credits) → download → Hyp3_Mintpy_SBAS |
| `isce2_s1` | `insarhub-e2e-isce2` | S1_SLC → ISCE2_S1 → ISCE2_Mintpy_SBAS |
| `gmtsar_s1` | `insarhub-e2e-gmtsar` | S1_SLC → GMTSAR_S1 → GMTSAR_Mintpy_SBAS |
| `isce3_burst` | `insarhub-e2e-isce3` | S1_Burst → ISCE3_Burst → ISCE3_Dolphin_S1_PL |
| `isce3_nisar` | `insarhub-e2e-isce3` | NISAR_GSLC → ISCE3_NISAR → ISCE3_Dolphin_NISAR_PL |

Every env gets **this checkout** installed editable (`pip install -e .[test]`),
so the jobs test your working tree, not a release.

## Before you start

- **Earthdata login** in `~/.netrc` (`machine urs.earthdata.nasa.gov`). HyP3
  also needs credits on that account. `~/.cdsapirc` is recommended: MintPy's
  tropospheric correction uses ERA5.
- **Internet on compute nodes.** Search, downloads, DEM/orbit fetches and HyP3
  all happen inside the job. Each job checks ASF first and exits 3 if it is
  unreachable.
- **Shared scratch** with ≥ 150 GB free per workflow running at once. Tier 3
  refuses to start below that.
- If `$HOME` has a small quota, point conda at scratch:
  `export CONDA_ENVS_DIRS=/scratch/$USER/conda-envs`.

## Run

```bash
cd InSARHub
export INSARHUB_E2E_DIR=/scratch/$USER/insarhub-e2e    # shared, large
export SLURM_ACCOUNT=myproj SLURM_PARTITION=compute    # if your site needs them

# 1. Build the envs (~1 h; GMTSAR compiles from source). Login node, or
#    `sbatch scripts/slurm_e2e/install_envs.sh` if compute nodes have internet.
scripts/slurm_e2e/install_envs.sh                      # or: ... isce3 gmtsar

# 2. Submit (one job per workflow), or a subset
scripts/slurm_e2e/submit_all.sh --dry-run              # see the sbatch lines
scripts/slurm_e2e/submit_all.sh
scripts/slurm_e2e/submit_all.sh isce2_s1 isce3_burst

# 3. Watch
squeue --me -n ih-e2e-isce2_s1
tail -f $INSARHUB_E2E_DIR/logs/ih-e2e-isce2_s1-<jobid>.out
```

After changing code, rerun `install_envs.sh` with no flags. Existing envs only
refresh the editable install, which takes seconds.

## Results

- `$INSARHUB_E2E_DIR/logs/ih-e2e-<workflow>-<jobid>.out`: full log.
- `$INSARHUB_E2E_DIR/logs/<workflow>-<cli|gui>-<jobid>.xml`: JUnit report per
  interface.
- `$INSARHUB_E2E_DIR/cli/<workflow>/p*_f*/` and
  `$INSARHUB_E2E_DIR/gui/gui_<workflow>/p*_f*/`: the processed stacks, including
  interferograms, `mintpy/` and `executor.log`.

Exit codes: `0` passed, `1` a test failed or preflight found a missing
backend/credential, `3` no internet on the node, `4` every test skipped
(treated as a failure, because a skipped run tested nothing).

## Settings

Everything is in `config.sh` and can be overridden from the environment:
`RES_ISCE2="16 96G 24:00:00"` (cpus, mem, walltime per workflow),
`ENV_PREFIX`, `PYTHON_VERSION`, `GMTSAR_SRC`, `SLURM_QOS`, and `E2E_TESTS`
(comma-separated interfaces: `cli`, `gui`, `python`, or `all`; default
`cli,gui`, each in its own folder).

These jobs run each processor in **local mode** on one node. To test HPC mode
itself (managers, chains, cancel, retry), through the CLI's `--hpc-mode` and
the GUI's `hpc_mode`, run the separate SLURM tier from a login node:
`pytest -m "e2e and slurm"` (see `test/README.md`).
