#!/usr/bin/env bash
set -euo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
root=$(cd -- "$here/../../.." && pwd)
up="$root/openarm_v2/upstream/diffusion_policy"
config=${OPENARM_OFFICIAL_CONFIG_NAME:-openarm_hybrid}
[[ $config == openarm_hybrid || $config == openarm_transformer ]]
export OPENARM_OFFICIAL_CONFIG="$up/diffusion_policy/config"
export OPENARM_COHORT_DATA="${OPENARM_COHORT_DATA:-$root/vr_teleoperation/outputs/dp_20261128_202032/data}"
export OPENARM_OFFICIAL_OUT=${1:?new output directory required}
shift
[[ "$OPENARM_OFFICIAL_OUT" == /* && ! -e "$OPENARM_OFFICIAL_OUT" ]] || { echo 'use a new absolute output path'; exit 2; }
export PYTHONPATH="$here:$root/vr_teleoperation/deps/official-dp-numba-0564:$up"
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=2 MKL_NUM_THREADS=2 NUMBA_NUM_THREADS=1
export WANDB_MODE=disabled PYTHONDONTWRITEBYTECODE=1 HYDRA_FULL_ERROR=1
mkdir -p "$OPENARM_OFFICIAL_OUT" "$HOME/.cache/openarm-dp-field"
exec 8>>"$HOME/.cache/openarm-dp-field/verify.lock"
flock 8
cd "$OPENARM_OFFICIAL_OUT"
git -C "$up" rev-parse HEAD > upstream-commit.txt
[[ "$(cat upstream-commit.txt)" == 5ba07ac6661db573af695b419a7947ecb704690f ]]
"$root/.venv-dp/bin/python" -B "$up/train.py" --config-path "$here/config" --config-name "$config" "$@" --cfg job --resolve > resolved.yaml
if [[ ${OPENARM_SHOW_PROGRESS:-0} == 1 ]]; then
    "$root/.venv-dp/bin/python" -u -B "$up/train.py" --config-path "$here/config" --config-name "$config" "$@" 2>&1 | tee console.log
else
    exec "$root/.venv-dp/bin/python" -B "$up/train.py" --config-path "$here/config" --config-name "$config" "$@" > console.log 2>&1
fi
