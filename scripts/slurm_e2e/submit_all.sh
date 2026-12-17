#!/usr/bin/env bash
# Submit one SLURM job per workflow, each in its backend's env.
#
#   ./submit_all.sh                         # all five workflows
#   ./submit_all.sh isce2_s1 isce3_burst    # just these
#   ./submit_all.sh --dry-run               # print the sbatch commands only
#
# Settings: config.sh (or environment overrides). Results: $LOG_DIR/*.out and
# JUnit XML per workflow. Check progress with `squeue --me -n ih-e2e-<wf>`.
set -euo pipefail

REPO="${INSARHUB_REPO:-$(git -C "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" rev-parse --show-toplevel)}"
source "$REPO/scripts/slurm_e2e/config.sh"

DRY=0
SELECTED=()
for a in "$@"; do
  case "$a" in
    --dry-run) DRY=1 ;;
    *) [[ -n "${WORKFLOW_ENV[$a]:-}" ]] || { echo "unknown workflow: $a (one of ${WORKFLOWS[*]})" >&2; exit 2; }
       SELECTED+=("$a") ;;
  esac
done
[[ ${#SELECTED[@]} -eq 0 ]] && SELECTED=("${WORKFLOWS[@]}")

site=()
[[ -n "$SLURM_PARTITION" ]] && site+=(--partition="$SLURM_PARTITION")
[[ -n "$SLURM_ACCOUNT"   ]] && site+=(--account="$SLURM_ACCOUNT")
[[ -n "$SLURM_QOS"       ]] && site+=(--qos="$SLURM_QOS")

for wf in "${SELECTED[@]}"; do
  read -r cpus mem walltime <<<"${RESOURCES[$wf]}"
  cmd=(sbatch --parsable
       --job-name="ih-e2e-$wf"
       --cpus-per-task="$cpus" --mem="$mem" --time="$walltime"
       --output="$LOG_DIR/%x-%j.out"
       "${site[@]}"
       --export="ALL,WORKFLOW=$wf,INSARHUB_REPO=$REPO,INSARHUB_E2E_DIR=$E2E_DIR,LOG_DIR=$LOG_DIR"
       "$REPO/scripts/slurm_e2e/run_workflow.sbatch")
  if [[ $DRY -eq 1 ]]; then
    printf '%q ' "${cmd[@]}"; echo
  else
    mkdir -p "$LOG_DIR"
    jid=$("${cmd[@]}")
    echo "$wf -> job $jid  (env $ENV_PREFIX-${WORKFLOW_ENV[$wf]}, $cpus cpu, $mem, $walltime)"
  fi
done
