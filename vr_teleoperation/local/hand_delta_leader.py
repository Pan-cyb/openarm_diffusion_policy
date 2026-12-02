"""Opt-in four-camera leader: native Quest world-space hand deltas, never HMD-relative."""

import argparse
from contextlib import contextmanager
import datetime
import json
import socket
import struct
from pathlib import Path
import time

import dora
import numpy as np
import pyarrow as pa
from dora_openarm_kinematics.ik import build_qpos_output
from dora_openarm_vr.quest_receiver import _map_trigger_to_gripper

from neck_sim import HandMapping, ModelProbe, SIDES, STALE_TRACKING, TIMEOUT
from hand_monitor import ButtonFeed, sample
from hand_delta_timing import TargetGapTrace, drain_kernel_packets
from four_camera.hand_start import PROFILE


RETURN_SPEED_RAD_S = 0.20
RETURN_MAX_DT_S = 0.04
RETURN_START_MAX_ERROR_RAD = 0.05
GRIPPER_OPEN_TOLERANCE_RAD = 0.08
TRACKING_GRACE_S = 1.0  # Matches the paired driver and capture input watchdogs; never renew on stale packets.


def _fixed_contract():
    from four_camera.fixed_start import in_pose, positions
    return positions(), in_pose


def _timestamp_ns(value):
    if isinstance(value, datetime.datetime):
        return int(value.timestamp() * 1e9)
    return value if type(value) is int else None


