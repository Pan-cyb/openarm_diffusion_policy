#!/usr/bin/env bash
# A single offline training and evaluation job; never launch a robot process.
set -euo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
root=$(cd -- "$here/../../.." && pwd)
run="$root/vr_teleoperation/outputs/official_dp_20261128/baseline"
export OPENARM_OFFICIAL_CONFIG_NAME=openarm_hybrid
export OPENARM_OFFICIAL_CONFIG="$root/openarm_v2/upstream/diffusion_policy/diffusion_policy/config"
export OPENARM_COHORT_DATA="$root/vr_teleoperation/outputs/dp_20261128_202032/data"
export OPENARM_OFFICIAL_OUT="$run"
export PYTHONPATH="$here:$root/vr_teleoperation/deps/official-dp-numba-0564:$root/openarm_v2/upstream/diffusion_policy"
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=2 MKL_NUM_THREADS=2 PYTHONDONTWRITEBYTECODE=1
bash "$here/train_offline.sh" "$run"
exec 8>>"$HOME/.cache/openarm-dp-field/verify.lock"
flock 8
"$root/.venv-dp/bin/python" -B "$here/evaluate_official.py" \
    --checkpoint "$run/checkpoints/latest.ckpt" --data "$OPENARM_COHORT_DATA" --out "$run/evaluation" >"$run/evaluation.log" 2>&1
