#!/usr/bin/env bash
#SBATCH --job-name=ih-e2e
#SBATCH --nodes=1
#SBATCH --ntasks=1
# Resources, partition, account and log paths are set per workflow by
# submit_all.sh on the sbatch command line.
#
# One job = one processor's full workflow on the minimal Parowan stack:
#   search -> download -> process (local, on this node) -> time-series analysis
# driven by the tier-3 tests in test/tier3_e2e, in that processor's own env.
#
# Required: WORKFLOW=hyp3_s1 | isce2_s1 | gmtsar_s1 | isce3_burst | isce3_nisar
# Use submit_all.sh rather than calling sbatch on this directly.
set -euo pipefail

: "${WORKFLOW:?set WORKFLOW (see submit_all.sh)}"
REPO="${INSARHUB_REPO:-$(git -C "${SLURM_SUBMIT_DIR:-.}" rev-parse --show-toplevel)}"
source "$REPO/scripts/slurm_e2e/config.sh"
source "$CONDA_BASE/etc/profile.d/conda.sh"

backend="${WORKFLOW_ENV[$WORKFLOW]:?unknown WORKFLOW=$WORKFLOW}"
stem="${WORKFLOW_TEST[$WORKFLOW]}"
env_name="$ENV_PREFIX-$backend"
conda activate "$env_name"

if [[ $backend == gmtsar ]]; then
  export GMTSAR="$GMTSAR_SRC"
  export PATH="$GMTSAR/bin:$PATH"
fi
export OMP_NUM_THREADS="${SLURM_CPUS_PER_TASK:-1}"
export PYTHONUNBUFFERED=1
mkdir -p "$E2E_DIR" "$LOG_DIR"

echo "[$(date)] $WORKFLOW in $env_name on $(hostname), job ${SLURM_JOB_ID:-local}"
echo "  repo     : $REPO ($(git -C "$REPO" rev-parse --short HEAD)$(git -C "$REPO" diff --quiet || echo ', with uncommitted changes'))"
echo "  workdir  : $E2E_DIR"
echo "  insarhub : $(python -c 'import insarhub, os; print(os.path.dirname(insarhub.__file__))')"

# ── preflight: fail loudly instead of letting pytest skip ───────────────────
# A tier-3 test SKIPS when its backend or credentials are missing. That is
# right on a laptop, and wrong here: a job that skipped everything would end
# "successful" having tested nothing.
python - "$REPO" "$WORKFLOW" <<'EOF'
import sys
sys.path.insert(0, f"{sys.argv[1]}/test")
import _backends
wf = sys.argv[2]
problems = [f"backend {b} missing" for b in _backends.missing_backends(wf)]
problems += [f"credentials {c} missing" for c in _backends.missing_creds(wf)]
if problems:
    sys.exit(f"[preflight] {wf}: " + "; ".join(problems))
if not _backends.has_cds():
    print("[preflight] warning: no ~/.cdsapirc -- MintPy's tropospheric correction "
          "(pyaps/ERA5) may fail or prompt")
print(f"[preflight] {wf}: backends and credentials present")
EOF

# Search, download, DEM/orbit fetches and HyP3 all need internet on THIS node.
if ! curl -sS -o /dev/null --max-time 20 \
      "https://api.daac.asf.alaska.edu/services/search/param?output=count&maxResults=1"; then
  echo "[preflight] this compute node cannot reach ASF -- tier 3 needs internet here" >&2
  exit 3
fi

# ── run ──────────────────────────────────────────────────────────────────────
# E2E_TESTS: comma-separated interfaces to drive -- cli, python, gui -- or all.
case "$E2E_TESTS" in
  all)  kinds=(cli python gui) ;;
  both) kinds=(cli python) ;;          # kept for older config files
  *)    IFS=, read -ra kinds <<<"$E2E_TESTS" ;;
esac
for kind in "${kinds[@]}"; do
  [[ $kind == cli || $kind == python || $kind == gui ]] || {
    echo "E2E_TESTS entries must be cli, python or gui (got $E2E_TESTS)" >&2; exit 2; }
done

status=0
for kind in "${kinds[@]}"; do
  case "$kind" in
    cli)    tests=("test/tier3_e2e/test_e2e_cli.py::test_${stem}_full_pipeline_via_cli"
                   "test/tier3_e2e/test_e2e_cli.py::test_cli_search_finds_the_minimal_stack[$WORKFLOW]") ;;
    python) tests=("test/tier3_e2e/test_e2e_python.py::test_${stem}_full_pipeline_via_python") ;;
    gui)    if [[ $WORKFLOW == hyp3_s1 ]]; then
              tests=("test/tier3_e2e/test_e2e_gui.py::test_hyp3_full_pipeline_via_gui")
            else
              tests=("test/tier3_e2e/test_e2e_gui.py::test_local_processor_full_pipeline_via_gui[$WORKFLOW]")
            fi ;;
  esac
  # Each interface writes the same per-workflow folders, so each gets its own
  # root; the downloader still skips scenes already present.
  export INSARHUB_E2E_DIR="$E2E_DIR/$kind"
  report="$LOG_DIR/$WORKFLOW-$kind-${SLURM_JOB_ID:-local}.xml"
  echo "[$(date)] pytest ($kind): ${tests[*]}"
  ( cd "$REPO" && python -m pytest -m e2e -v -rs --durations=0 \
        --junitxml="$report" "${tests[@]}" ) || status=$?

  # Belt and braces: a run where everything skipped is a failure here.
  python - "$report" <<'EOF' || status=4
import sys, xml.etree.ElementTree as ET
suite = ET.parse(sys.argv[1]).getroot()
suite = suite if suite.tag == "testsuite" else suite.find("testsuite")
tests, skipped = int(suite.get("tests", 0)), int(suite.get("skipped", 0))
if tests == 0 or skipped == tests:
    sys.exit(f"[report] {tests} test(s), {skipped} skipped -- nothing was tested")
print(f"[report] {tests} test(s): {suite.get('failures')} failed, "
      f"{suite.get('errors')} errors, {skipped} skipped -> {sys.argv[1]}")
EOF
done

echo "[$(date)] $WORKFLOW finished with status $status"
exit "$status"
