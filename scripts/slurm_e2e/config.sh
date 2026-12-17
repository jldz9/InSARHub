# Site settings for the SLURM end-to-end runs. Edit, or override any value
# from the environment (every line uses ${VAR:-default}).
#
#   INSARHUB_E2E_DIR=/scratch/$USER/ih-e2e SLURM_ACCOUNT=myproj ./submit_all.sh

# ── where things go ──────────────────────────────────────────────────────────
# Work/data directory for every run. Must be on a filesystem the compute nodes
# see, with >= 150 GB free per concurrently running workflow (tier 3 refuses
# to start below that: four S1 SLCs plus intermediates).
E2E_DIR="${INSARHUB_E2E_DIR:-/scratch/$USER/insarhub-e2e}"

# Job stdout/stderr and JUnit reports.
LOG_DIR="${LOG_DIR:-$E2E_DIR/logs}"

# Conda installation to activate inside jobs (non-interactive shells often do
# not have `conda` on PATH). Envs live in this conda's envs dir unless you set
# CONDA_ENVS_DIRS (useful when $HOME has a small quota).
CONDA_BASE="${CONDA_BASE:-$(conda info --base 2>/dev/null || echo "$HOME/miniforge3")}"

# One env per backend, named "$ENV_PREFIX-<backend>".
ENV_PREFIX="${ENV_PREFIX:-insarhub-e2e}"
PYTHON_VERSION="${PYTHON_VERSION:-3.12}"

# GMTSAR is built from source here (it is not a conda-forge package).
GMTSAR_SRC="${GMTSAR_SRC:-$E2E_DIR/src/gmtsar}"

# ── SLURM ────────────────────────────────────────────────────────────────────
SLURM_PARTITION="${SLURM_PARTITION:-smi_all}"
SLURM_ACCOUNT="${SLURM_ACCOUNT:-}"
SLURM_QOS="${SLURM_QOS:-}"

# Per-workflow resources: "<cpus> <mem> <time>". Sized for the minimal
# Parowan stack (4 scenes, 3-5 interferograms), run once per interface in
# E2E_TESTS, with headroom; HyP3 mostly waits on ASF's queue, so it needs time
# rather than cores.
declare -A RESOURCES=(
  [hyp3_s1]="${RES_HYP3:-2 16G 24:00:00}"
  [isce2_s1]="${RES_ISCE2:-8 64G 24:00:00}"
  [gmtsar_s1]="${RES_GMTSAR:-8 64G 24:00:00}"
  [isce3_burst]="${RES_ISCE3_BURST:-8 32G 16:00:00}"
  [isce3_nisar]="${RES_ISCE3_NISAR:-8 64G 16:00:00}"
)

# Which interfaces each job drives, comma-separated: cli (what a user types),
# python (the library API), gui (the web app's HTTP routes), or all. Each
# runs the full workflow again in its own folder; walltimes above assume
# the default two.
E2E_TESTS="${E2E_TESTS:-cli,gui}"

# ── fixed mapping (not site-specific) ────────────────────────────────────────
WORKFLOWS=(hyp3_s1 isce2_s1 gmtsar_s1 isce3_burst isce3_nisar)
declare -A WORKFLOW_ENV=(
  [hyp3_s1]=hyp3
  [isce2_s1]=isce2
  [gmtsar_s1]=gmtsar
  [isce3_burst]=isce3
  [isce3_nisar]=isce3
)
# Test-name stem in test_e2e_cli.py / test_e2e_python.py.
declare -A WORKFLOW_TEST=(
  [hyp3_s1]=hyp3
  [isce2_s1]=isce2
  [gmtsar_s1]=gmtsar
  [isce3_burst]=isce3_burst
  [isce3_nisar]=isce3_nisar
)
