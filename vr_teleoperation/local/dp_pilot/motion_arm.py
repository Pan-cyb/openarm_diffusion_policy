"""Per-arm supervised motion owner; all position writes use the official driver."""
import argparse
from collections import deque
import hashlib
import json
import select
import socket
import signal
import time

import numpy as np

from live_arm_probe import await_enable, before_refresh, fresh, open_probe
from task_reference import ACTION_ACCEPT_AGE_NS, ACTION_REPLACEMENT_WAIT_NS, CAPTURE_WIDE_HOME, DEC02_27, DEMO, DEMO_ID, DEMO_FRAME, HOME_LABEL, RELEASE
from gravity_profile import DEFAULT_PERCENT

LEASE = .50
TRIAL_SECONDS = 60 if DEC02_27 else 45
JOINT_RATE = .30
GRIP_RATE = .50
POLICY_RESPONSE_S = .18
LEFT_J5_PREDICTION_BOUND = .50


def prediction_bounds(arch, side):
    bounds = np.array([.65 if arch == "official-cnn" else .35]*7 + [1.05])
    if arch != "official-cnn" and side == "left":
        bounds[4] = LEFT_J5_PREDICTION_BOUND
    return bounds


def task_start_pose(side, limits):
    with np.load(DEMO, allow_pickle=False) as episode:
        row = episode["obs"][DEMO_FRAME].astype("<f4")
    if row.shape != (16,) or hashlib.sha256(row.tobytes()).hexdigest() != RELEASE.pose_sha256:
        raise ValueError(f"episode {DEMO_ID} 第 {DEMO_FRAME} 帧反馈与核对记录不符")
    q = row[{"left":slice(0,8), "right":slice(8,16)}[side]].astype(float)
    if not np.all((limits[:,0] <= q) & (q <= limits[:,1])):
        raise ValueError(f"episode {DEMO_ID} 起点超出关节限位")
    return q


def pose_error(q, pose):
    return f"目标={pose.round(3).tolist()} 实测={q.round(3).tolist()} 偏差(实测-目标, rad)={(q-pose).round(3).tolist()}"


def check_tracking(last, q):
    error = np.abs(last-q)
    if not np.isfinite(error).all() or np.any(error > [.15]*7+[.55]):
        raise RuntimeError("跟踪偏差过大：" + pose_error(q,last))


def check_pose_hold(now, since, q, pose):
    if now-since > 30:
        raise RuntimeError("到位待命达到 30 秒上限")
    if np.any(np.abs(q-pose) > .10):
        raise RuntimeError("待命时偏离目标：" + pose_error(q,pose))


class ArrivalWindow:
    """Only extend settling for axes that are demonstrably closing their errors."""
    def __init__(self, start, nominal):
        self.start, self.nominal = start, nominal
        self.history = deque()

    def check(self, now, q, pose):
        err = np.abs(q-pose)
        self.history.append((now,err))
        while len(self.history)>1 and self.history[1][0] <= now-.5:
            self.history.popleft()
        elapsed = now-self.start
        if elapsed <= self.nominal: return
        since, prior = self.history[0]
        outside = err > .08
        # Preserve the full in-tolerance dwell even when the last axis enters late.
        if (elapsed > self.nominal+2. or now-since < .49 or
                np.any((prior-err)[outside] < .005)):
            raise RuntimeError("到位超时或超差轴未持续趋近：" + pose_error(q,pose))


def accept_target(value, q, limits, stamp, now, *, side=None, arch=None):
    x = np.asarray(value, dtype=float)
    q = np.asarray(q, dtype=float)
    if type(stamp) != int or not 0 <= now-stamp < ACTION_ACCEPT_AGE_NS:
        raise ValueError(f"expired action: age_ms={(now-stamp)/1e6:.1f}" if type(stamp) is int
                         else "invalid action timestamp")
    if x.shape != (8,) or q.shape != (8,) or not np.isfinite([x,q]).all():
        raise ValueError("invalid target/feedback")
    for i in np.flatnonzero((x < limits[:,0]) | (x > limits[:,1])):
        raise ValueError(f"outside official joint limits: J{i+1} 目标={x[i]:.4f} rad，"
                         f"限位={limits[i].tolist()}")
    upper = prediction_bounds(arch, side)
    lower = -upper
    for i in np.flatnonzero(((x-q) < lower) | ((x-q) > upper)):
        raise ValueError(f"predicted first target too far from feedback: J{i+1} "
                         f"目标={x[i]:.4f} 实测={q[i]:.4f} 差={x[i]-q[i]:.4f} "
                         f"允许偏差=[{lower[i]:.2f}, {upper[i]:+.2f}] rad")
    return x


