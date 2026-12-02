"""Materialize the audited December segments and pinned November cohort for offline DP."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import cv2
import numpy as np

BASE = Path(__file__).resolve().parents[3]
ROOT = Path("/media/pan/Expansion1/openarm_datasets/drawer_block")
OLD = BASE/"vr_teleoperation/outputs/dp_20261128_202032/data"
NEW = ROOT/"可用数据/20261202_训练副本"
VIEWS = ["global", "chest", "wrist_left", "wrist_right"]
HASHES = ["753628867fd81941dc96fd1b5df1c9c70d137190cec70735bb08617a048dd307",
          "2af1995a0bedcea304706857ebc13f6397e38348c789ec048ac7eba80010390b"]


def materialize(out):
    assert subprocess.check_output(["findmnt","-nro","UUID","-T",ROOT],text=True).strip() == "b8104161-e073-d644-a4b9-f4efbcfc1463"
    sources = [(p/"manifest.json").read_bytes() for p in (OLD, NEW)]
    assert [hashlib.sha256(x).hexdigest() for x in sources] == HASHES
    old, new = map(json.loads, sources)
    assert old["camera_order"] == new["camera_order"] == VIEWS and old["hz"] == new["hz"] == 10
    policy = json.loads((ROOT/"training_exclusions.json").read_text())
    cutoff = policy["cutoff_inclusive"]
    jobs = []
    for split, ids in old["split"].items():
        for i in ids:
            jobs.append((split, Path(old["source"])/"episodes"/str(i), OLD/f"ep{i}.npz",
                         old["episodes"][str(i)]["steps"], None))
    for n, e in enumerate(sorted(new["episodes"], key=lambda x:x["key"])):
        for seg in e["segments"]:
            jobs.append(("validation" if n%5 == 4 else "train", Path(e["source"]),
                         NEW/e["key"]/seg["file"],seg["stop_grid_row"]-seg["first_grid_row"],e["source_ns_columns"]))
    jobs.sort(key=lambda job: job[0])
    for _, ep, _, _, _ in jobs:
        session, i = ep.parents[1].name, ep.name
        assert ep.parents[2] == ROOT/"raw" and (session,int(i)) > (cutoff["session"],int(cutoff["episode_id"]))
        assert not any(r["session"] == session and (r["exclude_entire_session"] or i in r.get("excluded_episode_ids", []))
                       for r in policy["entries"])
    groups = [{j[1] for j in jobs if j[0]==split} for split in ("train","validation")]
    assert list(map(len,groups)) == [60,14] and not groups[0]&groups[1]
    out.mkdir(parents=True,exist_ok=False)
    steps = sum(j[3] for j in jobs)
    buffers = {k:np.lib.format.open_memmap(out/f"{k}.npy",mode="w+",dtype="u1" if k in VIEWS else "<f4",
               shape=(steps,54,96,3) if k in VIEWS else (steps,16)) for k in (*VIEWS,"qpos","action")}
    rows, offset = [], 0
    cv2.setNumThreads(1)
    with ThreadPoolExecutor(max_workers=6) as pool:
        for split,ep,npz,count,cols in jobs:
            with np.load(npz,allow_pickle=False) as z:
                ts = z["time_ns"]
                assert len(ts)==count and np.all(np.diff(ts)==100_000_000)
                for field,key in (("obs","qpos"),("action","action")):
                    a=z[field]
                    assert a.shape==(count,16) and np.isfinite(a).all()
                    buffers[key][offset:offset+count]=a
                if cols is None:
                    rgb=z["rgb"]
                    assert rgb.shape==(count,4,54,96,3) and rgb.dtype==np.uint8
                    for ci,k in enumerate(VIEWS):
                        buffers[k][offset:offset+count]=rgb[:,ci]
                else:
                    source=z["source_ns"]
                    assert np.all((ts[:,None]>=source)&(ts[:,None]-source<100_000_000))
                    timing = ep.parents[1]/"camera_timing"/f"episode_{ep.name}.jsonl"
                    digests = {(r["camera"],r["timestamp_ns"]):r["jpeg_sha256"] for line in timing.read_text().splitlines()
                               if (r:=json.loads(line)).get("event")=="frame"}
                    def decode(pair):
                        k,stamp=pair
                        path=ep/"cameras"/k/f"{stamp}.jpeg"
                        data=path.read_bytes()
                        if hashlib.sha256(data).hexdigest()!=digests[k,stamp]:
                            raise ValueError(f"JPEG hash mismatch: {path}")
                        img=cv2.imdecode(np.frombuffer(data,np.uint8),cv2.IMREAD_COLOR)
                        if img is None or img.shape!=(720,1280,3):
                            raise ValueError(str(path))
                        return cv2.resize(img,(96,54),interpolation=cv2.INTER_AREA)[:,:,::-1]
                    for k in VIEWS:
                        jobs_cam=[(k,int(stamp)) for stamp in source[:,cols.index(k)]]
                        for t,image in enumerate(pool.map(decode,jobs_cam)):
                            buffers[k][offset+t]=image
            offset+=count
            rows.append(dict(split=split,source=str(ep),segment=npz.name,end=offset))
            print(len(rows),"/",len(jobs),ep.parents[1].name,ep.name,npz.name,flush=True)
    for arr in buffers.values():
        arr.flush()
    (out/"manifest.json").write_text(json.dumps(dict(input_hashes=HASHES,camera_order=VIEWS,hz=10,
        segments=rows,split_rule="old split preserved; every fifth new demonstration held out before fitting"),indent=2))


if __name__ == "__main__":
    materialize(Path(sys.argv[1]))
