#!/usr/bin/env python3
"""Evaluate an official Diffusion Policy checkpoint on the fixed OpenArm split.

This is an offline evaluator. It only reads a prepared dataset and checkpoint;
it does not import the OpenArm deployment stack or open robot interfaces.
"""

import argparse
import hashlib
import json
import math
from pathlib import Path
import subprocess
import sys
import time

import dill
import hydra
import numpy as np
from omegaconf import OmegaConf
import torch


UPSTREAM_DEFAULT = Path(
    "/home/pan/openarm_diffusion_policy/openarm_v2/upstream/diffusion_policy"
)
VIEWS = ("global", "chest", "wrist_left", "wrist_right")
TRAIN_IDS = (0, 4, 5, 6, 8, 9, 10, 11, 13, 14, 15, 16, 18, 19, 20, 21, 23, 24)
VALIDATION_IDS = (7, 12, 17, 22)
EVAL_SEEDS = (724, 725, 726)
OBS_STEPS = 2
FUTURE_STEPS = 8
JOINT_NAMES = tuple(
    [f"left_J{i}" for i in range(1, 8)]
    + ["left_gripper"]
    + [f"right_J{i}" for i in range(1, 8)]
    + ["right_gripper"]
)
ARM_INDICES = np.array([*range(7), *range(8, 15)])
GRIP_INDICES = np.array([7, 15])


def sha256_file(path, chunk_size=4 * 1024 * 1024):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def state_dict_sha256(state):
    digest = hashlib.sha256()
    for key in sorted(state):
        value = state[key]
        digest.update(key.encode())
        if not isinstance(value, torch.Tensor):
            digest.update(repr(value).encode())
            continue
        tensor = value.detach().cpu().contiguous()
        digest.update(str(tensor.dtype).encode())
        digest.update(str(tuple(tensor.shape)).encode())
        digest.update(tensor.reshape(-1).view(torch.uint8).numpy().tobytes())
    return digest.hexdigest()


def subset_state_sha256(state, marker):
    selected = {key: value for key, value in state.items() if marker in key}
    if not selected:
        raise ValueError(f"state dict has no keys containing {marker!r}")
    return state_dict_sha256(selected), sorted(selected)


def git_identity(repo):
    def run(*args):
        return subprocess.check_output(
            ["git", "-C", str(repo), *args], text=True
        ).strip()

    return {
        "root": str(repo.resolve()),
        "commit": run("rev-parse", "HEAD"),
        "dirty": bool(run("status", "--short")),
    }


def resolve_outputs(path):
    path = path.resolve()
    if path.suffix.lower() == ".json":
        return path, path.with_suffix(".npz")
    return path / "evaluation.json", path / "evaluation.npz"


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n")


def load_dataset(data_arg):
    data_dir = data_arg.resolve()
    if not (data_dir / "manifest.json").is_file():
        data_dir = data_dir / "data"
    manifest_path = data_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    if manifest.get("hz") != 10:
        raise ValueError("expected the prepared 10 Hz dataset")
    if tuple(manifest.get("camera_order", ())) != VIEWS:
        raise ValueError("camera order does not match global/chest/wrist_left/wrist_right")
    split = manifest.get("split", {})
    train_ids = tuple(int(value) for value in split.get("train", ()))
    validation_ids = tuple(int(value) for value in split.get("validation", ()))
    if train_ids != TRAIN_IDS or validation_ids != VALIDATION_IDS:
        raise ValueError(
            f"fixed 18/4 split changed: train={train_ids}, validation={validation_ids}"
        )

    data = {}
    file_hashes = {}
    dataset_digest = hashlib.sha256(manifest_path.read_bytes())
    for episode_id in TRAIN_IDS + VALIDATION_IDS:
        path = data_dir / f"ep{episode_id}.npz"
        file_hash = sha256_file(path)
        file_hashes[path.name] = file_hash
        dataset_digest.update(path.name.encode())
        dataset_digest.update(file_hash.encode())
        with np.load(path) as archive:
            if not {"time_ns", "rgb", "obs", "action"} <= set(archive.files):
                raise ValueError(f"{path}: missing prepared arrays")
            time_ns = archive["time_ns"].copy()
            qpos = archive["obs"].astype(np.float32, copy=True)
            action = archive["action"].astype(np.float32, copy=True)
            rgb = archive["rgb"].copy() if episode_id in VALIDATION_IDS else None
        length = len(time_ns)
        if (
            length < OBS_STEPS + FUTURE_STEPS
            or not np.all(np.diff(time_ns) == 100_000_000)
            or qpos.shape != (length, 16)
            or action.shape != (length, 16)
            or not np.isfinite(qpos).all()
            or not np.isfinite(action).all()
        ):
            raise ValueError(f"{path}: incompatible or nonfinite arrays")
        if episode_id in VALIDATION_IDS:
            if rgb.shape != (length, len(VIEWS), 54, 96, 3) or rgb.dtype != np.uint8:
                raise ValueError(f"{path}: incompatible heldout RGB array")
            data[episode_id] = {"rgb": rgb, "qpos": qpos, "action": action}
        else:
            # Training RGB and qpos are irrelevant to the fixed validation;
            # retain only actions needed to reproduce the prior train-only scale.
            data[episode_id] = {"action": action}
    return {
        "dir": data_dir,
        "manifest": manifest,
        "manifest_sha256": sha256_file(manifest_path),
        "dataset_sha256": dataset_digest.hexdigest(),
        "episode_sha256": file_hashes,
        "episodes": data,
    }