def policy_step(last, target, dt):
    # Ease toward the current validated target; never coast toward an older one.
    dt = min(max(dt, 0.), .04)
    bound = np.array([JOINT_RATE]*7+[GRIP_RATE])*dt
    return last + np.clip(-np.expm1(-dt/POLICY_RESPONSE_S)*(target-last), -bound, bound)


class Control:
    def __init__(self, channel):
        self.sock = channel
        self.sock.setblocking(False)
        self.last_ping = time.monotonic()
        self.kind = "preflight"
        self.command = None
        self.pending = None
        self.last_anchor = 0
        self.peer_enabled = False
        self.wait_credit_s = 0.

    def wait_for_replacement(self, anchor, grace_ns, *, wall=time.time_ns, clock=time.monotonic_ns,
                             wait=select.select):
        """No dispatch in this gap. Neither heartbeats nor stale targets renew the deadline."""
        expires = anchor + 200_000_000 + grace_ns
        mono_end = clock() + grace_ns
        while True:
            self.check()
            now = wall()
            remaining = min(expires - now, mono_end - clock())
            if grace_ns <= 0 or now < anchor + 200_000_000 or remaining <= 0:
                raise RuntimeError("执行中预测已过期，未及时收到替换目标")
            if self.pending is not None:
                return
            wait([self.sock], [], [], remaining/1e9)

    def wait_policy_tick(self, *, clock=time.monotonic, wait=select.select):
        """Advance the next poll for a target, borrowing at most half an idle interval."""
        due = clock() + .014 + self.wait_credit_s
        self.wait_credit_s = 0.
        while True:
            now = clock()
            # A heartbeat must not trigger extra bus cycles. If we wake for a
            # target, pay the shortened wait back on the following idle interval.
            wake = due - .007 if self.pending is not None else due
            if now >= wake:
                self.wait_credit_s = max(0., due-now)
                return
            readable, _, _ = wait([self.sock], [], [], wake-now)
            if readable:
                self.check()

    def emit(self, kind, **fields):
        self.sock.send(json.dumps(dict(kind=kind, **fields),allow_nan=False).encode())

    def check(self):
        while True:
            try:
                data = self.sock.recv(8192)
            except BlockingIOError:
                break
            if not data:
                raise RuntimeError("PC disconnected")
            m = json.loads(data)
            if m["kind"] == "stop":
                raise RuntimeError("PC stop")
            if m["kind"] == "ping":
                stamp = m["mono"]
                if not 0 <= time.monotonic()-stamp <= LEASE:
                    raise RuntimeError("stale PC heartbeat")
                self.last_ping = stamp
            elif m["kind"] == "home" and self.kind == "preflight" and m["confirm"] == "START":
                self.command = "home"
            elif m["kind"] == "release_home" and self.kind == "await_peer":
                self.peer_enabled = True
            elif m["kind"] == "task_start" and self.kind == "home_ready":
                self.command = "task_start"
            elif m["kind"] == "replay" and self.kind == "ready" and getattr(self,"replay_mode",False):
                if not 0 < m["at"]-time.monotonic() <= .5 or hasattr(self,"replay_at"):
                    raise RuntimeError("invalid synchronized replay start")
                self.replay_at = m["at"]
            elif m["kind"] == "target" and self.kind in ("ready","running") and not getattr(self,"replay_mode",False):
                if m["stamp"] <= self.last_anchor:
                    raise RuntimeError("out-of-order policy target")
                self.last_anchor = m["stamp"]
                self.pending = m
            else:
                raise RuntimeError("unexpected motion message")
        if time.monotonic()-self.last_ping > LEASE:
            raise RuntimeError("PC heartbeat timeout")


