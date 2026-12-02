#!/usr/bin/env python3
"""Keep upstream Recorder, adding camera-count end barriers and start acknowledgments."""

import bisect
import copy
import datetime
import json
import os
import sys
import time
from pathlib import Path

from durable_io import atomic_write_bytes, mkdir_durable, sync_directory, sync_file, sync_tree, sync_filesystem
from storage import check_storage
CAMERAS = tuple(os.getenv("CAPTURE_CAMERAS", "chest,wrist_left,wrist_right").split(","))
if set(CAMERAS) not in ({"chest", "wrist_left", "wrist_right"},
                       {"global", "chest", "wrist_left", "wrist_right"}) or len(CAMERAS) != len(set(CAMERAS)):
    raise ValueError("CAPTURE_CAMERAS must explicitly select the three- or four-camera layout")
ARM_INPUTS = tuple(f"arm_{side}_{kind}" for side in ("left", "right")
                   for kind in ("action", "observation"))
TRAINING_PERIOD_NS = 100_000_000


def sync_episode_data(directory):
    strategy = os.getenv("CAPTURE_DATA_SYNC", "files")
    started = time.monotonic()
    if strategy == "files":
        sync_tree(directory)
    elif strategy == "verified-expansion-syncfs":
        checked = check_storage(directory, min_free_bytes=0)
        sync_filesystem(checked.directory)
    else:
        raise ValueError("Unknown capture data sync strategy")
    print(json.dumps({"event": "episode_data_sync", "strategy": strategy,
                      "seconds": time.monotonic() - started}), flush=True)


def timestamp_ns(value):
    if isinstance(value, datetime.datetime):
        return int(value.timestamp() * 1_000_000_000)
    return value if type(value) is int else None


def load_fixed_start_contract():
    local = str(Path(__file__).resolve().parents[1])
    if local not in sys.path:
        sys.path.append(local)
    from four_camera.fixed_start import in_pose, positions
    targets = positions()
    if set(targets) != {"left_arm", "right_arm"}:
        raise ValueError("Fixed-start positions must contain both pedestal arms")
    if any(len(targets[key]) != 8 for key in targets):
        raise ValueError("Fixed-start positions must contain all eight joints")
    return targets, in_pose


def qpos_values(value):
    import numpy as np
    import pyarrow as pa
    if isinstance(value, pa.StructArray) and "new_position" in value.type.names:
        value = value.field("new_position")
    if isinstance(value, pa.StructArray):
        if "qpos" not in value.type.names or len(value) != 1:
            raise ValueError("Arm state must be a length-one qpos StructArray")
        value = value.field("qpos")[0].values
    result = np.asarray(value, dtype=np.float64)
    if result.shape != (8,) or not np.isfinite(result).all():
        raise ValueError("Arm qpos must contain eight finite joints")
    return result