def training_action_scale(data):
    low = np.full(16, np.inf, dtype=np.float32)
    high = np.full(16, -np.inf, dtype=np.float32)
    for episode_id in TRAIN_IDS:
        values = data[episode_id]["action"]
        low = np.minimum(low, values.min(axis=0))
        high = np.maximum(high, values.max(axis=0))
    return np.maximum((high - low) / 2, 0.01)


def validation_windows(data):
    return [
        (episode_id, anchor)
        for episode_id in VALIDATION_IDS
        for anchor in range(1, len(data[episode_id]["qpos"]) - FUTURE_STEPS)
    ]


def make_obs_batch(data, pairs, device):
    rgb = np.stack(
        [data[episode_id]["rgb"][anchor - 1 : anchor + 1] for episode_id, anchor in pairs]
    )
    qpos = np.stack(
        [data[episode_id]["qpos"][anchor - 1 : anchor + 1] for episode_id, anchor in pairs]
    )
    rgb_tensor = torch.from_numpy(rgb).to(device=device, dtype=torch.float32)
    rgb_tensor = rgb_tensor.permute(0, 1, 2, 5, 3, 4).div_(255.0)
    obs = {
        view: rgb_tensor[:, :, view_index]
        for view_index, view in enumerate(VIEWS)
    }
    obs["qpos"] = torch.from_numpy(qpos).to(device=device, dtype=torch.float32)
    return obs


