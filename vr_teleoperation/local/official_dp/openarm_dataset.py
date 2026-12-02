"""OpenArm file-format and episode-split adapter for Stanford's image workspace."""
import copy
import hashlib
import json
from pathlib import Path

import numpy as np
import torch
from diffusion_policy.common.normalize_util import get_image_range_normalizer
from diffusion_policy.common.replay_buffer import ReplayBuffer
from diffusion_policy.common.sampler import SequenceSampler
from diffusion_policy.dataset.base_dataset import BaseImageDataset
from diffusion_policy.model.common.normalizer import LinearNormalizer, SingleFieldLinearNormalizer


VIEWS = ("global", "chest", "wrist_left", "wrist_right")
MANIFEST_SHA = "753628867fd81941dc96fd1b5df1c9c70d137190cec70735bb08617a048dd307"


class OpenArmDataset(BaseImageDataset):
    def __init__(self, dataset_path, horizon, n_obs_steps, pad_before, pad_after):
        path = Path(dataset_path)
        raw = (path / "manifest.json").read_bytes()
        if hashlib.sha256(raw).hexdigest() != MANIFEST_SHA:
            raise ValueError("Not the pinned 22-demonstration OpenArm cohort")
        manifest = json.loads(raw)
        split = manifest["split"]
        assert manifest["camera_order"] == list(VIEWS) and manifest["hz"] == 10
        ids = split["train"] + split["validation"]
        assert len(ids) == len(set(ids)) == 22 and split["validation"] == [7,12,17,22]
        arrays = {k: [] for k in (*VIEWS, "qpos", "action")}
        lengths = []
        for eid in ids:
            with np.load(path / f"ep{eid}.npz", allow_pickle=False) as z:
                rgb, qpos, action = z["rgb"], z["obs"], z["action"]
                assert rgb.shape == (len(qpos),4,54,96,3) and rgb.dtype == np.uint8
                assert qpos.shape == action.shape == (len(rgb),16)
                assert np.all(np.diff(z["time_ns"]) == 100_000_000)
                assert np.isfinite(qpos).all() and np.isfinite(action).all()
                for j, key in enumerate(VIEWS):
                    arrays[key].append(rgb[:,j])
                arrays["qpos"].append(qpos)
                arrays["action"].append(action)
                lengths.append(len(qpos))
        self.buffer = ReplayBuffer({"data":{k:np.concatenate(v) for k,v in arrays.items()},
                                    "meta":{"episode_ends":np.cumsum(lengths)}})
        self.train_end = sum(lengths[:len(split["train"])])
        self.mask = np.isin(ids, split["train"])
        self.horizon, self.n_obs_steps = horizon, n_obs_steps
        self.padding = dict(pad_before=pad_before, pad_after=pad_after)
        self.sampler = self._sampler(self.mask)

    def _sampler(self, mask):
        return SequenceSampler(self.buffer, self.horizon, episode_mask=mask, **self.padding)

    def get_validation_dataset(self):
        val = copy.copy(self)
        val.sampler = self._sampler(~self.mask)
        return val

    def get_normalizer(self, **kwargs):
        norm = LinearNormalizer()
        for k in ("qpos", "action"):
            norm[k] = SingleFieldLinearNormalizer.create_fit(self.buffer[k][:self.train_end])
        for k in VIEWS:
            norm[k] = get_image_range_normalizer()
        return norm

    def get_all_actions(self):
        return torch.from_numpy(self.buffer["action"][:self.train_end])

    def __len__(self):
        return len(self.sampler)

    def __getitem__(self, idx):
        seq = self.sampler.sample_sequence(idx)
        n = self.n_obs_steps
        obs = {k: torch.from_numpy(np.moveaxis(seq[k][:n],-1,1).copy()).float().div_(255)
               for k in VIEWS}
        obs["qpos"] = torch.from_numpy(seq["qpos"][:n])
        return dict(obs=obs, action=torch.from_numpy(seq["action"]))