class FixedStartPrefix:
    """Prove the two prepare.py anchors from already-consumed source rows."""

    def __init__(self, raw, timeout):
        self.raw = raw
        self.timeout = timeout
        self.targets, self.in_pose = load_fixed_start_contract()
        override = os.getenv("CAPTURE_FIXED_START_AUDIT_DIRECTORY")
        if override:
            self.audit_directory = Path(override)
        else:
            directory, name = os.getenv("DIRECTORY"), os.getenv("NAME")
            if not directory or not name:
                raise ValueError("Fixed-start audit requires DIRECTORY and NAME")
            self.audit_directory = Path(directory) / name / "fixed_start"
        self.episode = None
        self.state = "idle"
        self.reason = None
        self.deadline = None
        self.start_ns = 0
        self.rows = {}
        self.audit_path = None

    @property
    def ready(self):
        return self.state == "fixed_ready"

    @property
    def terminal(self):
        return self.state in ("fixed_ready", "fixed_failed")

    def _summary(self):
        return {
            name: {
                "count": len(rows),
                "first_timestamp_ns": rows[0][0] if rows else None,
                "last_timestamp_ns": rows[-1][0] if rows else None,
            }
            for name, rows in self.rows.items()
        }

    def _audit(self, status, detail=None):
        payload = {
            "version": 1,
            "episode_number": self.episode,
            "status": status,
            "reason": self.reason,
            "episode_start_timestamp_ns": self.start_ns,
            "training_period_ns": TRAINING_PERIOD_NS,
            "target_positions": self.targets,
            "streams": self._summary(),
            "detail": detail,
            "updated_timestamp_ns": time.time_ns(),
        }
        mkdir_durable(self.audit_directory)
        replace = self.audit_path.exists()
        atomic_write_bytes(
            self.audit_path,
            json.dumps(payload, indent=2, sort_keys=True).encode(),
            replace=replace,
        )

    def _emit(self, status, reason=None, detail=None):
        import pyarrow as pa
        if self.terminal:
            return
        self.state, self.reason = status, reason
        try:
            self._audit(status, detail)
        except Exception as error:
            if status == "fixed_ready":
                self.state = "fixed_failed"
                self.reason = f"fixed-start audit persistence failed: {error!r}"
                status = "fixed_failed"
            else:
                self.reason = (reason + "; " if reason else "") + (
                    f"fixed-start audit persistence failed: {error!r}")
        metadata = {"episode_number": self.episode}
        if self.reason:
            metadata["reason"] = self.reason
        self.raw.send_output("fixed_start_status", pa.array([status]), metadata)

    def start(self, episode, start_ns):
        if self.state not in ("idle", "fixed_ready", "fixed_failed"):
            raise RuntimeError("Previous fixed-start verification is still active")
        self.episode = episode
        self.state = "fixed_checking"
        self.reason = None
        self.deadline = time.monotonic() + self.timeout
        self.start_ns = start_ns
        self.rows = {name: [] for name in (*CAMERAS, *ARM_INPUTS)}
        self.audit_path = self.audit_directory / f"episode_{episode}.json"
        try:
            self._audit("fixed_checking")
        except Exception as error:
            self.state = "fixed_failed"
            self.reason = f"fixed-start audit persistence failed: {error!r}"
            import pyarrow as pa
            self.raw.send_output(
                "fixed_start_status", pa.array(["fixed_failed"]),
                {"episode_number": self.episode, "reason": self.reason},
            )
            return
        import pyarrow as pa
        self.raw.send_output(
            "fixed_start_status", pa.array(["fixed_checking"]),
            {"episode_number": self.episode},
        )

    def fail(self, reason, detail=None):
        if not self.terminal:
            self._emit("fixed_failed", reason, detail)

    def check_timeout(self):
        if self.state == "fixed_checking" and time.monotonic() >= self.deadline:
            missing = [name for name, rows in self.rows.items() if not rows]
            self.fail(
                "fixed-start proof timeout",
                {"missing_streams": missing, "deadline_seconds": self.timeout},
            )

    def accept(self, name, stamp, value=None):
        if self.state != "fixed_checking":
            return
        if name not in self.rows:
            return
        if stamp is None:
            self.fail(f"{name} has no integer source timestamp")
            return
        rows = self.rows[name]
        if rows and stamp <= rows[-1][0]:
            self.fail(f"{name} timestamps are not strictly increasing")
            return
        if value is not None:
            try:
                value = qpos_values(value).tolist()
            except ValueError as error:
                self.fail(f"{name}: {error}")
                return
        rows.append((stamp, value))
        self._evaluate()

    def _evaluate(self):
        if any(not rows for rows in self.rows.values()):
            return
        anchor0 = max(rows[0][0] for rows in self.rows.values())
        anchors = (anchor0, anchor0 + TRAINING_PERIOD_NS)
        if any(rows[-1][0] < anchors[-1] for rows in self.rows.values()):
            return
        detail = {"anchors_ns": list(anchors), "selected": {}}
        for name, rows in self.rows.items():
            stamps = [row[0] for row in rows]
            selected = []
            for anchor in anchors:
                index = bisect.bisect_right(stamps, anchor) - 1
                if index < 0:
                    self.fail(f"{name} has no past sample for training anchor", detail)
                    return
                stamp, value = rows[index]
                age = anchor - stamp
                if not 0 <= age < TRAINING_PERIOD_NS:
                    self.fail(f"{name} is stale at a training anchor", detail)
                    return
                row = {"timestamp_ns": stamp, "age_ns": age}
                if name in ARM_INPUTS:
                    side = name.split("_")[1]
                    try:
                        pose_ok = bool(self.in_pose(side, value))
                    except Exception as error:
                        self.fail(f"{name} pose check failed: {error!r}", detail)
                        return
                    row.update(qpos=value, in_pose=pose_ok)
                    if not pose_ok:
                        self.fail(f"{name} is outside the fixed-start pose", detail)
                        return
                selected.append(row)
            detail["selected"][name] = selected
        self._emit("fixed_ready", detail=detail)