def load_official_policy(checkpoint, upstream, device, output_dir):
    if str(upstream) not in sys.path:
        sys.path.insert(0, str(upstream))
    # Workspace modules register this resolver at import time too, but the
    # checkpoint can contain unresolved eval interpolations before that import.
    OmegaConf.register_new_resolver("eval", eval, replace=True)
    started = time.monotonic()
    with checkpoint.open("rb") as stream:
        payload = torch.load(
            stream,
            pickle_module=dill,
            map_location="cpu",
        )
    if not isinstance(payload, dict) or "cfg" not in payload or "state_dicts" not in payload:
        raise ValueError("not an official BaseWorkspace checkpoint payload")
    cfg = payload["cfg"]
    target = str(cfg.get("_target_", ""))
    if not target:
        raise ValueError("checkpoint cfg has no workspace _target_")
    state_dicts = payload["state_dicts"]
    if not bool(cfg.training.use_ema) or "ema_model" not in state_dicts:
        raise ValueError("checkpoint does not contain enabled official EMA weights")
    if "model" not in state_dicts:
        raise ValueError("checkpoint has no non-EMA model state for identity comparison")

    ema_payload_hash = state_dict_sha256(state_dicts["ema_model"])
    model_payload_hash = state_dict_sha256(state_dicts["model"])
    if ema_payload_hash == model_payload_hash:
        raise ValueError("EMA and non-EMA state hashes are identical; EMA provenance is unproven")
    # The non-EMA model and optimizer are identity evidence only. Drop their
    # checkpoint tensors before constructing the two policy objects in workspace.
    del state_dicts["model"]
    state_dicts.pop("optimizer", None)

    workspace_class = hydra.utils.get_class(target)
    workspace = workspace_class(cfg, output_dir=str(output_dir))
    workspace.load_payload(
        payload,
        exclude_keys=("model", "optimizer"),
    )
    policy = workspace.ema_model
    if policy is None:
        raise ValueError("workspace did not construct ema_model")
    loaded_hash = state_dict_sha256(policy.state_dict())
    if loaded_hash != ema_payload_hash:
        raise RuntimeError("loaded policy state does not match checkpoint ema_model")
    normalizer_hash, normalizer_keys = subset_state_sha256(
        state_dicts["ema_model"], "normalizer"
    )
    required_normalizers = {*VIEWS, "qpos", "action"}
    actual_normalizers = set(policy.normalizer.params_dict.keys())
    if not required_normalizers <= actual_normalizers:
        raise ValueError(
            f"EMA normalizer missing keys: {sorted(required_normalizers - actual_normalizers)}"
        )

    shape_meta = OmegaConf.to_container(cfg.policy.shape_meta, resolve=True)
    obs_meta = shape_meta["obs"]
    if set(obs_meta) != {*VIEWS, "qpos"}:
        raise ValueError(f"checkpoint observation keys changed: {sorted(obs_meta)}")
    for view in VIEWS:
        if tuple(obs_meta[view]["shape"]) != (3, 54, 96):
            raise ValueError(f"{view}: expected checkpoint shape [3,54,96]")
        if obs_meta[view].get("type") != "rgb":
            raise ValueError(f"{view}: expected rgb type")
    if tuple(obs_meta["qpos"]["shape"]) != (16,) or tuple(shape_meta["action"]["shape"]) != (16,):
        raise ValueError("expected 16-D qpos and action")
    if int(policy.n_obs_steps) != OBS_STEPS:
        raise ValueError(f"expected two observation steps, got {policy.n_obs_steps}")
    if int(policy.horizon) < OBS_STEPS + FUTURE_STEPS:
        raise ValueError("policy horizon cannot expose action_pred[:, To:To+8]")
    if int(policy.n_action_steps) < FUTURE_STEPS:
        raise ValueError("policy must return at least eight official action steps")

    global_step = int(getattr(workspace, "global_step", -1))
    epoch = int(getattr(workspace, "epoch", -1))
    workspace.model = None
    workspace.optimizer = None
    del payload
    del state_dicts
    policy.to(device)
    policy.eval()
    return policy, cfg, {
        "workspace_target": target,
        "policy_target": str(cfg.policy.get("_target_", "")),
        "selected_state_dict": "ema_model",
        "ema_state_sha256": ema_payload_hash,
        "loaded_policy_sha256": loaded_hash,
        "non_ema_model_sha256": model_payload_hash,
        "ema_differs_from_non_ema": True,
        "normalizer_sha256": normalizer_hash,
        "normalizer_state_keys": normalizer_keys,
        "global_step": global_step,
        "epoch": epoch,
        "load_elapsed_s": time.monotonic() - started,
    }


def synchronize(device):
    if device.type == "cuda":
        torch.cuda.synchronize(device)


def evaluate(policy, data, windows, batch_size, device):
    truth = np.stack(
        [
            data[episode_id]["action"][anchor + 1 : anchor + 1 + FUTURE_STEPS]
            for episode_id, anchor in windows
        ]
    )
    hold = np.stack(
        [
            np.repeat(
                data[episode_id]["qpos"][anchor][None],
                FUTURE_STEPS,
                axis=0,
            )
            for episode_id, anchor in windows
        ]
    )
    predictions = []
    timings = []
    official_slice_asserted = False
    to = int(policy.n_obs_steps)
    with torch.inference_mode():
        for seed in EVAL_SEEDS:
            torch.manual_seed(seed)
            if device.type == "cuda":
                torch.cuda.manual_seed_all(seed)
            synchronize(device)
            started = time.monotonic()
            rows = []
            for offset in range(0, len(windows), batch_size):
                pairs = windows[offset : offset + batch_size]
                result = policy.predict_action(make_obs_batch(data, pairs, device))
                if "action" not in result or "action_pred" not in result:
                    raise ValueError("official predict_action result lacks action/action_pred")
                action = result["action"]
                action_pred = result["action_pred"]
                expected_official = action_pred[:, to - 1 : to - 1 + policy.n_action_steps]
                if action.shape != expected_official.shape or not torch.equal(
                    action, expected_official
                ):
                    raise RuntimeError(
                        "official action slice is not action_pred[:, To-1:To-1+n_action_steps]"
                    )
                official_slice_asserted = True
                future = action_pred[:, to : to + FUTURE_STEPS]
                if future.shape[1:] != (FUTURE_STEPS, 16):
                    raise ValueError(f"unexpected future shape {tuple(future.shape)}")
                if not torch.isfinite(future).all():
                    raise RuntimeError(f"seed {seed}: nonfinite prediction")
                rows.append(future.cpu().numpy())
            synchronize(device)
            elapsed = time.monotonic() - started
            prediction = np.concatenate(rows)
            if prediction.shape != truth.shape or not np.isfinite(prediction).all():
                raise RuntimeError(f"seed {seed}: invalid complete prediction array")
            predictions.append(prediction)
            timings.append(
                {
                    "seed": seed,
                    "elapsed_s": elapsed,
                    "anchors": len(windows),
                    "anchors_per_s": len(windows) / elapsed,
                }
            )
            print(
                f"seed={seed} anchors={len(windows)} elapsed={elapsed:.3f}s",
                flush=True,
            )
    if not official_slice_asserted:
        raise RuntimeError("no official action slice was checked")
    return np.stack(predictions), truth, hold, timings


