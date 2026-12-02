#!/usr/bin/env bash
set -euo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
root=$(cd -- "$here/../../.." && pwd)
run=${1:?new absolute run directory required}
[[ $run == /* && ! -e $run ]]
mkdir -p "$run"
data="$run/data"
"$root/vr_teleoperation/upstream/dora-openarm-data-collection/.venv/bin/python" -B "$here/prepare_merged.py" "$data" >"$run/prepare.log" 2>&1
for model in cnn transformer; do
    config=openarm_hybrid
    if [[ $model == transformer ]]; then config=openarm_transformer; fi
    OPENARM_OFFICIAL_CONFIG_NAME=$config bash "$here/train_offline.sh" "$run/$model" \
        "task.dataset_path=$data" task.dataset._target_=merged_dataset.MergedDataset \
        task.dataset.pad_before=0 task.dataset.pad_after=0 training.num_epochs=6 \
        training.checkpoint_every=1 training.val_every=1 training.sample_every=5
    [[ -s "$run/$model/checkpoints/latest.ckpt" ]]
done