class OrderedInputs:
    def __init__(self, raw, timeout=2):
        self.raw, self.timeout = raw, timeout
        self.active = None
        self.counts = {}
        self.pending = None
        self.observation_timestamp_key = None
        self.start_ns = 0
        self.arm_counts = {}
        self.end_ns = None
        self.require_arms = False
        self.arm_expected = None
        self.prime_required = os.getenv("CAPTURE_DIAGNOSTIC_PRIME") == "1"
        self.primed_inputs = set()
        self.fixed_start = (
            FixedStartPrefix(raw, timeout)
            if os.getenv("CAPTURE_FIXED_TASK_START") == "1" else None
        )

    def __getattr__(self, name):
        return getattr(self.raw, name)

    def dataflow_descriptor(self):
        # The upstream frequency walker expects intermediate tick sources as strings.
        # Normalize only its metadata view; leave live queue sizes/policies intact.
        descriptor = copy.deepcopy(self.raw.dataflow_descriptor())
        for node in descriptor["nodes"]:
            for key, edge in node.get("inputs", {}).items():
                if isinstance(edge, dict) and "source" in edge:
                    node["inputs"][key] = edge["source"]
        return descriptor

    def finish(self, command, metadata, reason=None):
        import pyarrow as pa
        episode = self.active
        if self.fixed_start and not self.fixed_start.ready:
            fixed_reason = reason or self.fixed_start.reason or (
                f"episode ended before fixed_ready: {command}")
            self.fixed_start.fail(fixed_reason)
            if command == "success":
                reason = fixed_reason
        if reason:
            command = "fail"
            metadata = dict(metadata, capture_flush_error=reason)
        self.end_ns = metadata.get("episode_end_timestamp_ns", time.time_ns())
        if self.fixed_start and command == "success":
            # All inputs are sealed at end_ns. The official writer may now spend
            # seconds on disk sync, but no subsequent return motion can enter this episode.
            self.raw.send_output("recording_status", pa.array(["sealed:success"]),
                                 {"episode_number": episode, "episode_end_timestamp_ns": self.end_ns})
        yield {"type": "INPUT", "id": "command",
               "value": pa.array([command]), "metadata": metadata}
        self.active, self.pending = None, None
        self.raw.send_output(
            "recording_status", pa.array([f"ended:{command}"]),
            {"episode_number": episode, "capture_flush_error": reason or ""},
        )

    def __iter__(self):
        import pyarrow as pa
        last_input = last_data = time.monotonic()
        while True:
            if self.fixed_start:
                self.fixed_start.check_timeout()
            if self.pending:
                event, expected, deadline = self.pending
                complete = all(self.counts.get(name, 0) == expected[name] for name in CAMERAS)
                if self.require_arms:
                    end = event["metadata"]["episode_end_timestamp_ns"]
                    complete = complete and all(
                        any(stamp <= end for stamp in self.arm_counts.get(name, ()))
                        for name in ARM_INPUTS
                    )
                if self.arm_expected is not None:
                    end = event["metadata"]["episode_end_timestamp_ns"]
                    complete = complete and all(
                        sum(stamp <= end for stamp in self.arm_counts.get(name, ())) == count
                        for name, count in self.arm_expected.items()
                    )
                if complete:
                    yield from self.finish(event["value"][0].as_py(), event["metadata"])
                    continue
                if time.monotonic() >= deadline:
                    end = event["metadata"]["episode_end_timestamp_ns"]
                    detail = json.dumps({
                        "camera_actual": self.counts, "camera_expected": expected,
                        "arm_actual": {name: sum(stamp <= end for stamp in self.arm_counts.get(name, ()))
                                       for name in ARM_INPUTS},
                        "arm_expected": self.arm_expected,
                    })
                    yield from self.finish("fail", event["metadata"], "camera/arm flush timeout: " + detail)
                    continue
            event = self.raw.next(timeout=0.1)
            if event is None:
                if time.monotonic() - last_input >= self.timeout:
                    if self.active is not None:
                        yield from self.finish("fail", {}, "all inputs became silent")
                    return
                continue
            last_input = time.monotonic()
            if event["type"] == "STOP":
                if self.active is not None:
                    if self.fixed_start:
                        self.fixed_start.fail("upstream stopped before fixed_ready")
                    yield from self.finish("fail", {}, "upstream stopped before episode completion")
                return
            if event["type"] != "INPUT":
                continue
            name, metadata = event["id"], event["metadata"]
            if name == "idle_tick":
                if self.active is not None and time.monotonic() - last_data >= self.timeout:
                    yield from self.finish("fail", {}, "all inputs became silent")
                    return
                continue
            last_data = last_input
            if name in ARM_INPUTS and metadata.get("mock_warmup") is True:
                if not self.prime_required or metadata.get("mock") is not True:
                    raise ValueError("Unexpected diagnostic warmup sample")
                old = set(self.primed_inputs)
                self.primed_inputs.add(name)
                if self.primed_inputs == set(ARM_INPUTS) and old != self.primed_inputs:
                    self.raw.send_output("input_readiness", pa.array(["ready"]), {})
                continue
            if name in ("arm_left_observation", "arm_right_observation"):
                if self.observation_timestamp_key is None:
                    self.observation_timestamp_key = (
                        "observation_timestamp" if "observation_timestamp" in metadata else "timestamp"
                    )
            if name == "command":
                command = event["value"][0].as_py()
                if command == "start":
                    if self.prime_required and self.primed_inputs != set(ARM_INPUTS):
                        raise RuntimeError("Diagnostic arm inputs have not been confirmed ready")
                    if self.active is not None:
                        raise RuntimeError("Previous episode has not finished")
                    self.active = int(metadata.get("episode_number", 0))
                    self.start_ns = metadata.get("episode_start_timestamp_ns", 0)
                    self.arm_counts = {}
                    self.end_ns = None
                    self.require_arms = metadata.get("require_complete_arms", False)
                    self.arm_expected = None
                    self.counts = dict.fromkeys(CAMERAS, 0)
                    yield event
                    # Upstream main has now created its EpisodeWriter.
                    self.raw.send_output(
                        "recording_status", pa.array(["started"]),
                        {"episode_number": self.active},
                    )
                    if self.fixed_start:
                        self.fixed_start.start(self.active, self.start_ns)
                elif command in ("success", "fail", "cancel") and self.active is not None:
                    if self.pending:
                        raise RuntimeError("Duplicate end request")
                    if self.fixed_start and command == "success" and not self.fixed_start.ready:
                        reason = self.fixed_start.reason or "success requested before fixed_ready"
                        self.fixed_start.fail(reason)
                        event = {
                            **event,
                            "value": pa.array(["fail"]),
                            "metadata": dict(metadata, fixed_start_error=reason),
                        }
                        command, metadata = "fail", event["metadata"]
                    elif self.fixed_start and command != "success" and not self.fixed_start.ready:
                        self.fixed_start.fail(f"episode ended before fixed_ready: {command}")
                    expected = json.loads(metadata["camera_expected_counts"])
                    if "arm_expected_counts" in metadata:
                        self.arm_expected = json.loads(metadata["arm_expected_counts"])
                        if set(self.arm_expected) != set(ARM_INPUTS) or any(
                            type(count) is not int or count < 0
                            for count in self.arm_expected.values()
                        ):
                            raise ValueError("Invalid arm end counts")
                    if set(expected) != set(CAMERAS) or any(
                        type(value) is not int or value < self.counts[key]
                        for key, value in expected.items()
                    ):
                        raise ValueError("Invalid camera end counts")
                    if command == "success" and not all(expected.values()):
                        yield from self.finish("fail", metadata, "no complete camera episode")
                        continue
                    self.pending = (event, expected, time.monotonic() + self.timeout)
                elif command == "quit":
                    if self.active is not None:
                        yield from self.finish("fail", metadata, "quit during active episode")
                    yield event
                    return
                else:
                    raise RuntimeError(f"Unexpected recorder command {command}")
                continue
            if name.startswith("camera_"):
                camera = name.removeprefix("camera_")
                if metadata.get("capture_episode_id") != self.active or self.active is None:
                    continue
                if camera not in CAMERAS:
                    raise ValueError("Unknown recording camera")
                yield event
                self.counts[camera] += 1
                if self.fixed_start:
                    self.fixed_start.accept(camera, timestamp_ns(metadata.get("timestamp")))
                continue
            if self.pending and name.startswith("arm_"):
                end = self.pending[0]["metadata"]["episode_end_timestamp_ns"]
                key = self.observation_timestamp_key if name.endswith("_observation") else "timestamp"
                stamp = timestamp_ns(metadata.get(key))
                if stamp is not None and stamp > end:
                    continue
            if self.active is not None and name.startswith("arm_"):
                key = self.observation_timestamp_key if name.endswith("_observation") else "timestamp"
                stamp = timestamp_ns(metadata.get(key))
                if stamp is None or stamp < self.start_ns:
                    continue
                self.arm_counts.setdefault(name, []).append(stamp)
            yield event
            if self.active is not None and name in ARM_INPUTS and self.fixed_start:
                self.fixed_start.accept(name, stamp, event["value"])


