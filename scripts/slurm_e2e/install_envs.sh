#!/usr/bin/env bash
#SBATCH --job-name=ih-e2e-install
#SBATCH --cpus-per-task=8
#SBATCH --mem=16G
#SBATCH --time=03:00:00
# Build one conda env per backend, each with THIS checkout installed editable,
# so the runs test the working tree rather than a released insarhub.
#
#   ./install_envs.sh                    # all four: hyp3 isce2 isce3 gmtsar
#   ./install_envs.sh isce3 gmtsar       # just these
#   ./install_envs.sh --force isce2      # delete and rebuild
#
# Needs network (conda-forge, PyPI, GitHub). Run it on a login node, or with
# `sbatch install_envs.sh` where compute nodes have internet -- GMTSAR's source
# build takes ~30 minutes, which some sites do not allow on login nodes.
#
# Package sets match the `e2e` job in .github/workflows/test.yml, which is the
# combination known to solve.
set -euo pipefail

# Under sbatch this file runs from a spooled copy, so locate the checkout from
# INSARHUB_REPO, else the directory sbatch was called from, else this file.
REPO="${INSARHUB_REPO:-$(git -C "${SLURM_SUBMIT_DIR:-$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")}" rev-parse --show-toplevel)}"
source "$REPO/scripts/slurm_e2e/config.sh"
source "$CONDA_BASE/etc/profile.d/conda.sh"

FORCE=0
TARGETS=()
for a in "$@"; do
  case "$a" in
    --force) FORCE=1 ;;
    hyp3|isce2|isce3|gmtsar) TARGETS+=("$a") ;;
    *) echo "unknown argument: $a (expected hyp3 isce2 isce3 gmtsar --force)" >&2; exit 2 ;;
  esac
done
[[ ${#TARGETS[@]} -eq 0 ]] && TARGETS=(hyp3 isce2 isce3 gmtsar)

declare -A PACKAGES=(
  [hyp3]="gdal pysolid pygrib cvxopt mintpy"
  [isce2]="gdal pysolid pygrib cvxopt mintpy isce2"
  [isce3]="gdal isce3 compass sardem dolphin snaphu burst2safe"
)
declare -A VERIFY=(
  [hyp3]="import insarhub, mintpy"
  [isce2]="import insarhub, mintpy, isce"
  [isce3]="import insarhub, isce3, compass, dolphin"
  [gmtsar]="import insarhub, mintpy"
)

env_exists() { conda env list --json | python3 -c "
import json, sys, pathlib
names = [pathlib.Path(p).name for p in json.load(sys.stdin)['envs']]
sys.exit(0 if '$1' in names else 1)"; }

install_insarhub() {   # editable install of this checkout into env $1
  conda run -n "$1" --no-capture-output python -m pip install -e "$REPO[test]"
}

build_conda_env() {
  local name="$1" pkgs="$2"
  conda create -y -n "$name" -c conda-forge --override-channels \
        "python=$PYTHON_VERSION" $pkgs
  install_insarhub "$name"
}

build_gmtsar_env() {
  local name="$1"
  if [[ ! -d "$GMTSAR_SRC/.git" ]]; then
    mkdir -p "$(dirname "$GMTSAR_SRC")"
    git clone https://github.com/gmtsar/gmtsar.git "$GMTSAR_SRC"
  fi
  # The installer creates the env itself; --conda-env keeps it from claiming
  # the name "gmtsar", which you may already use.
  ( cd "$GMTSAR_SRC" && python3 gmtsar/python/install.py \
        --system conda-linux-full --conda-env "$name" )
  conda install -y -n "$name" -c conda-forge mintpy
  install_insarhub "$name"
}

for backend in "${TARGETS[@]}"; do
  name="$ENV_PREFIX-$backend"
  echo "=== $name"
  if env_exists "$name"; then
    if [[ $FORCE -eq 1 ]]; then
      conda env remove -y -n "$name"
    else
      echo "    exists -- refreshing the editable install only (--force to rebuild)"
      install_insarhub "$name"
      conda run -n "$name" python -c "${VERIFY[$backend]}; print('    ok')"
      continue
    fi
  fi
  if [[ $backend == gmtsar ]]; then
    build_gmtsar_env "$name"
  else
    build_conda_env "$name" "${PACKAGES[$backend]}"
  fi
  conda run -n "$name" python -c "${VERIFY[$backend]}; print('    ok')"
done

if [[ " ${TARGETS[*]} " == *" gmtsar "* ]]; then
  # GMTSAR's tools are found through $GMTSAR/bin, which run_workflow.sbatch sets.
  PATH="$GMTSAR_SRC/bin:$PATH" conda run -n "$ENV_PREFIX-gmtsar" \
      bash -lc 'which p2p_processing || which p2p_processing.csh' \
    || { echo "GMTSAR built but p2p_processing is not on \$GMTSAR_SRC/bin" >&2; exit 1; }
fi
echo "done: ${TARGETS[*]}"