class DeltaLeader:
    def __init__(self, send, start_profile="official", fixed_task_start=False,
                 fixed_positions=None, in_fixed_pose=None):
        self.send = send
        self.start_profile = start_profile
        self.fixed_task_start = fixed_task_start
        if fixed_task_start:
            if fixed_positions is None or in_fixed_pose is None:
                loaded_positions, loaded_in_pose = _fixed_contract()
                fixed_positions = loaded_positions if fixed_positions is None else fixed_positions
                in_fixed_pose = loaded_in_pose if in_fixed_pose is None else in_fixed_pose
            self.fixed_positions = self._validate_fixed_positions(fixed_positions)
            self.in_fixed_pose = in_fixed_pose
            self.model = ModelProbe(start_profile, joint_positions=self.fixed_positions)
        else:
            self.fixed_positions = self.in_fixed_pose = None
            self.model = ModelProbe(start_profile)
        self.mapping = HandMapping(self.model.home)
        self.enabled = False
        self.latched = False
        self.fresh = False
        self.prev_x = self.prev_b = None
        self.a_since = None
        self.a_ready = False
        self.start_stamp = 0
        self.needs_open_triggers = True
        self.home_stopped = set()
        self.retry_label = ""
        self.retry_not_before = 0
        self.fixed_phase = "stopped" if fixed_task_start else None
        self.fixed_hint = ""
        self.arm_status = {}
        self.observations = {}
        self.latest_input_stamp = 0
        self.latest_input_now = None
        self.latest_triggers = (1., 1.)
        self.active_episode = None
        self.saved_episode = None
        self.last_completed_episode = -1
        self.fixed_proofs = {}
        self.begin_request_ns = None
        self.end_request_ns = self.end_epoch = None
        self.a_return_ready = False
        self.return_last_now = None
        self.hold_q = self._fixed_q() if fixed_task_start else None
        self.target_trace = TargetGapTrace()
        self._trace_solve_started = self._trace_solve_done = None

    @staticmethod
    def _validate_fixed_positions(value):
        if set(value) != {"right_arm", "left_arm"}:
            raise ValueError("fixed start must define right_arm and left_arm")
        result = {}
        for side in SIDES:
            q = np.asarray(value[side + "_arm"], dtype=float)
            if q.shape != (8,) or not np.isfinite(q).all():
                raise ValueError(f"invalid fixed start for {side}")
            result[side + "_arm"] = q.copy()
        return result

    def _fixed_q(self):
        return {side: self.fixed_positions[side + "_arm"].copy() for side in SIDES}

    def emit(self, name, value, stamp, metadata=None):
        self.send(name, value, {"timestamp": stamp, **(metadata or {})})

    def _emit_positions(self, targets, stamp, input_stamp=None):
        for side in SIDES:
            status = self.arm_status.get(side, {})
            metadata = {}
            if type(status.get("epoch")) is int:
                metadata["start_epoch"] = status["epoch"]
                if (self.end_epoch == status["epoch"] and self.fixed_phase in
                        ("saving", "returning_fixed", "return_verify", "ready_to_begin")):
                    metadata["fixed_post_end"] = True
            self.emit("position_" + side, build_qpos_output(targets[side]), stamp, metadata)
        rx = stamp if input_stamp is None else input_stamp
        self.emit("vr_receive_times", pa.array([rx], type=pa.int64()), rx)
        self.fresh = True
        sent = time.time_ns()
        solve_started = self._trace_solve_started
        solve_done = self._trace_solve_done
        if solve_started is None:
            solve_started = solve_done = sent
        self.target_trace.finish(solve_started, solve_done, sent)
        self._trace_solve_started = self._trace_solve_done = None

    def _common_epoch(self):
        epochs = [self.arm_status.get(side, {}).get("epoch") for side in SIDES]
        return epochs[0] if type(epochs[0]) is int and epochs[0] == epochs[1] else None

    def _both_status(self, value):
        epoch = self._common_epoch()
        return epoch is not None and all(
            self.arm_status.get(side, {}).get("value") == value for side in SIDES
        )

    def _fresh_input(self, now_ns=None):
        now_ns = time.time_ns() if now_ns is None else now_ns
        return (type(self.latest_input_stamp) is int
                and 0 <= now_ns - self.latest_input_stamp < int(TIMEOUT * 1e9))

    def _fresh_observations(self, now_ns=None, require_fixed=False):
        now_ns = time.time_ns() if now_ns is None else now_ns
        epoch = self._common_epoch()
        if epoch is None:
            return False
        for side in SIDES:
            obs = self.observations.get(side)
            if (obs is None or obs["epoch"] != epoch
                    or not 0 <= now_ns - obs["stamp"] < int(TIMEOUT * 1e9)):
                return False
            if require_fixed and not self.in_fixed_pose(side, obs["q"]):
                return False
        return True

    def _fixed_ready(self, now_ns=None):
        return (self._both_status("aligned")
                and self._fresh_input(now_ns)
                and max(self.latest_triggers) <= .05
                and self._fresh_observations(now_ns, require_fixed=True))

    def _operator(self, action, stamp, **metadata):
        epoch = self._common_epoch()
        if epoch is None:
            return False
        self.emit("operator", pa.array([action]), stamp,
                  {"start_epoch": epoch, **metadata})
        return True

    def _new_model(self):
        if self.fixed_task_start:
            self.model = ModelProbe(self.start_profile, joint_positions=self.fixed_positions)
        else:
            self.model = ModelProbe(self.start_profile)
        self.mapping = HandMapping(self.model.home)

    def invalidate(self, stamp, reason="输入或控制状态改变"):
        if self.fresh:
            print(f"hand-delta: 暂停输出目标：{reason}", flush=True)
            self.emit("vr_receive_times", pa.array([0], type=pa.int64()), stamp)
        self.fresh = False
        self.a_ready = False
        self.a_since = self.prev_x = None
        self.mapping.reset("re-align with Y")
        if self.fixed_task_start:
            self.a_return_ready = False
            self.return_last_now = None
            if (self.fixed_phase == "ready_to_begin" and self.end_epoch is not None) or self.fixed_phase in ("aligning_fixed", "awaiting_fixed_ready", "tracking", "tracking_gap", "saving", "failed_hold",
                                    "saved_wait_return",
                                    "returning_fixed", "return_verify", "home_wait_save"):
                self.fixed_phase = "failed_hold"
                self.fixed_hint = reason + "；不会自动恢复或回位"
            elif self.enabled:
                self.fixed_phase = ("ready_to_begin" if self._both_status("aligned")
                                    else "waiting_anchor_x" if self._both_status("started")
                                    else "waiting_started")
                self.fixed_hint = reason + "；松开 X 后重新确认"

    def arm(self, command, stamp):
        self.invalidate(stamp)
        self.latched |= command == "soft_stop"
        self.enabled = command == "start" and not self.latched
        if self.enabled:
            self.home_stopped.clear()
            self.start_stamp = stamp
            self.needs_open_triggers = True
            # A new driver start goes through its home/trigger alignment again.
            self._new_model()
            if self.fixed_task_start:
                self.arm_status.clear()
                self.observations.clear()
                self.hold_q = self._fixed_q()
                self.fixed_phase = "waiting_started"
                self.fixed_hint = "等待双臂 STARTED；不会自动发送固定任务目标"
                self.active_episode = self.saved_episode = None
                self.fixed_proofs.clear()
                self.begin_request_ns = None
                self.end_request_ns = self.end_epoch = None
        elif self.fixed_task_start:
            self.fixed_phase = "stopped"
            self.fixed_hint = "双臂未启用；沿用松开后长按 A 的启动流程"

    def retry_stop(self, side, stamp, reason="home_miss"):
        self.retry_label = "遥操目标中断" if reason == "input_timeout" else "宽起点未到"
        self.home_stopped.add(side)
        self.retry_not_before = stamp
        self.enabled = False
        self.invalidate(stamp)  # A held during shutdown must first be released.
        if self.fixed_task_start:
            self.fixed_phase = "stopped"

    def tick(self, now, stamp):
        if self.fixed_phase == "tracking_gap":
            if (now - self.latest_input_now >= TRACKING_GRACE_S or
                    stamp - self.latest_input_stamp >= int(TRACKING_GRACE_S * 1e9)):
                self.invalidate(stamp, "手柄追踪未在 1 秒内恢复")
            return
        if self.mapping.last_rx is not None and now - self.mapping.last_rx >= TIMEOUT:
            self.invalidate(stamp, "手柄输入到达超时")
            self.mapping.expire(now)

    def status(self, side, value, metadata, now_ns=None):
        if not self.fixed_task_start:
            return
        stamp = _timestamp_ns(metadata.get("timestamp"))
        epoch = metadata.get("start_epoch")
        if value not in ("stopped", "started", "aligned") or type(epoch) is not int:
            return
        # The driver's initial STOPPED has no source timestamp and can overtake
        # the bootstrap start command on independent graph edges.
        if self.enabled and (
                stamp is None or stamp < self.start_stamp
                or (value == "stopped" and epoch == 0)):
            return
        prior = self.arm_status.get(side)
        if prior is not None and epoch < prior["epoch"]:
            return
        self.arm_status[side] = {"value": value, "epoch": epoch,
                                 "stamp": stamp if stamp is not None else now_ns or time.time_ns()}
        if value == "stopped":
            self.enabled = False
            self.fixed_phase = "stopped"
            self.fixed_hint = "驱动已停止；不自动回位，沿用长按 A 的重新启动流程"
            self.a_since = self.prev_x = None
            return
        if self.enabled and self._both_status("started") and self.fixed_phase == "waiting_started":
            self.fixed_phase = "waiting_anchor_x"
            self.fixed_hint = "松开双扳机和 X，再按一次 X 锚定双手并对齐固定任务位"
            self.prev_x = None
        self._maybe_begin(now_ns)
        self._verify_return(now_ns)

    def observation(self, side, value, metadata, now_ns=None):
        if not self.fixed_task_start:
            return
        try:
            if pa.types.is_struct(value.type):
                q = np.asarray(value.field("qpos")[0].as_py(), dtype=float)
            else:
                q = np.asarray(value.to_pylist(), dtype=float).reshape(-1)
        except (AttributeError, TypeError, ValueError):
            return
        stamp = _timestamp_ns(metadata.get("observation_timestamp"))
        epoch = metadata.get("start_epoch")
        if q.shape != (8,) or not np.isfinite(q).all() or stamp is None or type(epoch) is not int:
            return
        self.observations[side] = {"q": q, "stamp": stamp, "epoch": epoch}
        self._maybe_begin(now_ns)
        self._verify_return(now_ns)

    def _maybe_begin(self, now_ns=None):
        if self.fixed_phase != "aligning_fixed" or not self._fixed_ready(now_ns):
            return
        stamp = self.latest_input_stamp
        self.fixed_phase = "awaiting_fixed_ready"
        self.fixed_hint = "固定任务位已由双臂新鲜反馈确认；等待 Recorder fixed_ready"
        self.begin_request_ns = stamp
        self._operator("fixed_begin", stamp)

    def fixed_ui_status(self, value, metadata):
        if (not self.fixed_task_start or value != "begin_rejected"
                or self.fixed_phase != "awaiting_fixed_ready"
                or self.active_episode is not None
                or metadata.get("request_ns") != self.begin_request_ns):
            return
        self.fixed_phase = "ready_to_begin"
        self.fixed_hint = "UI 拒绝了本次开始请求；松开 X 后可重新确认"
        self.begin_request_ns = None
        self.prev_x = None

    def recording_status(self, value, metadata):
        if not self.fixed_task_start:
            return
        episode = metadata.get("episode_number")
        if type(episode) is not int:
            return
        if value == "started":
            if self.fixed_phase != "awaiting_fixed_ready":
                return
            if episode <= self.last_completed_episode or self.active_episode not in (None, episode):
                return
            self.active_episode = episode
            self.fixed_proofs = {
                proof_episode: proof
                for proof_episode, proof in self.fixed_proofs.items()
                if proof_episode >= episode
            }
            self._consume_fixed_proof()
            return
        if value == "sealed:success":
            boundary = metadata.get("episode_end_timestamp_ns")
            if (episode == self.active_episode and self.fixed_phase == "saving"
                    and self.end_epoch is not None and self._common_epoch() == self.end_epoch
                    and type(boundary) is int and self.end_request_ns <= boundary <= time.time_ns()
                    and self._fresh_input() and self._return_ready()):
                self._begin_return(time.monotonic())
            return
        if not value.startswith("ended:") or episode != self.active_episode:
            return
        result = value.split(":", 1)[1]
        if result == "success" and self.fixed_phase in ("saving", "returning_fixed", "return_verify", "home_wait_save"):
            self.saved_episode = episode
            self.active_episode = None
            if self.fixed_phase == "home_wait_save":
                self.fixed_phase = "ready_to_begin"
                self.fixed_hint = "已保存并回到固定起点；可按 X 开下一条"
                self.prev_x = None
            elif self.fixed_phase == "saving":
                self.fixed_phase = "saved_wait_return"
                self.fixed_hint = "已保存；X 回位条件未满足。确认空载净空后可长按 A 尝试回位"
                self.a_return_ready = False
                self.a_since = None
        else:
            self.fixed_phase = "failed_hold"
            self.fixed_hint = f"episode {episode} 结束为 {result}；不自动回位"
            self.active_episode = None
        self.last_completed_episode = max(self.last_completed_episode, episode)
        self.fixed_proofs.pop(episode, None)

    def fixed_start_status(self, value, metadata):
        if not self.fixed_task_start or value not in ("fixed_ready", "fixed_failed"):
            return
        episode = metadata.get("episode_number")
        if type(episode) is not int or episode <= self.last_completed_episode:
            return
        self.fixed_proofs[episode] = value
        self._consume_fixed_proof()

    def _consume_fixed_proof(self):
        if self.active_episode is None:
            return
        proof = self.fixed_proofs.get(self.active_episode)
        if proof == "fixed_failed":
            self.fixed_phase = "failed_hold"
            self.fixed_hint = "Recorder 固定起点证明失败；不继续跟踪或自动回位"
        elif proof == "fixed_ready" and self.fixed_phase == "awaiting_fixed_ready":
            # Reanchor only on the next accepted live packet. A proof edge must
            # never revive cached hands or bypass the released-trigger gate.
            self.fixed_hint = "Recorder fixed_ready；等待下一帧新鲜、扳机松开的双手位姿后重新锚定"

    def _verify_return(self, now_ns=None):
        if (self.fixed_phase == "return_verify"
                and self._both_status("aligned")
                and self._fresh_observations(now_ns, require_fixed=True)):
            self.hold_q = self._fixed_q()
            # Reset the solver's internal state as well as the visible target.
            # The prior episode may have ended far from this fixed joint pose.
            rx, source_t = self.mapping.last_rx, self.mapping.last_t
            self._new_model()
            self.mapping.last_rx, self.mapping.last_t = rx, source_t
            self.fixed_phase = "ready_to_begin" if self.active_episode is None else "home_wait_save"
            self.fixed_hint = ("固定任务位回位和保存已确认；松开 X 后按 X 开始下一条"
                               if self.active_episode is None else "已回到固定起点，正在保存；暂不开下一条")
            self.prev_x = None

    def _disabled_a(self, p, now, stamp):
        if self.enabled:
            return
        if not p["a"]:
            self.a_since, self.a_ready = None, True
        elif (self.a_ready and not self.enabled and not self.latched
              and len(self.home_stopped) != 1):
            if self.a_since is None:
                self.a_since = now
            elif now - self.a_since >= 1.5:
                self.emit("operator", pa.array(["arm_start"]), stamp)
                self.a_ready = False

    def _return_ready(self):
        ready = (self.enabled and self._both_status("aligned")
                 and max(self.latest_triggers) <= .05
                 and self._fresh_observations(require_fixed=False))
        if ready:
            for side in SIDES:
                measured = self.observations[side]["q"]
                ready &= bool(
                    abs(measured[7] - self.fixed_positions[side + "_arm"][7])
                    <= GRIPPER_OPEN_TOLERANCE_RAD
                    and abs(self.hold_q[side][7] - self.fixed_positions[side + "_arm"][7])
                    <= GRIPPER_OPEN_TOLERANCE_RAD
                    and np.max(np.abs(measured - self.hold_q[side]))
                    <= RETURN_START_MAX_ERROR_RAD
                )
        return ready

    def _start_return_if_confirmed(self, p, now, stamp):
        if self.fixed_phase != "saved_wait_return":
            return
        if not p["a"]:
            self.a_since = None
            self.a_return_ready = True
            return
        if not self.a_return_ready:
            return
        if not self._return_ready():
            self.a_since = None
            self.a_return_ready = False
            self.fixed_hint = (
                "回位确认取消：需重新松开 A，且双臂 ALIGNED、反馈新鲜、"
                "双夹爪已空载全开、实测与保持目标连续；否则使用正常停机恢复"
            )
            return
        if self.a_since is None:
            self.a_since = now
            return
        if now - self.a_since < 1.5:
            return
        self._begin_return(now)

    def _begin_return(self, now):
        self.hold_q = {
            side: self.observations[side]["q"].copy() for side in SIDES
        }
        self.end_epoch = self._common_epoch()
        self.return_last_now = now
        self.fixed_phase = "returning_fixed"
        self.fixed_hint = "已人工确认空载；正从新鲜实测关节有界回到固定任务位"
        self.a_return_ready = False
        self.a_since = None

    def _return_step(self, now):
        if self.fixed_phase != "returning_fixed":
            return
        dt = min(max(0., now - self.return_last_now), RETURN_MAX_DT_S)
        step = RETURN_SPEED_RAD_S * dt
        complete = True
        for side in SIDES:
            target = self.fixed_positions[side + "_arm"]
            delta = target - self.hold_q[side]
            self.hold_q[side] += np.clip(delta, -step, step)
            complete &= bool(np.all(np.abs(delta) <= step))
        self.return_last_now = now
        if complete:
            self.hold_q = self._fixed_q()
            self.fixed_phase = "return_verify"
            self.fixed_hint = "固定目标已发完；等待双侧新鲜反馈逐侧确认到位"

    def _fixed_packet(self, p, now, stamp):
        triggers = [p.get(k) for k in ("rt", "lt")]
        if (any(type(v) not in (int, float) or not 0 <= v <= 1 for v in triggers)
                or any(p.get(k) not in (0, 1) for k in ("a", "x"))):
            self.invalidate(stamp)
            return
        self.tick(now, stamp)
        # After finish-X, joint-space return uses robot feedback, not hand poses.
        # Keep a live stop-button stream; never synthesize VR pose freshness.
        post_end = self.end_epoch is not None and self.fixed_phase in (
            "saving", "returning_fixed", "return_verify", "home_wait_save", "ready_to_begin")
        if post_end and (self.fixed_phase != "ready_to_begin" or any(p.get(k) != 0 for k in ("v","vl","vr"))):
            t = p.get("t")
            if (not self.enabled or self._common_epoch() != self.end_epoch or not self._both_status("aligned")
                    or p.get("b") != 0 or type(t) not in (float, int) or not np.isfinite(t)
                    or (self.mapping.last_t is not None and t <= self.mapping.last_t)
                    or not 0 <= time.time_ns() - stamp < int(TIMEOUT*1e9)
                    or not self._fresh_observations()
                    or max(triggers) > .05):
                self.invalidate(stamp, "X 后回位条件改变或反馈过期")
                return
            self.mapping.last_rx, self.mapping.last_t = now, t
            self.latest_input_now, self.latest_input_stamp = now, stamp
            self.latest_triggers = tuple(triggers)
            self.prev_x = bool(p["x"])
            self._return_step(now)
            for side in SIDES:
                self.emit("position_"+side, build_qpos_output(self.hold_q[side]), stamp,
                          {"start_epoch": self.end_epoch, "fixed_post_end": True})
            self._verify_return()
            return
        recovery = self.fixed_phase == "tracking_gap"
        allow_stale = self.fixed_phase in ("tracking", "tracking_gap") and self.enabled
        hands = self.mapping.observe(p, now, allow_stale=allow_stale,
                                     timeout=TRACKING_GRACE_S if recovery else TIMEOUT)
        if hands is None:
            if allow_stale and self.mapping.status == STALE_TRACKING:
                if not recovery:
                    self.gap_epoch = self._common_epoch()
                    self.fixed_phase = "tracking_gap"
                    self.fixed_hint = "手柄追踪短暂过期：暂停目标，等待新鲜双手位姿"
                    print("hand-delta: " + self.fixed_hint, flush=True)
                self.prev_x = None
                return
            self.invalidate(stamp, self.mapping.status)
            return
        if recovery:
            if (not self._both_status("aligned") or self._common_epoch() != self.gap_epoch
                    or time.time_ns() - self.latest_input_stamp >= int(TRACKING_GRACE_S * 1e9)):
                self.invalidate(stamp, "追踪恢复时启动状态已变或输入已超时")
                return
            if max(abs(v-old) for v, old in zip(triggers, self.latest_triggers)) > .05:
                self.fixed_hint = "已找到双手；请将扳机恢复至暂停前开度"
                return
            self.fixed_phase = "tracking"
            self.fixed_hint = "手柄追踪已恢复，继续本条；X 结束"
        self.latest_input_stamp = stamp
        self.latest_input_now = now
        self.latest_triggers = tuple(triggers)
        self._disabled_a(p, now, stamp)
        if not self.enabled:
            self.prev_x = bool(p["x"])
            return

        self._start_return_if_confirmed(p, now, stamp)
        rising_x = self.prev_x is False and bool(p["x"])
        if rising_x and self.fixed_phase == "waiting_anchor_x":
            if (max(triggers) <= .05 and self._both_status("started")
                    and self.mapping.reanchor(hands)):
                self.fixed_phase = "aligning_fixed"
                self.fixed_hint = "持续发送固定关节与全开夹爪目标；等待双臂 ALIGNED 和逐侧反馈"
        elif rising_x and self.fixed_phase == "ready_to_begin":
            if self.mapping.reanchor(hands) and self._fixed_ready():
                self.end_epoch = self.end_request_ns = None
                self.fixed_phase = "awaiting_fixed_ready"
                self.fixed_hint = "等待 Recorder fixed_ready"
                self.begin_request_ns = stamp
                self._operator("fixed_begin", stamp)
            else:
                self.fixed_hint = "X 未通过：固定姿态、epoch、反馈或输入不新鲜"
        elif rising_x and self.fixed_phase == "tracking" and self.active_episode is not None:
            self.fixed_phase = "saving"
            self.end_request_ns = stamp
            self.end_epoch = self._common_epoch() if self._return_ready() else None
            self.fixed_hint = ("已停止跟随；录制截断后回到宽起点" if self.end_epoch is not None
                               else "已停止跟随；本次未满足空爪回位条件，不自动回位")
            self._operator("fixed_end", stamp, episode_number=self.active_episode)
        self.prev_x = bool(p["x"])

        if (self.fixed_phase == "awaiting_fixed_ready"
                and self.active_episode is not None
                and self.fixed_proofs.get(self.active_episode) == "fixed_ready"
                and max(triggers) <= .05):
            if self.mapping.reanchor(hands):
                self.fixed_phase = "tracking"
                self.fixed_hint = "固定起点已记录；手柄已重新锚定，X 结束本条"

        if self.fixed_phase == "tracking":
            resume_from = (self.model.kin.fk_bimanual(self.hold_q["right"], self.hold_q["left"])
                           if recovery else None)
            targets = self.mapping.map_hands(hands, resume_from=resume_from)
            if targets is None:
                self.invalidate(stamp, self.mapping.status)
                return
            if recovery:
                if not self._fresh_input():
                    self.invalidate(time.time_ns(), "恢复帧已过期")
                    return
                self._emit_positions(self.hold_q, stamp)
                return
            for side, trigger in zip(SIDES, triggers):
                self.model.kin.set_target(side, targets[side])
                self.model.kin.set_gripper(side, _map_trigger_to_gripper(trigger, side))
            self._trace_solve_started = time.time_ns()
            q = self.model.kin.solve()
            if q is None or not np.isfinite(q).all():
                self.invalidate(stamp, "IK 未给出有效关节目标")
                return
            solved = self._trace_solve_done = time.time_ns()
            if not 0 <= solved - stamp < int(TIMEOUT * 1e9):
                self.invalidate(solved, "求解完成时输入已过期")
                return
            self.hold_q = {"right": q[:8].copy(), "left": q[8:].copy()}
            self._emit_positions(self.hold_q, solved, stamp)
            return

        if self.fixed_phase == "returning_fixed":
            if not self._fresh_observations(require_fixed=False):
                self.invalidate(stamp, "回位期间机械臂反馈过期")
                return
            self._return_step(now)

        if self.fixed_phase in (
                "aligning_fixed", "awaiting_fixed_ready", "saving",
                "saved_wait_return", "returning_fixed", "return_verify",
                "ready_to_begin"):
            self._emit_positions(self.hold_q, stamp)
            self._maybe_begin()
            self._verify_return()

    def packet(self, p, now, stamp):
        self._trace_solve_started = self._trace_solve_done = None
        if not isinstance(p, dict):
            self.invalidate(stamp)
            return
        if p.get("b") == 1:
            if self.prev_b is not True:
                self.emit("arm_command", pa.array(["stop"]), stamp)
            self.prev_b = True
            self.enabled = False
            self.invalidate(stamp)
            if self.fixed_task_start:
                self.fixed_phase = "stopped"
                self.fixed_hint = "B 已请求停臂；不会自动回位"
            return
        self.prev_b = False
        if stamp < self.retry_not_before or (self.enabled and stamp < self.start_stamp):
            return
        if self.fixed_task_start:
            self._fixed_packet(p, now, stamp)
            return

        triggers = [p.get(k) for k in ("rt", "lt")]
        if (any(type(v) not in (int, float) or not 0 <= v <= 1 for v in triggers)
                or any(p.get(k) not in (0, 1) for k in ("a", "x"))):
            self.invalidate(stamp)
            return
        self.tick(now, stamp)
        if self.enabled and self.needs_open_triggers and max(triggers) > 0.05:
            self.invalidate(stamp)
            return
        targets = self.mapping.update(p, now)
        if self.mapping.status.startswith("UDP received; rejected"):
            self.invalidate(stamp, self.mapping.status)
            return
        self._disabled_a(p, now, stamp)
        if targets is None or not self.enabled:
            if self.fresh:
                self.invalidate(stamp, self.mapping.status)
            self.prev_x = None
            return
        self.needs_open_triggers = False
        for s, trigger in zip(SIDES, triggers):
            self.model.kin.set_target(s, targets[s])
            self.model.kin.set_gripper(s, _map_trigger_to_gripper(trigger, s))
        self._trace_solve_started = time.time_ns()
        q = self.model.kin.solve()
        if q is None or not np.isfinite(q).all():
            self.invalidate(stamp, "IK 未给出有效关节目标")
            return
        solved = self._trace_solve_done = time.time_ns()
        if not 0 <= solved - stamp < int(TIMEOUT * 1e9):
            self.invalidate(solved, "求解完成时输入已过期")
            return
        self._emit_positions({"right": q[:8], "left": q[8:]}, solved, stamp)
        if self.prev_x is False and p["x"]:
            self.emit("operator", pa.array(["toggle"]), stamp)
        self.prev_x = bool(p["x"])