def summarize_predictions(prediction, truth, ep_t, action_scale):
    prediction = np.asarray(prediction, dtype=np.float32)
    truth = np.asarray(truth, dtype=np.float32)
    if prediction.ndim == 3:
        prediction = prediction[None]
    if prediction.ndim != 4 or truth.shape != prediction.shape[1:]:
        raise ValueError("prediction/truth shape mismatch")
    error = np.abs(prediction - truth[None])
    per_joint = error.mean(axis=(0, 1, 2))
    truth_step = np.diff(truth, axis=1)
    pred_step = np.diff(prediction, axis=2)
    truth_displacement = truth[:, -1] - truth[:, 0]
    pred_displacement = prediction[:, :, -1] - prediction[:, :, 0]
    moving = np.max(np.abs(truth - truth[:, :1]), axis=(1, 2)) > 0.035
    directional = np.abs(truth_displacement) > 0.035
    direction_accuracy = (
        float(
            (
                np.sign(pred_displacement)
                == np.sign(truth_displacement)[None]
            )[:, directional].mean()
        )
        if directional.any()
        else None
    )

    def subset(mask):
        if not np.any(mask):
            return {"windows": 0, "mae_native": None}
        return {
            "windows": int(mask.sum()),
            "mae_native": float(error[:, mask].mean()),
            "arm_mae_native": float(error[:, mask][:, :, :, ARM_INDICES].mean()),
            "gripper_mae_native": float(error[:, mask][:, :, :, GRIP_INDICES].mean()),
        }

    episode_ids = np.asarray(ep_t)[:, 0]
    return {
        "draws": int(len(prediction)),
        "windows": int(len(truth)),
        "mae_native": float(error.mean()),
        "normalized_mae": float((error / action_scale[None, None, None]).mean()),
        "arm_mae_native": float(error[:, :, :, ARM_INDICES].mean()),
        "gripper_mae_native": float(error[:, :, :, GRIP_INDICES].mean()),
        "endpoint_mae_native": float(error[:, :, -1].mean()),
        "motion_step_mae_native": float(np.abs(pred_step - truth_step[None]).mean()),
        "motion_displacement_mae_native": float(
            np.abs(pred_displacement - truth_displacement[None]).mean()
        ),
        "motion_threshold_native": 0.035,
        "motion_direction_accuracy": direction_accuracy,
        "moving": subset(moving),
        "stationary": subset(~moving),
        "per_joint_mae_native": {
            name: float(value) for name, value in zip(JOINT_NAMES, per_joint)
        },
        "per_draw_mae_native": [float(error[index].mean()) for index in range(len(error))],
        "per_episode": {
            str(episode_id): subset(episode_ids == episode_id)
            for episode_id in sorted(set(episode_ids.tolist()))
        },
    }


