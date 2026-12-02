"""Kernel-timestamped UDP draining without replaying superseded motion frames."""

from dataclasses import dataclass
import json
import math
import socket
import time


BUTTON_KEYS = ("a", "b", "x", "y")
CONTROL_KEYS = (*BUTTON_KEYS, "v", "vl", "vr", "lt", "rt")
GAP_LOG_NS = 80_000_000


@dataclass(frozen=True)
class ReceivedPacket:
    packet: object
    stamp_ns: int
    source: tuple
    age_s: float
    stop_only: bool = False


@dataclass(frozen=True)
class DrainResult:
    packets: tuple
    button_state: object
    received: int
    coalesced: int
    reason: str | None = None
    foreign_source: tuple | None = None


def _control_state(packet):
    if not isinstance(packet, dict):
        return ("invalid",)
    # Analog motion/grip samples are superseded, but an invalid trigger or a
    # released-trigger boundary used by X/A must still reach the state machine.
    state = [packet.get(key) for key in CONTROL_KEYS[:-2]]
    for key in CONTROL_KEYS[-2:]:
        v = packet.get(key)
        state.append(int(v > .05) if type(v) in (float, int) and 0 <= v <= 1 else "invalid")
    return tuple(state)


def _coalesce(packets, previous_control):
    """Keep control transitions and the newest real pose packet.

    Pose-only packets within one control state are superseded, not synthesized.
    """
    if not packets:
        return (), previous_control
    stop = next((index for index, item in enumerate(packets)
                 if isinstance(item.packet, dict) and item.packet.get("b") == 1), None)
    if stop is not None:
        item = packets[stop]
        return (item,), _control_state(item.packet)
    selected = []
    state = previous_control
    for item in packets:
        control = _control_state(item.packet)
        if control != state:
            if state is not None or control == ("invalid",) or any(control):
                selected.append(item)
            state = control
    if not selected or selected[-1] is not packets[-1]:
        selected.append(packets[-1])
    return tuple(selected), state


def drain_kernel_packets(sock, timestampns, timespec, now_ns, timeout_s,
                         *, peer=None, previous_buttons=None, single=False):
    """Drain a nonblocking UDP socket and return current, command-safe packets."""
    fresh = []
    received = 0
    rejected = False
    foreign = None
    # The caller must bind the initial controller before a second sender can
    # participate. Also bound one tick's work so stop/status edges get serviced.
    while received < (1 if single or peer is None else 64):
        try:
            raw, anc, flags, source = sock.recvmsg(
                8192, socket.CMSG_SPACE(timespec.size))
        except BlockingIOError:
            break
        received += 1
        pair = next(
            (timespec.unpack_from(value) for level, kind, value in anc
             if (level, kind) == (socket.SOL_SOCKET, timestampns)
             and len(value) >= timespec.size),
            None,
        )
        stamp = pair[0] * 10**9 + pair[1] if pair else 0
        age_s = ((time.time_ns() if now_ns is None else now_ns) - stamp) / 1e9
        if peer is not None and source != peer:
            foreign = source
            continue
        try:
            packet = json.loads(raw)
        except (UnicodeError, ValueError):
            packet = None
        if flags or stamp == 0 or age_s < 0:
            rejected = True
            continue
        if age_s >= timeout_s:
            rejected = True
            # A complete packet from the bound source may stop, but never move.
            if peer is not None and isinstance(packet, dict) and packet.get("b") == 1:
                fresh.append(ReceivedPacket(packet, stamp, source, age_s, True))
            continue
        fresh.append(ReceivedPacket(packet, stamp, source, age_s))
    selected, button_state = _coalesce(fresh, previous_buttons)
    reason = None
    if rejected and not any(isinstance(item.packet, dict) and item.packet.get("b") == 1 for item in selected):
        selected = ()
        reason = "UDP 包被拒绝：截断、无时间戳或到达已过期"
    elif not selected and foreign is not None:
        reason = f"UDP 来源已变化：{foreign}，本会话仍绑定 {peer}，新来源未接受"
    return DrainResult(
        selected,
        button_state,
        received,
        len(fresh) - len(selected),
        reason,
        foreign,
    )


class TargetGapTrace:
    """Emit one local diagnostic only when target dispatch has a large gap."""

    def __init__(self, threshold_ns=GAP_LOG_NS, write=print):
        self.threshold_ns = threshold_ns
        self.write = write
        self.previous_rx_ns = None
        self.previous_send_ns = None
        self.previous_source_t = None
        self.context = {}

    def begin(self, received, dequeue_ns, backlog_count, coalesced):
        self.context = {
            "kernel_rx_ns": received.stamp_ns,
            "dequeue_ns": dequeue_ns,
            "source_t": (received.packet.get("t")
                         if isinstance(received.packet, dict) else None),
            "backlog_count": backlog_count,
            "coalesced_count": coalesced,
            "stop_only": received.stop_only,
        }

    def finish(self, solve_start_ns, solve_done_ns, send_done_ns):
        if "kernel_rx_ns" not in self.context:
            return
        output_gap = (None if self.previous_send_ns is None
                      else send_done_ns - self.previous_send_ns)
        rx_gap = (None if self.previous_rx_ns is None
                  else self.context["kernel_rx_ns"] - self.previous_rx_ns)
        dequeue_age = self.context["dequeue_ns"] - self.context["kernel_rx_ns"]
        solve_ns = solve_done_ns - solve_start_ns
        send_ns = send_done_ns - solve_done_ns
        values = (output_gap, rx_gap, dequeue_age, solve_ns, send_ns)
        if any(value is not None and value >= self.threshold_ns for value in values):
            src = self.context["source_t"]
            source_gap_ms = ((src-self.previous_source_t)*1000
                             if all(type(v) in (int, float) and math.isfinite(v)
                                    for v in (src,self.previous_source_t)) else None)
            payload = {
                "event": "hand_delta_target_gap",
                "threshold_ms": self.threshold_ns / 1e6,
                "previous_kernel_rx_ns": self.previous_rx_ns,
                "previous_send_done_ns": self.previous_send_ns,
                **self.context,
                "kernel_rx_gap_ms": None if rx_gap is None else rx_gap / 1e6,
                "selected_source_gap_ms": source_gap_ms,
                "dequeue_age_ms": dequeue_age / 1e6,
                "solve_ms": solve_ns / 1e6,
                "send_ms": send_ns / 1e6,
                "output_gap_ms": None if output_gap is None else output_gap / 1e6,
            }
            self.write(json.dumps(payload, sort_keys=True), flush=True)
        self.previous_rx_ns = self.context["kernel_rx_ns"]
        self.previous_send_ns = send_done_ns
        self.previous_source_t = self.context["source_t"]