def bounded_writer(base, ordered):
    class BoundedWriter(base):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            for name in CAMERAS:
                mkdir_durable(self._base_directory / "cameras" / name)

        def write_camera_image(self, name, image, timestamp, format):
            if name not in CAMERAS or format != "jpeg":
                raise ValueError("Unexpected capture camera or encoding")
            path = self._base_directory / "cameras" / name / f"{timestamp}.jpeg"
            atomic_write_bytes(path, image.to_numpy(zero_copy_only=False).tobytes(), sync=False)

        def finish(self):
            # Other Dora inputs may overtake the end command. Trim buffered arm
            # rows by their source clock before the official writer serializes.
            for side in ("left", "right"):
                for kind in ("action", "observation"):
                    key = f"{side}_{kind}"
                    times = getattr(self._episode, f"{key}_timestamps")
                    rows = getattr(self._episode, f"{key}s")
                    selected = [
                        index for index, stamp in enumerate(times)
                        if ordered.start_ns <= timestamp_ns(stamp) <= ordered.end_ns
                    ]
                    setattr(self._episode, f"{key}_timestamps", [times[i] for i in selected])
                    setattr(self._episode, f"{key}s", [rows[i] for i in selected])
            super().finish()
            # Do this before upstream DatasetWriter publishes episode success.
            sync_episode_data(self._base_directory)
            sync_directory(self._base_directory.parent)
    return BoundedWriter


