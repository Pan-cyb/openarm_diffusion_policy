"""Make read-back verified, gap-separated 10 Hz training views; never edit raw."""
import argparse
import datetime
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import yaml

from index_capture_day import NAMES, ROOT, UUID, inspect, require

PERIOD = 100_000_000
WINDOW = 16


class Derived:
    def __init__(self, folder):
        self.folder = folder
        self.reorders = {}

    def order(self, key, ts, q):
        bad = np.flatnonzero(np.diff(ts) <= 0)
        if not len(bad):
            return ts, q
        require(len(bad) == 1, f"{key}: multiple inversions")
        i = int(bad[0])
        gap = int(ts[i] - ts[i+1])
        require(0 < gap <= 3_000_000 and np.array_equal(q[i], q[i+1]),
                f"{key}: not the verified identical-target inversion")
        order = np.arange(len(ts))
        order[i:i+2] = [i+1, i]
        require(np.all(np.diff(ts[order]) > 0), f"{key}: non-local inversion")
        self.reorders[key] = dict(row=i, before_ns=ts[i:i+2].tolist())
        return ts[order], q[order]

    def save(self, ep, grid, valid, clocks, joints, indices):
        out = self.folder
        out.mkdir()
        self.skipped = np.flatnonzero(~valid).tolist()
        self.length = len(grid)
        self.segments = []
        edges = np.flatnonzero(np.diff(np.r_[False, valid, False])).reshape(-1, 2)
        for number, (lo, hi) in enumerate(edges):
            lo, hi = int(lo), int(hi)
            sl = slice(lo, hi)
            def paired(kind):
                return np.concatenate([joints[k][indices[k][sl]] for k in
                                       (kind+"/left", kind+"/right")], axis=1)
            stamps = np.stack([clocks[k][indices[k][sl]] for k in clocks], axis=1)
            filename = f"segment_{number:02}.npz"
            np.savez_compressed(out/filename, time_ns=grid[sl], source_ns=stamps,
                                obs=paired("obs"), action=paired("action"))
            with np.load(out/filename, allow_pickle=False) as z:
                age = z["time_ns"][:, None]-z["source_ns"]
                require(np.array_equal(z["time_ns"], grid[sl]) and
                        np.all(np.diff(z["time_ns"]) == PERIOD) and
                        np.all((age >= 0) & (age < PERIOD)), "derived timing verification failed")
                for kind in ("obs", "action"):
                    require(z[kind].shape == (hi-lo, 16) and np.array_equal(z[kind], paired(kind)),
                            "derived joint verification failed")
                require(np.array_equal(z["source_ns"], stamps), "source mapping verification failed")
            self.segments.append(dict(file=filename, first_grid_row=lo, stop_grid_row=hi,
                                      full_windows_16=max(0,hi-lo-WINDOW+1)))
        self.columns = list(clocks)
        require(sum(s["stop_grid_row"]-s["first_grid_row"] for s in self.segments)
                == len(grid)-len(self.skipped), "segment coverage mismatch")
        require(any(s["full_windows_16"] for s in self.segments), f"{ep}: no full training window")


def run(day):
    day = datetime.datetime.strptime(day, "%Y%m%d").strftime("%Y%m%d")
    require(subprocess.check_output(["findmnt","-nro","UUID","-T",ROOT], text=True).strip() == UUID,
            "unexpected volume")
    inventory = json.loads((ROOT/"curation"/f"{day}_采集索引.json").read_text())
    rules = json.loads((ROOT/"training_exclusions.json").read_text())
    cutoff = rules["cutoff_inclusive"]
    dest = ROOT/"可用数据"/f"{day}_训练副本"
    require(not dest.exists() and not dest.is_symlink(), "refusing to overwrite existing training view")
    report = dict(hz=10, camera_order=list(NAMES), split=None, episodes=[])
    with TemporaryDirectory(dir=dest.parent, prefix=".derive-") as scratch:
        stage = Path(scratch)/"dataset"
        stage.mkdir()
        for r in inventory["episodes"]:
            if not (r["present"] and r["marked_success"] is True):
                continue
            name, i = r["session"], r["episode"]
            session = ROOT/"raw"/name
            require(name.startswith("real_"+day+"_") and Path(name).name == name
                    and type(i) is int and (name,i) > (cutoff["session"],int(cutoff["episode_id"]))
                    and not any(x["session"] == name and (x["exclude_entire_session"] or
                                str(i) in x.get("excluded_episode_ids", [])) for x in rules["entries"]),
                    "excluded or invalid episode")
            meta = yaml.safe_load((session/"metadata.yaml").read_text())
            require(any(int(e["id"]) == i and e["success"] is True for e in meta["episodes"]),
                    "episode is no longer successful")
            key = f"{name}_ep{i:03}"
            view = Derived(stage/key)
            inspect(session, i, meta["capture_contract"], derived=view)
            report["episodes"].append(dict(key=key, source=str(session/"episodes"/str(i)),
                source_ns_columns=view.columns, original_steps=view.length,
                omitted_grid_rows=view.skipped, action_reorders=view.reorders, segments=view.segments))
            print(key, "verified", flush=True)
        require(bool(report["episodes"]), "no candidates")
        (stage/"manifest.json").write_text(json.dumps(report, indent=2))
        stage.rename(dest)
    return dest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day")
    print(run(parser.parse_args().day))
