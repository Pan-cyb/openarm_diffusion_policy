"""Offline paired comparison on evenly spaced held-out anchors; no robot I/O."""
import argparse
import json
from pathlib import Path

import numpy as np
import torch
import yaml
from evaluate_official import UPSTREAM_DEFAULT, VIEWS, load_official_policy

OUT = Path(__file__).resolve().parents[2]/"outputs"
RUN = OUT/"official_dp_20261202_merged74"
CFG = OUT.parent/"upstream/dora-openarm-data-collection/.venv/lib/python3.12/site-packages/openarm_driver/configs/openarm_pedestal.yaml"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model",choices=["cnn","transformer","old-cnn","dec02-cnn","dec02-cnn-27"])
    parser.add_argument("--grasp",action="store_true",help="December held-out left-gripper closing transitions")
    args=parser.parse_args()
    path=RUN/"data"
    rows=json.loads((path/"manifest.json").read_text())["segments"]
    buf={k:np.load(path/f"{k}.npy",mmap_mode="r") for k in (*VIEWS,"qpos","action")}
    by_source={}
    closing={}
    first=0
    for r in rows:
        last=r["end"]
        if r["split"]=="validation":
            by_source.setdefault(r["source"],[]).extend(range(first+1,last-8))
            if args.grasp and "real_20261202_" in r["source"] and r["source"] not in closing:
                grip=buf["action"][first:last,7]
                closed=grip < (np.pi/4-.15)
                crossings=np.flatnonzero((~closed[:-2]) & closed[1:-1] & closed[2:])+1
                if len(crossings):
                    t=first+int(crossings[0])
                    closing[r["source"]]=list(range(max(first+1,t-6),min(last-8,t+4)))
        first=last
    assert len(by_source)==14
    anchors=[]; labels=[]
    for src, options in by_source.items():
        if args.grasp:
            options=closing.get(src,[])
            if not options:
                continue
        picks=np.linspace(0,len(options)-1,min(24,len(options)),dtype=int)
        anchors.extend(options[i] for i in picks)
        labels.extend([Path(src).parents[1].name[5:13]]*len(picks))
    longer=OUT/"official_dp_20261202_only52_27ep"
    ck=({"old-cnn":OUT/"official_dp_20261128/baseline","dec02-cnn":OUT/"official_dp_20261202_only52/cnn",
         "dec02-cnn-27":longer/"cnn"}.get(args.model,RUN/args.model))/"checkpoints/latest.ckpt"
    device=torch.device("cuda")
    torch.set_num_threads(2)
    policy,_,identity=load_official_policy(ck,UPSTREAM_DEFAULT,device,RUN)
    pred=[]
    torch.manual_seed(724)
    with torch.inference_mode():
        for start in range(0,len(anchors),8):
            idx=np.array(anchors[start:start+8])[:,None]+np.array([-1,0])
            obs={k:torch.from_numpy(buf[k][idx]).permute(0,1,4,2,3).to(device,torch.float32)/255 for k in VIEWS}
            obs["qpos"]=torch.from_numpy(buf["qpos"][idx]).to(device)
            pred.extend(policy.predict_action(obs)["action_pred"][:,2:10].cpu().numpy())
    pred=np.stack(pred)
    assert np.isfinite(pred).all()
    ids=np.asarray(anchors)
    truth=buf["action"][ids[:,None]+np.arange(1,9)]
    hold=buf["qpos"][ids,None,:]
    limits=yaml.safe_load(CFG.read_text())["joint_limits"]
    joint_limits=np.vstack((limits["left_arm"],limits["right_arm"]))
    bounds=np.tile([.65 if args.model!="transformer" else .35]*7+[1.05],2)
    if args.model=="transformer": bounds[4]=.50
    blocked=((abs(pred[:,0]-hold[:,0])>bounds)|(pred[:,0]<joint_limits[:,0])|(pred[:,0]>joint_limits[:,1])).any(axis=1)
    arms=[*range(7),*range(8,15)]
    summary={}
    for label in sorted(set(labels)):
        m=np.array(labels)==label
        d=abs(pred[m]-truth[m])
        summary[label]=dict(n=int(m.sum()),arm_first_mae_rad=float(d[:,0,arms].mean()),
            arm_8step_mae_rad=float(d[:,:,arms].mean()),gripper_8step_mae_rad=float(d[:,:,[7,15]].mean()),
            hold_arm_8step_mae_rad=float(abs(hold[m]-truth[m])[:,:,arms].mean()),
            gate_reject_first=int(blocked[m].sum()))
        if args.grasp:
            open_truth=truth[m,0,7] >= np.pi/4-.15
            pred_closed=pred[m,0,7] < np.pi/4-.15
            summary[label].update(demos=len(closing), left_gripper_first_mae_rad=float(d[:,0,7].mean()),
                still_open=int(open_truth.sum()), predicted_closed_while_open=int((open_truth & pred_closed).sum()),
                actually_closing=int((~open_truth).sum()), predicted_open_while_closing=int((~open_truth & ~pred_closed).sum()))
    result=dict(scope="paired open-loop sample only; seed 724; up to 24 anchors per held-out demonstration",
                model=args.model,weights=identity["selected_state_dict"],groups=summary)
    if args.grasp:
        result["scope"]="December held-out first sustained left command crossing pi/4 - 0.15 rad per trajectory; nearby open-loop anchors; not contact evidence"
    folder=OUT/"official_dp_20261202_only52" if args.model=="dec02-cnn" or args.grasp else RUN
    if args.model=="dec02-cnn-27":
        folder=longer
    (folder/f"offline_trial_{args.model}{'_grasp' if args.grasp else ''}.json").write_text(json.dumps(result,indent=2))
    print(result)
    if args.model=="dec02-cnn-27" and args.grasp:
        prior=json.loads((OUT/"official_dp_20261202_only52/offline_trial_dec02-cnn_grasp.json").read_text())["groups"]["20261202"]
        current=summary["20261202"]
        assert (prior["still_open"],prior["demos"],prior["n"])==(current["still_open"],current["demos"],current["n"])
        print(f"示范仍开、模型已预测闭合（离线）：7 轮 {prior['predicted_closed_while_open']}/{prior['still_open']}，"
              f"27 轮 {current['predicted_closed_while_open']}/{current['still_open']}。")


if __name__=="__main__":
    main()