@contextmanager
def hand_source(usb, runtime_dir=None):
    if usb:
        from hand_usb_source import UsbPoseNotReady, UsbSource
        ready = runtime_dir / "usb-leader-ready" if runtime_dir else None
        try:
            with UsbSource() as source:
                try:
                    source.wait_tracked()
                except UsbPoseNotReady:
                    if runtime_dir:
                        (runtime_dir / "usb-start-pose-unconfirmed").touch()
                    raise
                if ready:
                    ready.touch(exist_ok=False)
                yield source
        except BaseException:
            if runtime_dir:
                (runtime_dir / "gravity-trial.fault").touch()
            raise
        finally:
            if ready:
                ready.unlink(missing_ok=True)
        return
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_TIMESTAMPNS", 35), 1)
        sock.bind(("10.42.0.1", 5006))
        sock.setblocking(False)
        yield sock


def main():
    # Linux x86_64 SO_TIMESTAMPNS: use kernel arrival time, not Dora dequeue
    # time. An old UDP backlog must not acquire fresh robot-command timestamps.
    timestampns = getattr(socket, "SO_TIMESTAMPNS", 35)
    timespec = struct.Struct("@ll")
    parser = argparse.ArgumentParser()
    parser.add_argument("--usb", action="store_true", help="physical USB ADB only; no Wi-Fi fallback")
    parser.add_argument("--usb-runtime-dir", type=Path)
    parser.add_argument("--start-profile", choices=("official", PROFILE), default="official")
    parser.add_argument("--fixed-task-start", action="store_true",
                        help="opt in to fixed demonstrated task start and one-X recording")
    args = parser.parse_args()
    node = dora.Node()
    leader = DeltaLeader(node.send_output, args.start_profile, args.fixed_task_start)
    if args.usb and (not args.fixed_task_start or args.usb_runtime_dir is None):
        parser.error("USB robot leader requires a staged fixed-start runtime")
    with hand_source(args.usb, args.usb_runtime_dir) as sock:
        peer = None
        latest = None
        buttons = ButtonFeed()
        next_display = 0.
        route = "USB" if args.usb else "UDP"
        input_state = f"等待 Quest {route} 手柄包"
        last_logged = None
        last_input = None
        previous_buttons = None
        for event in node:
            if event["type"] != "INPUT":
                continue
            now_ns = time.time_ns()
            if event["id"] == "arm_state":
                source_stamp = _timestamp_ns(event["metadata"].get("timestamp"))
                leader.arm(event["value"][0].as_py(),
                           now_ns if source_stamp is None else source_stamp)
                continue
            if event["id"] in ("status_left", "status_right"):
                side = event["id"].removeprefix("status_")
                value = event["value"][0].as_py()
                leader.status(side, value, event["metadata"], now_ns)
                if (event["metadata"].get("home_retry") is True and value == "stopped"):
                    leader.retry_stop(side, now_ns, event["metadata"].get("retry_reason"))
                continue
            if event["id"] in ("obs_left", "obs_right"):
                leader.observation(event["id"].removeprefix("obs_"), event["value"],
                                   event["metadata"], now_ns)
                continue
            if event["id"] == "recording_status":
                leader.recording_status(event["value"][0].as_py(), event["metadata"])
                continue
            if event["id"] == "fixed_start_status":
                leader.fixed_start_status(event["value"][0].as_py(), event["metadata"])
                continue
            if event["id"] == "fixed_ui_status":
                leader.fixed_ui_status(event["value"][0].as_py(), event["metadata"])
                continue
            now, wall = time.monotonic(), now_ns
            leader.tick(now, wall)
            if now >= next_display:
                link = ("Quest 数据流中断" if input_state == "已收到 Quest 手柄包"
                        and last_input is not None and now - last_input >= TIMEOUT else input_state)
                if link != last_logged:
                    print(f"hand-delta {route}: {link}", flush=True)
                    last_logged = link
                note = ("软件停止已锁定" if leader.latched else
                        leader.retry_label + "；两臂已确认失能。确认路径净空后，松开再长按 A 1.5 秒" if len(leader.home_stopped) == 2 else
                        leader.retry_label + "；等待另一侧停止状态，暂不能重试" if leader.home_stopped else
                        leader.fixed_hint if leader.fixed_task_start and leader.fixed_hint else
                        "机械臂输入未启用" if not leader.enabled else None)
                frame = sample(leader.mapping, leader.model.home, latest,
                               leader.fresh and leader.fixed_phase != "tracking_gap", now, note)
                frame["buttons"] = buttons.snapshot()
                frame["link"] = link
                if leader.fixed_task_start:
                    frame["fixed_phase"] = leader.fixed_phase
                    frame["operator_hint"] = leader.fixed_hint
                node.send_output("hand_monitor", pa.array([json.dumps(frame)]))
                next_display = now + .1
            if event["id"] != "tick":
                continue
            drained = sock.poll(previous_buttons) if args.usb else drain_kernel_packets(
                sock, timestampns, timespec, None, TIMEOUT,
                peer=peer, previous_buttons=previous_buttons, single=not leader.fixed_task_start,
            )
            previous_buttons = drained.button_state
            if not drained.packets:
                if drained.reason is not None:
                    input_state = drained.reason
                    if drained.foreign_source is None or input_state.startswith("UDP 包被拒绝"):
                        leader.invalidate(wall)
                continue
            for received in drained.packets:
                p, stamp, source = (
                    received.packet, received.stamp_ns, received.source)
                dequeue = time.time_ns()
                age = (dequeue - stamp) / 1e9
                if not 0 <= age < TIMEOUT and not (isinstance(p, dict) and p.get("b") == 1):
                    leader.invalidate(dequeue, "队列中的控制包已过期")
                    break
                leader.target_trace.begin(received, dequeue, drained.received, drained.coalesced)
                arrival = time.monotonic() - age
                leader.packet(p, arrival, stamp)
                buttons.observe(p, stamp / 1e9)
                if received.stop_only:
                    input_state = "已处理 B 停止；未放行同批运动包"
                    break
                last_input = arrival
                input_state = ("已收到 Quest 手柄包" if isinstance(p, dict)
                               and any(k in p for k in "xyab")
                               else "收到 UDP，但没有有效的手柄按键字段")
                for key, pressed_at in buttons.edges.items():
                    if pressed_at == stamp / 1e9 and buttons.down.get(key):
                        print(
                            f"hand-delta {route}: physical {key.upper()} down "
                            "(not command acknowledgement)",
                            flush=True,
                        )
                latest = p
                if peer is None and leader.mapping.last_t is not None:
                    peer = source


if __name__ == "__main__":
    main()