def durable_dataset_writer(base):
    class DurableDatasetWriter(base):
        def __init__(self, directory, name, metadata):
            profile = metadata.get("capture_contract", {}).get("camera_profile")
            if profile is not None:
                fps = profile.get("fps")
                if type(fps) is not int or fps not in (15, 20, 25, 30):
                    raise ValueError("Invalid nominal camera source frequency")
                metadata = copy.deepcopy(metadata)
                frequencies = metadata.setdefault("frequencies", {}).setdefault("cameras", {})
                for camera in CAMERAS:
                    frequencies[camera] = fps
                metadata["capture_contract"]["camera_frequency_kind"] = (
                    "configured_source_nominal_not_bridge_timer_or_measured")
            mkdir_durable(directory / name)
            super().__init__(directory, name, metadata)
            if ready := os.environ.get("CAPTURE_RECORDER_READY_FILE"):
                Path(ready).touch(exist_ok=False)

        def finish_episode(self, episode):
            audit = self._base_directory / "camera_timing" / f"episode_{episode.number}.jsonl"
            required = self._metadata.get("capture_contract", {}).get("requires_camera_timing_audit", False)
            if required and (not audit.is_file() or audit.stat().st_size == 0):
                raise ValueError("Required camera timing audit is missing or empty")
            if audit.exists():
                sync_file(audit)
                sync_directory(audit.parent)
            super().finish_episode(episode)

        def _write_metadata_file(self):
            import yaml
            metadata = copy.deepcopy(self._metadata)
            metadata["version"] = self._VERSION
            metadata["episodes"] = self._episode_results
            atomic_write_bytes(
                self._base_directory / "metadata.yaml",
                yaml.safe_dump(metadata, allow_unicode=True, sort_keys=False).encode("utf-8"),
                replace=True,
            )
    return DurableDatasetWriter


def main():
    import dora
    import dora_openarm_dataset_recorder.main as upstream
    raw = dora.Node()
    original = upstream.dora.Node
    writer = upstream.EpisodeWriter
    dataset_writer = upstream.DatasetWriter
    ordered = OrderedInputs(raw)
    upstream.dora.Node = lambda: ordered
    upstream.EpisodeWriter = bounded_writer(writer, ordered)
    upstream.DatasetWriter = durable_dataset_writer(dataset_writer)
    try:
        upstream.main()
    finally:
        if ready := os.environ.get("CAPTURE_RECORDER_READY_FILE"):
            Path(ready).unlink(missing_ok=True)
        upstream.dora.Node = original
        upstream.EpisodeWriter = writer
        upstream.DatasetWriter = dataset_writer


if __name__ == "__main__":
    main()