def early_progress(prediction, truth, ep_t, action_scale):
    episode_ids = ep_t[:, 0]
    anchors = ep_t[:, 1]
    report = {}
    for episode_id in VALIDATION_IDS:
        rows = np.flatnonzero(episode_ids == episode_id)
        early_rows = rows[: max(1, math.ceil(len(rows) / 4))]
        pred = prediction[:, early_rows]
        actual = truth[early_rows]
        displacement = actual[:, -1] - actual[:, 0]
        pred_displacement = pred[:, :, -1] - pred[:, :, 0]
        denom = np.sum(displacement * displacement, axis=1)
        informative = denom > (0.035**2)
        projection = (
            np.sum(pred_displacement[:, informative] * displacement[None, informative], axis=2)
            / denom[None, informative]
            if informative.any()
            else np.empty((len(prediction), 0), dtype=np.float32)
        )
        report[str(episode_id)] = {
            "definition": "first quarter of validation anchors; offline open-loop diagnostic",
            "anchor_first": int(anchors[early_rows[0]]),
            "anchor_last": int(anchors[early_rows[-1]]),
            "metrics": summarize_predictions(
                pred,
                actual,
                ep_t[early_rows],
                action_scale,
            ),
            "informative_displacement_windows": int(informative.sum()),
            "truth_direction_projection_ratio_mean": (
                float(projection.mean()) if projection.size else None
            ),
            "truth_direction_projection_positive_fraction": (
                float((projection > 0).mean()) if projection.size else None
            ),
        }
    return report


def compact_baseline(summary):
    fields = (
        "mae_native",
        "normalized_mae",
        "arm_mae_native",
        "gripper_mae_native",
        "endpoint_mae_native",
        "motion_step_mae_native",
        "motion_displacement_mae_native",
        "motion_direction_accuracy",
    )
    return {
        name: {field: summary[name][field] for field in fields}
        for name in ("cnn", "transformer", "hold")
    }


def comparison(official, baseline):
    result = {}
    for name, metrics in baseline.items():
        result[name] = {}
        for field, value in metrics.items():
            official_value = official[field]
            result[name][field] = (
                official_value - value
                if official_value is not None and value is not None
                else None
            )
    return result


