"""File-only deployment check on the archived CNN trial's first four seconds."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import time

import numpy as np
import torch
import yaml

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT/"vr_teleoperation/local/dp_pilot"))
from deployment_release import OFFICIAL_RUNS, new_release
from motion_arm import accept_target
from shadow import workbench_policy
from shadow_inputs import PERIOD_NS, VIEWS, decode_cameras, pack_snapshot

TRIAL = Path("/media/pan/Expansion1/openarm_datasets/diagnostics/dp_trials/motion-stop-1795871759134317599")


def check(arch, pool):
    release = new_release(arch)
    recorded = json.loads((TRIAL/"manifest.json").read_text())["deployment_release"]
    if recorded != new_release("cnn").record():
        raise ValueError("recording is not the pinned reference CNN trial")
    config = ROOT/"vr_teleoperation/upstream/dora-openarm-data-collection/.venv/lib/python3.12/site-packages/openarm_driver/configs/openarm_pedestal.yaml"
    limits = yaml.safe_load(config.read_text())["joint_limits"]
    device = "cuda"
    model = workbench_policy(release, device)
    rng = torch.Generator(device=device).manual_seed(724)
    with (TRIAL/"timeline.jsonl").open() as stream:
        obs = [r for line in stream if (r := json.loads(line))["kind"] == "observation"][:41]
    if len(obs) != 41:
        raise ValueError("incomplete four-second trial window")
    previous, rows = None, []
    for r in obs:
        t = r["anchor_ns"]
        jpg = {v:(r["camera_ns"][v], (TRIAL/v/f"{t}.jpg").read_bytes()) for v in VIEWS}
        start = time.perf_counter_ns()
        cams = decode_cameras(jpg, pool)
        arms = {s:(r["feedback_ns"][s], np.array(r["q_obs"][i:i+8], np.float32))
                for s,i in (("left",0),("right",8))}
        x, q = pack_snapshot(t, cams, arms)
        if previous is not None:
            pt, px, pq = previous
            pred = model.predict(np.array([pt,t], np.int64), np.stack((px,x)), np.stack((pq,q)), rng)[0]
            elapsed = time.perf_counter_ns()-start
            rejects = {}
            for side, sl in (("left", slice(0,8)), ("right", slice(8,16))):
                try:
                    # Isolate joint guards from timing; the wall-clock budget is reported separately.
                    accept_target(pred[sl], q[sl], np.array(limits[side+"_arm"]), t, t, side=side, arch=arch)
                except ValueError as exc:
                    rejects[side] = str(exc)
            rows.append(dict(anchor_ns=t, first_future_target=pred.tolist(), rejected=rejects,
                             decode_to_target_ms=elapsed/1e6))
        previous = (t,x,q)
    ms = [r["decode_to_target_ms"] for r in rows]
    return dict(arch=arch, trial=TRIAL.name, samples=len(rows), seed=724,
                checkpoint_sha256=release.checkpoint_sha256, would_reject=sum(bool(r["rejected"]) for r in rows),
                decode_to_target_p95_ms=float(np.percentile(ms,95)),
                at_least_one_period=sum(v >= PERIOD_NS/1e6 for v in ms), rows=rows,
                scope="fixed recorded feedback and images; no camera IPC, GUI, driver, motor or contact; offline only")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("arch", choices=OFFICIAL_RUNS)
    p.add_argument("--output", type=Path)
    a = p.parse_args()
    torch.set_num_threads(2)
    with ThreadPoolExecutor(4) as pool:
        result = check(a.arch, pool)
    if a.output:
        with a.output.open("x") as stream:
            json.dump(result, stream, indent=2, allow_nan=False)
    print(json.dumps({k:v for k,v in result.items() if k != "rows"}, indent=2))
