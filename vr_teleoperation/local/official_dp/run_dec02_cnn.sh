#!/usr/bin/env bash
set -euo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
root=$(cd -- "$here/../../.." && pwd)
base="$root/vr_teleoperation/outputs/official_dp_20261202_only52"
epochs=${1:-7}
[[ $# -le 1 && ( $epochs == 7 || $epochs == 27 ) ]] || { echo "用法：bash $0 [7|27]" >&2; exit 2; }
run=$base
[[ $epochs != 27 ]] || run="${base}_27ep"
lock="$HOME/.cache/openarm-dp-field"
mkdir -p "$lock"
exec 9>>"$lock/motion-launch.lock"
if pgrep -u "$UID" -f '[p]ython[^ ]* .*dp_pilot/live_motion\.py' >/dev/null; then
    echo '请先按现场流程停臂、确认状态并正常退出真机面板，再启动训练。' >&2
    exit 1
fi
flock -n 9 || { echo '真机面板仍在运行；请先按现场流程停臂、确认状态并正常退出面板，再运行。' >&2; exit 1; }
[[ ! -e "$run" ]] || { echo "输出目录已存在，不重复启动或覆盖：$run" >&2; exit 1; }
if [[ $epochs == 7 ]]; then
    echo "准备今日 52 条的独立缓存（不复制之前的数据），然后从头训练官方 CNN。"
    "$root/.venv-dp/bin/python" -B "$here/prepare_dec02_only.py" "$base/data"
else
    printf '%s  %s\n' cb01cdef6685398006b23ce4a046959d4ef1d1674f0a9a3fc36b94a4afeaba88 "$base/data/manifest.json" | sha256sum -c -
    echo "复用同一 42/10 划分及连续窗口；从头训练 27 轮，不覆盖 7 轮版。"
fi
export OPENARM_COHORT_DATA="$base/data" OPENARM_OFFICIAL_CONFIG_NAME=openarm_hybrid OPENARM_SHOW_PROGRESS=1
bash "$here/train_offline.sh" "$run/cnn" task.dataset._target_=merged_dataset.DecemberOnlyDataset \
    task.dataset.pad_before=0 task.dataset.pad_after=0 training.resume=false "training.num_epochs=$epochs" \
    training.checkpoint_every=1 training.val_every=1 training.sample_every=6 training.tqdm_interval_sec=2
if [[ $epochs == 27 ]]; then
    export PYTHONPATH="$here:$root/vr_teleoperation/deps/official-dp-numba-0564:$root/openarm_v2/upstream/diffusion_policy"
    exec 8>>"$lock/verify.lock"
    flock 8
    "$root/.venv-dp/bin/python" -B "$here/check_merged_trial.py" dec02-cnn-27 --grasp
fi
