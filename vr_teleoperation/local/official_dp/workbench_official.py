"""Translate workbench observations to the authors' unmodified image policies."""
import numpy as np
import torch

from deployment_release import VIEWS, file_sha256
from evaluate_official import UPSTREAM_DEFAULT, load_official_policy
from shadow_inputs import PERIOD_NS


class OfficialPolicy:
    def __init__(self, release, device, warm=True):
        self.device = torch.device(device)
        if file_sha256(release.checkpoint) != release.checkpoint_sha256:
            raise ValueError("official checkpoint differs from the pinned deployment release")
        self.model, _, identity = load_official_policy(
            release.checkpoint, UPSTREAM_DEFAULT, self.device, release.checkpoint.parent.parent)
        expected = {"official-cnn": "DiffusionUnetHybridImagePolicy",
                    "official-transformer": "DiffusionTransformerHybridImagePolicy"}[release.arch]
        if (type(self.model).__name__ != expected or identity["selected_state_dict"] != "ema_model"
                or self.model.num_inference_steps != 8):
            raise ValueError("official architecture, EMA or inference steps differ from release")
        if warm:
            with np.load(release.demo, allow_pickle=False) as ep:
                s = slice(release.frame - 1, release.frame + 1)
                self.predict(ep["time_ns"][s], ep["rgb"][s], ep["obs"][s],
                             torch.Generator(device=self.device).manual_seed(0))

    @torch.inference_mode()
    def predict(self, stamps, rgb, qpos, generator):
        if (stamps.shape != (2,) or stamps.dtype != np.int64
                or int(stamps[1])-int(stamps[0]) != PERIOD_NS):
            raise ValueError("expected two consecutive 10 Hz anchors")
        if rgb.shape != (2, 4, 54, 96, 3) or rgb.dtype != np.uint8:
            raise ValueError("invalid four-view RGB history")
        if qpos.shape != (2, 16) or qpos.dtype != np.float32 or not np.isfinite(qpos).all():
            raise ValueError("invalid joint history")
        pixels = torch.from_numpy(rgb).to(self.device, torch.float32).div_(255)
        obs = {name: pixels[:, i].permute(0, 3, 1, 2).unsqueeze(0)
               for i, name in enumerate(VIEWS)}
        obs["qpos"] = torch.from_numpy(qpos).to(self.device).unsqueeze(0)
        self.model.kwargs["generator"] = generator
        result = self.model.predict_action(obs)
        # In these checkpoints action[:,0] is t. The workbench consumes t+1.
        future = result["action_pred"][0, 2:10].cpu().numpy()
        if future.shape != (8, 16) or not np.isfinite(future).all():
            raise ValueError("invalid official future prediction")
        return future
