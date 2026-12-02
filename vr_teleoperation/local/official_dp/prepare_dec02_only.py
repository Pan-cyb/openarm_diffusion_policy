"""Select only the 52 approved Dec 2 demonstrations from the verified image cache."""
import argparse
import hashlib
import json
from pathlib import Path

import numpy as np

OUTPUTS = Path(__file__).resolve().parents[2] / "outputs"
CACHE = OUTPUTS / "official_dp_20261202_merged74/data"
ROOT = Path("/media/pan/Expansion1/openarm_datasets/drawer_block")
DERIVED = ROOT / "可用数据/20261202_训练副本"
VIEWS = ("global", "chest", "wrist_left", "wrist_right")


def pinned(folder, sha):
    raw = (folder / "manifest.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != sha:
        raise ValueError(f"unexpected manifest: {folder}")
    return json.loads(raw)


def build(out=None):
    cache = pinned(CACHE, "312f2e224b76af6d515016efc44c80c856bd59e4543161ee1ac312b388bd2d07")
    approved = pinned(DERIVED, "2af1995a0bedcea304706857ebc13f6397e38348c789ec048ac7eba80010390b")
    rules = json.loads((ROOT/"training_exclusions.json").read_text())
    cutoff = rules["cutoff_inclusive"]
    expected = {}
    for i, e in enumerate(sorted(approved["episodes"], key=lambda x:x["key"])):
        ep = Path(e["source"])
        s = ep.parents[1].name
        assert ep.parents[2] == ROOT/"raw" and s.startswith("real_20261202_")
        assert (s,int(ep.name)) > (cutoff["session"],int(cutoff["episode_id"]))
        assert not any(r["session"]==s and (r["exclude_entire_session"] or ep.name in r.get("excluded_episode_ids",[])) for r in rules["entries"])
        for seg in e["segments"]:
            expected[e["source"], seg["file"]] = ("validation" if i%5==4 else "train",
                seg["stop_grid_row"]-seg["first_grid_row"], DERIVED/e["key"]/seg["file"])
    rows, copies = [], []
    start = end = 0
    for r in cache["segments"]:
        key = r["source"], r["segment"]
        if key in expected:
            split, length, source = expected.pop(key)
            assert r["end"]-start == length and r["split"]==split
            copies.append((start,r["end"],end,source))
            end += length
            rows.append(dict(r, end=end))
        start = r["end"]
    assert not expected and len(rows)==64 and end==15368
    for split,n in (("train",42),("validation",10)):
        assert len({r["source"] for r in rows if r["split"]==split})==n
    print("仅 2026-12-02：42 条训练 / 10 条验证；64 个独立片段，15,368 个采样点。",flush=True)
    if out is None:
        return
    out.mkdir(parents=True,exist_ok=False)
    for k in (*VIEWS,"qpos","action"):
        src = np.load(CACHE/f"{k}.npy",mmap_mode="r",allow_pickle=False)
        assert len(src)==start
        dst = np.lib.format.open_memmap(out/f"{k}.npy",mode="w+",dtype=src.dtype,shape=(end,*src.shape[1:]))
        for lo,hi,offset,ref in copies:
            segment = src[lo:hi]
            if k in ("qpos","action"):
                with np.load(ref,allow_pickle=False) as z:
                    assert np.array_equal(segment,z["obs" if k=="qpos" else k])
            dst[offset:offset+hi-lo] = segment
        dst.flush()
    (out/"manifest.json").write_text(json.dumps(dict(cohort="20261202-only",hz=10,camera_order=VIEWS,segments=rows),indent=2))


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("output",type=Path,nargs="?")
    build(p.parse_args().output)
