"""Compare the official EMA model on the archived CNN trial, never sending commands."""
import argparse
import json
from pathlib import Path
import sys
import time

import numpy as np
import torch
import yaml
from evaluate_official import load_official_policy

ROOT = Path(__file__).resolve().parents[3]
DIAG = ROOT/"reports/2026-11-28-pdff-session"
sys.path.insert(0, str(DIAG))
from diagnose_chunk import TRIAL, SEEDS, STEPS, live_movie, fk_fn, new_release, policy_step, accept_target


@torch.inference_mode()
def run(checkpoint, out):
    if out.exists():
        raise FileExistsError(out)
    rel = new_release("cnn")
    assert json.loads((TRIAL/"manifest.json").read_text())["deployment_release"] == rel.record()
    frames, feedback = live_movie()
    with np.load(rel.demo) as ep:
        recorded_q = ep["obs"]
    fk = fk_fn()
    goal = fk(recorded_q[1+np.flatnonzero(recorded_q[1:,7]<.4)[0]])
    cfg = yaml.safe_load((ROOT/"vr_teleoperation/upstream/dora-openarm-data-collection/.venv/lib/python3.12/site-packages/openarm_driver/configs/openarm_pedestal.yaml").read_text())
    limits = np.vstack([cfg["joint_limits"][s+"_arm"] for s in ("left", "right")])
    device = torch.device("cuda:0")
    policy, _, identity = load_official_policy(checkpoint, ROOT/"openarm_v2/upstream/diffusion_policy", device, out.parent)
    val = json.loads((out.parent/"evaluation/evaluation.json").read_text())
    assert identity["loaded_policy_sha256"] == val["identity"]["ema_state_sha256"]
    prior = json.loads((DIAG/"chunk_trial_raw.json").read_text())
    assert prior["seeds"] == list(SEEDS) and prior["trial"] == TRIAL.name
    cases = {}
    warm_ms = []
    for start in (1,21):
        origin = fk(feedback[start])
        axis = (goal-origin)/np.linalg.norm(goal-origin)
        for prefix in (1,2,4,6):
            rows = []
            for seed in SEEDS:
                history = feedback[start-1:start+1].copy()
                violations = 0
                for tick in range(STEPS):
                    if tick % prefix == 0:
                        torch.manual_seed(seed+1000*tick)
                        pix = torch.from_numpy(frames[start+tick-1:start+tick+1]).to(device).float().div_(255)
                        obs = {v:pix[:,j].permute(0,3,1,2).unsqueeze(0) for j,v in enumerate(rel.manifest["camera_order"])}
                        obs["qpos"] = torch.from_numpy(history).to(device).unsqueeze(0)
                        torch.cuda.synchronize()
                        tic = time.perf_counter()
                        ret = policy.predict_action(obs)
                        torch.cuda.synchronize()
                        warm_ms.append((time.perf_counter()-tic)*1000)
                        # Official action[0] corresponds to the latest observation t;
                        # the first unexpired point in this 10 Hz idealization is t+1.
                        plan = ret["action"][0,1:1+prefix].cpu().numpy()
                        assert plan.shape == (prefix,16) and np.isfinite(plan).all()
                    target, q = plan[tick%prefix], history[-1].astype(float)
                    try:
                        for s, sl in (("left",slice(0,8)),("right",slice(8,16))):
                            accept_target(target[sl],q[sl],limits[sl],1,1,side=s)
                    except ValueError:
                        violations += 1
                    for _ in range(7):
                        q = np.r_[policy_step(q[:8],target[:8],.1/7),policy_step(q[8:],target[8:],.1/7)]
                    history = np.stack((history[1],q.astype(np.float32)))
                end = fk(history[1])
                rows.append(dict(seed=seed, closer_cm=float(np.linalg.norm(goal-origin)-np.linalg.norm(goal-end)),
                                 forward_cm=float((end-origin)@axis), guard_reject_ticks=violations))
            cases[f"trial{start}/{prefix}"] = rows
            print(start,prefix,"median closer (cm)",np.median([r["closer_cm"] for r in rows]),
                  "would reject",sum(r["guard_reject_ticks"] for r in rows), flush=True)
    out.write_text(json.dumps(dict(trial=TRIAL.name, identity=identity["ema_state_sha256"], cases=cases,
                                   prior=str(DIAG/"chunk_trial_raw.json"),
                                   batch1_predict_ms={"n":len(warm_ms)-1,
                                     "median":float(np.median(warm_ms[1:])),
                                     "p95":float(np.percentile(warm_ms[1:],95))},
                                   scope="fixed real movie, recursive ideal feedback, counted but not enforced guards; no robot success claim"),
                              indent=2, allow_nan=False))


if __name__ == "__main__":
    p=argparse.ArgumentParser()
    p.add_argument("checkpoint",type=Path)
    p.add_argument("out",type=Path)
    a=p.parse_args()
    torch.set_num_threads(2)
    run(a.checkpoint,a.out)
