#!/usr/bin/env bash
set -euo pipefail

here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
case "${1:-model}" in
  model)
    if (( $# > 1 )); then echo "Usage: bash $0 model" >&2; exit 2; fi
    exec "$here/../upstream/dora-openarm-data-collection/.venv/bin/python" \
      "$here/neck_sim.py" --usb --ui
    ;;
  capture)
    if (( $# != 1 )); then echo "Usage: bash $0 capture" >&2; exit 2; fi
    exec bash "$here/run_webxr_real_pedestal.sh" --leader hand-delta \
      --hand-transport usb --fixed-task-start
    ;;
  model-wifi)
    if (( $# > 1 )); then echo "Usage: bash $0 model-wifi" >&2; exit 2; fi
    exec "$here/../upstream/dora-openarm-data-collection/.venv/bin/python" \
      "$here/neck_sim.py" --listen 10.42.0.1 --ui
    ;;
  capture-wifi)
    if (( $# != 1 )); then echo "Usage: bash $0 capture-wifi" >&2; exit 2; fi
    exec bash "$here/run_webxr_real_pedestal.sh" --leader hand-delta \
      --hand-transport wifi --fixed-task-start
    ;;
  check)
    exec python3 "$here/four_camera/quest_wear.py" \
      /home/pan/.local/opt/android-platform-tools-20261107/platform-tools/adb --check-only
    ;;
  link-check)
    shift
    exec python3 -B "$here/hand_link_check.py" "$@"
    ;;
  usb-check)
    shift
    exec python3 -B "$here/hand_usb_check.py" "$@"
    ;;
  -h|--help) echo "check：只读检查 Quest USB；link-check/usb-check：分别只测 Wi-Fi/USB；model（默认）和 capture：USB 手柄流；model-wifi/capture-wifi：显式 Wi-Fi 回退；capture 会开四相机和真机并要求现场 START。" ;;
  *) echo "Usage: bash $0 [check|model|capture|model-wifi|capture-wifi|link-check|usb-check]" >&2; exit 2 ;;
esac
