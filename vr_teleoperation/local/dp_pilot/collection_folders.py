"""Build non-destructive human-facing views without changing raw session paths."""
import argparse
import json
import os
from pathlib import Path
import subprocess


ROOT = Path("/media/pan/Expansion1/openarm_datasets/drawer_block")
UUID = "b8104161-e073-d644-a4b9-f4efbcfc1463"
RUN = Path(__file__).resolve().parents[2] / "outputs/dp_20261128_202032"
CUTOFF = "real_20261201_220722"
GOOD, INBOX, ARCHIVE = "可用数据", "未分类", "已归档"


def link(dest, target):
    target = target.resolve(strict=True)
    if dest.is_symlink() and dest.resolve() == target:
        return
    if dest.exists() or dest.is_symlink():
        raise FileExistsError(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.symlink_to(os.path.relpath(target, dest.parent), target_is_directory=target.is_dir())


def organize():
    if subprocess.check_output(["findmnt", "-nro", "UUID", "-T", ROOT], text=True).strip() != UUID:
        raise ValueError("Expected Expansion dataset volume")
    manifest = json.loads((RUN / "data/manifest.json").read_text())
    source = Path(manifest["source"]).resolve(strict=True)
    raw = ROOT / "raw"
    if source.parent != raw or source.name != "real_20261128_202032":
        raise ValueError("Unexpected reference dataset")
    for model in ("cnn", "transformer"):
        other = json.loads((RUN / model / "input_manifest.json").read_text())
        if other["source"] != str(source) or other["split"] != manifest["split"]:
            raise ValueError(f"{model} cohort differs")
    split = manifest["split"]
    chosen = set(split["train"]) | set(split["validation"])
    if chosen != set(map(int, manifest["episodes"])) or len(chosen) != sum(map(len, split.values())):
        raise ValueError("Inconsistent split")
    jobs = []
    def add(dest, target):
        jobs.append((ROOT / dest, target))
    for kind, name in (("train", "训练集"), ("validation", "验证集")):
        for eid in split[kind]:
            ep = source / "episodes" / str(eid)
            for side in ("left", "right"):
                for stream in ("action", "obs"):
                    (ep / stream / "arms" / side / "state.parquet").resolve(strict=True)
            add(Path(GOOD) / name / f"{source.name}_ep{eid:03}", ep)
    for ep in (source / "episodes").iterdir():
        if ep.is_dir() and int(ep.name) not in chosen:
            add(Path(ARCHIVE) / "同批未入选" / f"{source.name}_ep{int(ep.name):03}", ep)
    for session in raw.glob("real_*"):
        if session != source and session.is_dir():
            category = Path(ARCHIVE) / "历史采集" if session.name <= CUTOFF else Path(INBOX)
            add(category / session.name, session)
    for name in ("archive", "unused"):
        add(Path(ARCHIVE) / name, ROOT / name)
    add(Path(ARCHIVE) / "历史排除规则.json", ROOT / "training_exclusions.json")
    # Validate every destination before publishing any views.
    for dest, target in jobs:
        target.resolve(strict=True)
        if (dest.exists() or dest.is_symlink()) and not (dest.is_symlink() and dest.resolve() == target.resolve()):
            raise FileExistsError(dest)
        for ancestor in dest.parents:
            if ancestor == ROOT:
                break
            if ancestor.is_symlink():
                raise ValueError(f"Refusing symlinked output folder: {ancestor}")
    return jobs


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    jobs = organize()
    if args.apply:
        for name in (GOOD, INBOX, ARCHIVE):
            (ROOT / name).mkdir(exist_ok=True)
        for dest, target in jobs:
            link(dest, target)
        assert all(dest.is_symlink() and dest.resolve(strict=True) == target.resolve(strict=True)
                   for dest, target in jobs)
    for name in (GOOD, INBOX, ARCHIVE):
        print(name, sum(dest.relative_to(ROOT).parts[0] == name for dest, _ in jobs),
              "已核对入口" if args.apply else "计划入口")
