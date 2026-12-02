"""Index a day's fixed-start captures without moving episodes or assigning splits."""
import argparse
from collections import Counter
import json
from pathlib import Path
import subprocess
import sys

import cv2
import numpy as np
import pyarrow.parquet as pq
import yaml

from collection_folders import ROOT, UUID, link

LOCAL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LOCAL))
sys.path.insert(0, str(LOCAL / "four_camera"))
from four_camera import fixed_start
from verify_dataset import NAMES, validate_payload


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def inspect(session, eid, contract, *, derived=None):
    ep = session / "episodes" / str(eid)
    require(contract["collection_mode"] == "real" and contract["mock"] is False
            and contract["synthetic_arms"] is False
            and contract["fixed_task_start"] == fixed_start.contract()
            and contract["arm_gravity"]["max_percent"] == 100, "采集配置不符")
    proof = json.loads((session / f"fixed_start/episode_{eid}.json").read_text())
    require(proof["status"] == "fixed_ready" and proof["episode_number"] == eid, "固定起点未确认")
    rows = [json.loads(line) for line in (session / f"camera_timing/episode_{eid}.jsonl").read_text().splitlines()]
    require(rows[0]["event"] == "start" and rows[-1]["command"] == "success", "录制提交边界不完整")
    begin = rows[0]["command_metadata"]["episode_start_timestamp_ns"]
    end, = [r for r in rows if r["event"] == "end_counts"]
    clocks, joints, samples = {}, {}, []
    for cam in NAMES:
        frames = [r for r in rows if r.get("event") == "frame" and r["camera"] == cam]
        ts = np.array([r["timestamp_ns"] for r in frames], np.int64)
        clocks[cam] = ts
        folder = ep / "cameras" / cam
        require(len(ts) >= 2 and len(ts) == end["counts"][cam] and
                set(ts) == {int(p.stem) for p in folder.glob("*.jpeg")}, f"{cam} 图像缺失或计数不符")
        require(np.all(np.diff([r["source_sequence"] for r in frames]) == 1), f"{cam} 源帧号不连续")
        require(all(r["image_transform"] == ("identity-v1" if cam == "chest" else "rot180-v1")
                    and r.get("image_transform_lossless") is True for r in frames), f"{cam} 图像方向配置不符")
        for i in np.unique(np.linspace(0, len(ts)-1, 5, dtype=int)):
            buf = (folder / f"{ts[i]}.jpeg").read_bytes()
            validate_payload(buf, frames[i], require_hash=True)
            gray = cv2.imdecode(np.frombuffer(buf, np.uint8), cv2.IMREAD_GRAYSCALE)
            require(gray is not None and gray.shape == (720, 1280) and gray.mean() >= 5, f"{cam} 图像抽检失败")
            samples.append(int(ts[i]))
    for side in ("left", "right"):
        for kind in ("obs", "action"):
            key = f"{kind}/{side}"
            table = pq.read_table(ep / key.split("/")[0] / "arms" / side / "state.parquet")
            clocks[key] = table["timestamp"].cast("int64").to_numpy()
            raw_q = np.asarray(table["qpos"].to_pylist())
            if derived is not None and kind == "action":
                clocks[key], raw_q = derived.order(key, clocks[key], raw_q)
            q = joints[key] = raw_q.astype(np.float32)
            require(q.shape == (len(clocks[key]), 8) and q.size > 0 and np.isfinite(q).all(), f"{key} 关节数据异常")
        require(not np.any((np.ptp(joints["obs/"+side], axis=0) < 1e-8) &
                           (np.ptp(joints["action/"+side], axis=0) > .05)), f"{side} 反馈冻结")
    for key, ts in clocks.items():
        require(len(ts) >= 2 and np.all(np.diff(ts) > 0) and begin <= ts[0] <= ts[-1] <= end["episode_end_timestamp_ns"],
                f"{key} 流时间范围异常")
    grid = np.arange(max(ts[0] for ts in clocks.values()), min(ts[-1] for ts in clocks.values())+1, 100_000_000)
    require(len(grid) >= 10 and list(grid[:2]) == proof["detail"]["anchors_ns"], "训练起点时刻不符或时长不足")
    ages, indices = {}, {}
    valid = np.ones(len(grid), dtype=bool)
    for key, ts in clocks.items():
        idx = np.searchsorted(ts, grid, side="right") - 1
        indices[key] = idx
        valid &= (grid-ts[idx] < 100_000_000)
        ages[key] = round(float(np.max(grid-ts[idx])) / 1e6, 3)
        if key in joints:
            require(all(fixed_start.in_pose(key.split("/")[1], q) for q in joints[key][idx[:2]]), f"{key} 起点超差")
    stale = [f"{key} {v:.1f} ms" for key, v in ages.items() if v >= 100]
    if derived is None:
        require(not stale, "10 Hz 采样过期：" + ", ".join(stale))
    else:
        require(valid[:2].all(), "固定起点的前两帧不能裁剪")
        derived.save(ep, grid, valid, clocks, joints, indices)
    return dict(steps=len(grid), max_age_ms=ages, image_samples=len(samples),
                camera_frames={k:len(clocks[k]) for k in NAMES})


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("day")
    args = ap.parse_args()
    import datetime
    day = datetime.datetime.strptime(args.day, "%Y%m%d").strftime("%Y%m%d")
    require(subprocess.check_output(["findmnt", "-nro", "UUID", "-T", ROOT], text=True).strip() == UUID, "外盘未挂载")
    raw = ROOT / "raw"
    rules = json.loads((ROOT/"training_exclusions.json").read_text())
    cutoff = rules["cutoff_inclusive"]
    report = dict(day=day, scope="raw index; all stream timelines, two fixed anchors; five JPEG samples per camera; no visual task acceptance or split",
                  empty_sessions=[], episodes=[])
    jobs = []
    report_file = ROOT / "curation" / f"{day}_采集索引.json"
    require(not report_file.exists(), "已有索引；不要覆盖")
    for d in sorted(raw.glob("real_"+day+"_*")):
        meta = yaml.safe_load((d/"metadata.yaml").read_text()) if (d/"metadata.yaml").is_file() else {}
        saved = {int(r["id"]):r["success"] for r in meta.get("episodes", [])}
        observed = {int(p.name) for p in (d/"episodes").glob("[0-9]*") if p.is_dir()}
        if not saved and not observed:
            report["empty_sessions"].append(d.name)
        for i in sorted(set(saved) | observed):
            rec = dict(session=d.name, episode=i, marked_success=saved.get(i), present=i in observed)
            try:
                require(saved.get(i) is True, "录制标记失败" if i in saved else "未提交的条目")
                require(i in observed, "成功记录缺少原始目录")
                require((d.name, i) > (cutoff["session"], int(cutoff["episode_id"])) and not any(
                    r["session"] == d.name and (r["exclude_entire_session"] or str(i) in r.get("excluded_episode_ids", []))
                    for r in rules["entries"]), "历史训练排除")
                rec.update(inspect(d, i, meta["capture_contract"]))
                rec["status"] = "可用数据"
            except (OSError, KeyError, ValueError, IndexError) as exc:
                rec.update(status="未分类", reason=str(exc))
            if i in observed:
                dest = ROOT / rec["status"] / (day+"_未划分" if rec["status"] == "可用数据" else day+"_待复核") / f"{d.name}_ep{i:03}"
                jobs.append((dest, d/"episodes"/str(i)))
            report["episodes"].append(rec)
            print(d.name, i, rec["status"], rec.get("reason",""), flush=True)
    require(bool(report["episodes"]), "没有当日条目")
    for dest, target in jobs:
        require(not any(p.is_symlink() for p in dest.parents), f"输出父目录为符号链接：{dest}")
        require(not dest.exists() and not dest.is_symlink() or dest.is_symlink() and dest.resolve()==target.resolve(), f"入口冲突：{dest}")
    for dest, target in jobs:
        link(dest, target)
        require(dest.resolve(strict=True) == target.resolve(strict=True), "链接验证失败")
    report["counts"] = dict(Counter(r["status"] for r in report["episodes"]))
    with report_file.open("x") as f:
        json.dump(report, f, indent=2, ensure_ascii=False)
    print(report["counts"], report_file)


if __name__ == "__main__":
    main()