def run(side, channel, replay_percent=None, gravity_percent=DEFAULT_PERCENT):
    from openarm_driver import Config, SingleArmDriver
    io = Control(channel)
    io.replay_mode = replay_percent is not None
    home_label = "固定回放加宽启动位" if io.replay_mode else HOME_LABEL
    wide_start = None
    label = side+"_arm"
    driver = None
    reason = "unknown"
    trace = deque(maxlen=192)
    stage = "连接前检查"
    def report(kind, **fields):
        try:
            io.emit(kind, **fields)
        except OSError:
            pass

    class MotionConfig(Config):
        def get_start_config(self):
            return wide_start if wide_start is not None else super().get_start_config()

        def get_stop_config(self):
            return {"moves": []}  # Never execute a parking trajectory on a fault.

        def get_gripper_posforce_limits(self):
            speed, torque = super().get_gripper_posforce_limits()
            return np.array([min(speed, GRIP_RATE), torque])

    class CheckedDriver(SingleArmDriver):
        def set_latest_state(self, *args, **kwargs):
            super().set_latest_state(*args, **kwargs)
            if getattr(self, "_mark_start_refresh", False):
                # Official start(): receive after enable, refresh_all, receive again.
                self._start_pending = before_refresh(groups)
                self._mark_start_refresh = False

        def _on_start(self):
            nonlocal stage
            stage = "启动/等待八轴使能回包"
            groups = [(self.openarm.get_arm(),7),(self.openarm.get_gripper(),1)]
            def read():
                return fresh(self.openarm,self.joint_offsets,groups,1)
            def read_enable():
                if self._start_pending is None:
                    return read()
                pending, self._start_pending = self._start_pending, None
                return fresh(self.openarm,self.joint_offsets,groups,1,pending=pending)
            if self._mark_start_refresh or self._start_pending is None:
                raise RuntimeError("未取得官方启动刷新前的八轴计数")
            await_enable(read_enable, io.check)
            stage = "已使能/等待双臂回位许可"
            io.kind = "await_peer"
            io.emit("enabled")
            deadline = time.monotonic() + 1.
            while not io.peer_enabled:
                io.check()
                io.emit("feedback", **read())
                if time.monotonic() >= deadline:
                    raise TimeoutError("双臂回位许可超时")
                time.sleep(.005)
            io.check()
            self.last_command = np.asarray(read()["q"], dtype=float)
            self.last_command_time_s = time.monotonic()
            io.kind = "homing"
            stage = "移动到" + home_label
            return super()._on_start()

        def send_position(self, position):
            io.check()  # Also interrupts the official homing interpolation between ticks.
            groups = [(self.openarm.get_arm(),7),(self.openarm.get_gripper(),1)]
            sample = fresh(self.openarm,self.joint_offsets,groups,1)
            self.observed = np.asarray(sample["q"])
            if io.kind != "running":
                io.emit("feedback", **sample)
            io.check()
            if io.kind == "running" and not 0 <= time.time_ns()-latest < 200_000_000:
                raise ExpiredVRTarget("action expired before dispatch")
            if io.replay_mode and io.kind in ("ready","replaying","end_hold"):
                if io.kind == "ready":
                    scale = ramp.step(time.monotonic(), replay_percent/100)
                else:
                    scale = ramp.scale
                tau = np.clip(scale*gravity.torque(sample["q"]), -CAP, CAP)
                self.openarm.arm.pending = sample["stamp"], sample["stamp"], tau
                try:
                    sent = super().send_position(position)
                finally:
                    self.openarm.arm.pending = None
                if sent:
                    io.emit("dispatch", **sample, phase=io.kind, index=replay_index, scale=scale,
                            tau_ff_nm=tau.tolist(), command=self.last_command.tolist(),
                            dispatch_ns=self.last_command_dispatch_timestamp_ns)
                return sent
            if not io.replay_mode:
                if io.kind=="running" and side=="left" and abs(position[4]-self.observed[4]) > .35:
                    raise RuntimeError("左 J5 下发前指令与新反馈偏差超过 0.35 rad")
                scale = ramp.step(time.monotonic(),gravity_percent/100)
                tau = np.clip(scale*gravity.torque(sample["q"]), -CAP, CAP)
                self.openarm.arm.pending = sample["stamp"], latest if io.kind=="running" else sample["stamp"], tau
                try:
                    sent = super().send_position(position)
                finally:
                    self.openarm.arm.pending = None
                if io.kind != "running":
                    return sent
                if sent:
                    io.emit("feedback", **sample, anchor_ns=latest,
                            dispatch_ns=self.last_command_dispatch_timestamp_ns,
                            command=self.last_command.tolist(), scale=scale, tau_ff_nm=tau.tolist())
                    if side=="left":
                        trace.append((latest, sample["stamp"], self.last_command_dispatch_timestamp_ns,
                                      float(target[4]), float(self.last_command[4]), float(self.observed[4])))
                return sent
            return super().send_position(position)

    try:
        import sys
        from pathlib import Path
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
        from vr_gravity import Bus, CAP, ExpiredVRTarget, Gravity, Ramp
        gravity, ramp = Gravity(side), Ramp(immediate=not io.replay_mode)
        if io.replay_mode:
            from field_reference import replay_config_type
            cfg = replay_config_type(MotionConfig)("openarm_pedestal")
        else:
            if CAPTURE_WIDE_HOME:
                from four_camera.hand_start import driver_config
                wide_start = driver_config()["start"]
            cfg = MotionConfig("openarm_pedestal")
        limits = cfg.get_joint_limits(label)
        if io.replay_mode:
            from field_reference import reference, DT
            replay, _ = reference(cfg)
            replay = replay[:, :8] if side=="left" else replay[:, 8:]
            replay_index = -1
            demo_pose = replay[0]
        else:
            demo_pose = task_start_pose(side, limits)
        pose = np.asarray(cfg.get_start_config()["moves"][-1]["position"][label])
        bus, offsets = open_probe(side)
        # Read-only identity/state gate before opening the motion-mode driver.
        initial = fresh(bus, offsets)
        io.last_ping = time.monotonic()
        io.emit("checked", limits=limits.tolist(), **initial)
        while io.command != "home":
            io.check()
            io.emit("feedback", **fresh(bus, offsets))
            time.sleep(.015)
        del bus
        io.kind = "homing"
        stage = "初始化运动驱动，检查未使能"
        driver = CheckedDriver(label,cfg)
        driver.openarm = Bus(driver.openarm)
        groups = [(driver.openarm.get_arm(),7),(driver.openarm.get_gripper(),1)]
        fresh(driver.openarm,driver.joint_offsets,groups)
        io.check()
        stage = "官方启动/回预设位"
        driver._mark_start_refresh = True
        driver._start_pending = None
        if not driver.start():
            raise RuntimeError("official homing rejected")
        stage = "回位后等待反馈到位"
        target = pose
        home_end = time.monotonic()
        arrival = ArrivalWindow(home_end,2.)
        tick = home_end
        goal_since = None
        ready_since = None
        latest = 0
        trial_started = None
        while True:
            io.check()
            sample = fresh(driver.openarm,driver.joint_offsets,groups,1)
            q = np.array(sample["q"])
            now = time.monotonic()
            if io.kind == "home_ready" and io.command == "task_start":
                check_pose_hold(now, ready_since, q, pose)
                target = pose = demo_pose
                io.kind, stage = "approach", f"限速移动到 episode {23 if io.replay_mode else DEMO_ID} 起点"
                home_end, goal_since = now, None
                arrival = ArrivalWindow(now,6.)
            if io.kind in ("homing", "approach"):
                official = io.kind == "homing"
                arrival.check(now,q,pose)
                ramp_done = official or np.allclose(driver.last_command, pose, atol=.001, rtol=0)
                if ramp_done and np.all(np.abs(q-pose) <= .08):
                    if goal_since is None: goal_since = now
                    if now-goal_since >= .20:
                        io.kind = "home_ready" if official else "ready"
                        stage = home_label+"待命" if official else "示范起点待命"
                        ready_since = now
                        io.emit(io.kind)
                else:
                    goal_since = None
            if io.kind in ("ready", "home_ready"):
                check_pose_hold(now, ready_since, q, pose)
            if io.replay_mode and hasattr(io,"replay_at") and now >= io.replay_at:
                if ramp.scale != replay_percent/100:
                    raise RuntimeError("gravity ramp incomplete")
                elapsed = now-io.replay_at
                idx = min(int(elapsed/DT),len(replay)-1)
                if idx-replay_index > 3 or (io.kind != "ready" and now-tick > .06):
                    raise RuntimeError("replay missed control deadline")
                replay_index = idx
                io.kind = "replaying" if elapsed < len(replay)*DT else "end_hold"
                if io.kind == "end_hold" and stage != "终点保持":
                    io.emit("finished")
                stage = "固定轨迹回放" if io.kind == "replaying" else "终点保持"
                if elapsed >= len(replay)*DT + 10:
                    raise RuntimeError("终点保持超时")
                target = replay[idx]
            if io.pending is not None:
                m, io.pending = io.pending, None
                target = accept_target(m["q"],q,limits,m["stamp"],time.time_ns(),
                                       side=side, arch=RELEASE.arch)
                latest = m["stamp"]
                if trial_started is None: trial_started = now
                io.kind = "running"
                stage = "执行策略"
            if io.kind == "running":
                if now-trial_started >= TRIAL_SECONDS:
                    raise RuntimeError("达到单次策略试验时长上限")
            if io.kind in ("running", "approach", "replaying", "end_hold"):
                check_tracking(driver.last_command, q)
            # Keep both the pilot rates and the official driver's own checks active.
            dt = min(max(now-tick,0),.04)
            tick = now
            if io.kind == "running":
                if not 0 <= time.time_ns()-latest < 200_000_000:
                    io.wait_for_replacement(latest, ACTION_REPLACEMENT_WAIT_NS)
                    continue
                cmd = policy_step(driver.last_command, target, dt)
            else:
                bound = np.array([JOINT_RATE]*7+[GRIP_RATE])*dt
                cmd = driver.last_command + np.clip(target-driver.last_command,-bound,bound)
            try:
                sent = driver.send_position(cmd)
            except ExpiredVRTarget:
                if io.kind != "running" or not ACTION_REPLACEMENT_WAIT_NS:
                    raise
                io.wait_for_replacement(latest, ACTION_REPLACEMENT_WAIT_NS)
                continue
            if not sent:
                raise RuntimeError("official driver rejected target")
            if RELEASE.arch == "official-cnn" and not io.replay_mode and io.kind in ("ready","running"):
                io.wait_policy_tick()
            else:
                time.sleep(.014)
    except BaseException as exc:
        reason = f"{stage}: {str(exc) or type(exc).__name__}"
    finally:
        report("fault", reason=reason)
        if driver is not None:
            try:
                driver.stop()
                fresh(driver.openarm,driver.joint_offsets,
                      [(driver.openarm.get_arm(),7),(driver.openarm.get_gripper(),1)])
                report("disabled")
            except Exception as exc:
                report("unconfirmed", reason=str(exc))
        else:
            report("unconfirmed", reason="no motion driver opened; physical state not confirmed")
        # Only transmit diagnostics after the stop attempt; keep each packet below 8 KiB.
        if trace:
            rows = list(trace)
            for i in range(0,len(rows),24):
                report("left_j5_trace", columns=["anchor_ns","feedback_ns","dispatch_ns",
                       "prediction_rad","driver_command_rad","feedback_rad"], rows=rows[i:i+24])
        channel.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--fd",type=int,required=True)
    p.add_argument("--side",choices=("left","right"),required=True)
    p.add_argument("--replay-percent",type=int,choices=(0,25,50,75,100))
    p.add_argument("--gravity-percent",type=int,choices=(0,100),default=DEFAULT_PERCENT)
    args = p.parse_args()
    def interrupted(*_):
        raise InterruptedError("control process interrupted")
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGHUP, interrupted)
    run(args.side,socket.socket(fileno=args.fd),args.replay_percent,args.gravity_percent)
