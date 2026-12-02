"""Reuse the official-cohort adapter with a separate, mmap-backed 74-demo dataset."""
import json
from pathlib import Path
import numpy as np
from openarm_dataset import OpenArmDataset, ReplayBuffer, VIEWS


class MergedDataset(OpenArmDataset):
    group_sizes = (60, 14)

    def __init__(self,dataset_path,horizon,n_obs_steps,pad_before,pad_after):
        path=Path(dataset_path)
        m=json.loads((path/"manifest.json").read_text())
        rows=m["segments"]
        assert m["camera_order"]==list(VIEWS) and m["hz"]==10
        mask=np.array([r["split"]=="train" for r in rows])
        groups=[{r["source"] for r in rows if r["split"]==s} for s in ("train","validation")]
        assert tuple(map(len,groups))==self.group_sizes and not groups[0]&groups[1]
        assert np.all(mask[:mask.sum()]) and not mask[mask.sum():].any()
        ends=np.array([r["end"] for r in rows])
        assert np.all(np.diff(np.r_[0,ends])>0)
        # Torch accepts writable views; copy-on-write keeps the disk cache immutable.
        arrays={k:np.load(path/f"{k}.npy",mmap_mode="c",allow_pickle=False) for k in (*VIEWS,"qpos","action")}
        assert all(len(a)==ends[-1] for a in arrays.values())
        self.buffer=ReplayBuffer({"data":arrays,"meta":{"episode_ends":ends}})
        self.train_end=ends[mask.sum()-1]
        self.mask=mask
        self.horizon,self.n_obs_steps=horizon,n_obs_steps
        # Full, continuous windows only; don't manufacture padding next to gaps.
        assert pad_before==pad_after==0
        self.padding=dict(pad_before=0,pad_after=0)
        self.sampler=self._sampler(mask)


class DecemberOnlyDataset(MergedDataset):
    group_sizes = (42, 10)

    def __init__(self, dataset_path, horizon, n_obs_steps, pad_before, pad_after):
        m = json.loads((Path(dataset_path)/"manifest.json").read_text())
        if m.get("cohort") != "20261202-only" or not all(
                Path(r["source"]).parent.parent.name.startswith("real_20261202_")
                for r in m["segments"]):
            raise ValueError("expected only December 2 demonstrations")
        super().__init__(dataset_path, horizon, n_obs_steps, pad_before, pad_after)