def assert_finite(value, path="root"):
    if isinstance(value, dict):
        for key, child in value.items():
            assert_finite(child, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(value):
            assert_finite(child, f"{path}[{index}]")
    elif isinstance(value, float) and not math.isfinite(value):
        raise RuntimeError(f"nonfinite output at {path}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint", required=True, type=Path)
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--upstream", type=Path, default=UPSTREAM_DEFAULT)
    parser.add_argument("--baseline-summary", type=Path)
    parser.add_argument("--batch-size", type=int, default=16)
    parser.add_argument("--device", default="auto", help="auto, cpu, cuda, or cuda:N")
    parser.add_argument("--threads", type=int, default=2)
    args = parser.parse_args()

    if args.batch_size < 1 or args.threads < 1:
        parser.error("--batch-size and --threads must be positive")
    checkpoint = args.checkpoint.resolve()
    upstream = args.upstream.resolve()
    if not checkpoint.is_file():
        parser.error(f"checkpoint not found: {checkpoint}")
    if not (upstream / "diffusion_policy").is_dir():
        parser.error(f"official upstream repo not found: {upstream}")
    summary_path, arrays_path = resolve_outputs(args.out)
    if summary_path.exists() or arrays_path.exists():
        parser.error(f"refuse to overwrite {summary_path} or {arrays_path}")
    summary_path.parent.mkdir(parents=True, exist_ok=True)

    if args.device == "auto":
        device = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")
    else:
        device = torch.device(args.device)
    if device.type == "cuda" and not torch.cuda.is_available():
        parser.error("CUDA requested but unavailable")
    torch.set_num_threads(args.threads)

    total_started = time.monotonic()
    dataset_started = time.monotonic()
    dataset = load_dataset(args.data)
    dataset_elapsed = time.monotonic() - dataset_started
    data = dataset["episodes"]
    windows = validation_windows(data)
    if len(windows) != 644:
        raise RuntimeError(f"fixed heldout anchors changed: {len(windows)} != 644")
    action_scale = training_action_scale(data)
    if not np.isfinite(action_scale).all():
        raise RuntimeError("nonfinite train-only action scale")

    policy, cfg, checkpoint_identity = load_official_policy(
        checkpoint,
        upstream,
        device,
        summary_path.parent,
    )
    prediction, truth, hold, timings = evaluate(
        policy,
        data,
        windows,
        args.batch_size,
        device,
    )
    ep_t = np.asarray(windows, dtype=np.int64)
    official_metrics = summarize_predictions(prediction, truth, ep_t, action_scale)
    hold_metrics = summarize_predictions(hold, truth, ep_t, action_scale)

    baseline_path = (
        args.baseline_summary.resolve()
        if args.baseline_summary
        else dataset["dir"].parent / "train_pair_summary.json"
    )
    baseline = None
    delta = None
    hold_matches_previous = None
    if baseline_path.is_file():
        baseline_full = json.loads(baseline_path.read_text())
        if tuple(baseline_full["split"]["train"]) != TRAIN_IDS or tuple(
            baseline_full["split"]["validation"]
        ) != VALIDATION_IDS:
            raise ValueError("previous summary split does not match fixed split")
        baseline = compact_baseline(baseline_full)
        delta = comparison(official_metrics, baseline)
        hold_fields = baseline["hold"]
        hold_matches_previous = all(
            hold_metrics[field] is not None
            and value is not None
            and abs(hold_metrics[field] - value) <= 2e-7
            for field, value in hold_fields.items()
        )
        if not hold_matches_previous:
            raise RuntimeError("hold comparator changed from previous train-only-scale summary")

    identity = {
        "checkpoint": str(checkpoint),
        "checkpoint_sha256": sha256_file(checkpoint),
        "checkpoint_size": checkpoint.stat().st_size,
        **checkpoint_identity,
        "official_upstream": git_identity(upstream),
        "script_sha256": sha256_file(Path(__file__).resolve()),
        "dataset_dir": str(dataset["dir"]),
        "manifest_sha256": dataset["manifest_sha256"],
        "dataset_sha256": dataset["dataset_sha256"],
        "episode_sha256": dataset["episode_sha256"],
    }
    report = {
        "scope": "offline full validation only; not rollout or hardware success evidence",
        "time_convention": {
            "adapter_pairing": "obs[t] is paired with action[t]; targets were not pre-shifted",
            "official_returned_action": "action_pred[:, To-1:To-1+n_action_steps]",
            "evaluated_future": "action_pred[:, To:To+8] == t+1..t+8",
            "official_action_slice_asserted_for_every_batch": True,
        },
        "identity": identity,
        "config": {
            "workspace_target": str(cfg.get("_target_", "")),
            "policy_target": str(cfg.policy.get("_target_", "")),
            "horizon": int(policy.horizon),
            "n_obs_steps": int(policy.n_obs_steps),
            "n_action_steps": int(policy.n_action_steps),
            "num_inference_steps": int(policy.num_inference_steps),
            "evaluation_seeds": list(EVAL_SEEDS),
            "batch_size": args.batch_size,
            "device": str(device),
            "torch": torch.__version__,
            "split": {
                "train": list(TRAIN_IDS),
                "validation": list(VALIDATION_IDS),
            },
            "heldout_anchors": len(windows),
            "image_transform": "uint8 96x54 HWC -> float32 BCHW / 255",
            "observation_steps": OBS_STEPS,
            "future_steps": FUTURE_STEPS,
            "metric_normalization": "same train-only half-range scale as prior CNN/Transformer",
            "train_only_action_scale": action_scale.tolist(),
        },
        "official_ema": official_metrics,
        "hold": hold_metrics,
        "early_progress_four_heldout_trajectories": early_progress(
            prediction, truth, ep_t, action_scale
        ),
        "previous_summary": str(baseline_path) if baseline is not None else None,
        "previous_metrics": baseline,
        "official_minus_previous": delta,
        "hold_matches_previous": hold_matches_previous,
        "timing": {
            "dataset_load_and_hash_s": dataset_elapsed,
            "per_seed": timings,
            "total_elapsed_s": time.monotonic() - total_started,
        },
        "finite": {
            "inputs": True,
            "predictions": bool(np.isfinite(prediction).all()),
            "truth": bool(np.isfinite(truth).all()),
            "hold": bool(np.isfinite(hold).all()),
            "report": True,
        },
        "arrays": str(arrays_path),
    }
    assert_finite(report)
    np.savez_compressed(
        arrays_path,
        prediction=prediction,
        truth=truth,
        hold=hold,
        ep_t=ep_t,
        seeds=np.asarray(EVAL_SEEDS, dtype=np.int64),
        train_only_action_scale=action_scale,
    )
    write_json(summary_path, report)
    print(json.dumps(report, allow_nan=False), flush=True)


if __name__ == "__main__":
    main()
