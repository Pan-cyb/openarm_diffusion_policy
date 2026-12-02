#!/usr/bin/env bash
# Use the authors' real-image Transformer workspace, not the local Route model.
set -euo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
root=$(cd -- "$here/../../.." && pwd)
run=${1:-"$root/vr_teleoperation/outputs/official_dp_20261128/transformer"}
export OPENARM_OFFICIAL_CONFIG_NAME=openarm_transformer
bash "$here/train_offline.sh" "$run"
export PYTHONPATH="$here:$root/vr_teleoperation/deps/official-dp-numba-0564:$root/openarm_v2/upstream/diffusion_policy"
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=2 MKL_NUM_THREADS=2
exec 8>>"$HOME/.cache/openarm-dp-field/verify.lock"
flock 8
py="$root/.venv-dp/bin/python"
"$py" -B "$here/evaluate_official.py" --checkpoint "$run/checkpoints/latest.ckpt" \
    --data "$root/vr_teleoperation/outputs/dp_20261128_202032/data" --out "$run/evaluation" > "$run/evaluation.log" 2>&1
"$py" -B "$here/recovery_offline.py" "$run/checkpoints/latest.ckpt" "$run/recovery.json" > "$run/recovery.log" 2>&1
