import json
import socket
import struct
import unittest

from hand_delta_timing import TargetGapTrace, drain_kernel_packets


TIMESTAMPNS = getattr(socket, "SO_TIMESTAMPNS", 35)
TIMESPEC = struct.Struct("@ll")
PEER = ("10.42.0.2", 5006)


class FakeSocket:
    def __init__(self, rows):
        self.rows = list(rows)

    def recvmsg(self, *_args):
        if not self.rows:
            raise BlockingIOError
        return self.rows.pop(0)


def row(stamp_ns, *, source=("10.42.0.2", 5006), flags=0, **packet):
    stamp = TIMESPEC.pack(stamp_ns // 10**9, stamp_ns % 10**9)
    value = dict(a=0, b=0, x=0, y=0, v=0, vl=0, vr=0, lt=0., rt=0.)
    value.update(packet)
    raw = json.dumps(value).encode()
    return raw, [(socket.SOL_SOCKET, TIMESTAMPNS, stamp)], flags, source


class TimingTest(unittest.TestCase):
    def test_motion_backlog_keeps_only_latest_real_packet(self):
        now = 2_000_000_000
        rows = [row(now - (20 - index) * 1_000_000, t=index)
                for index in range(20)]
        result = drain_kernel_packets(
            FakeSocket(rows), TIMESTAMPNS, TIMESPEC, now, .2,
            peer=PEER, previous_buttons=(0, 0, 0, 0, 0, 0, 0, 0., 0.),
        )
        self.assertEqual([item.packet["t"] for item in result.packets], [19])
        self.assertEqual(result.coalesced, 19)
        self.assertEqual(result.packets[0].stamp_ns, now - 1_000_000)

    def test_button_edges_and_stop_survive_motion_coalescing(self):
        now = 3_000_000_000
        rows = [
            row(now - 9_000_000, t=0),
            row(now - 8_000_000, t=1, x=1),
            row(now - 7_000_000, t=2, x=1),
            row(now - 6_000_000, t=3),
            row(now - 5_000_000, t=4, b=1),
            row(now - 4_000_000, t=5, b=1),
            row(now - 3_000_000, t=6),
            row(now - 2_000_000, t=7),
        ]
        result = drain_kernel_packets(
            FakeSocket(rows), TIMESTAMPNS, TIMESPEC, now, .2,
            peer=PEER, previous_buttons=(0, 0, 0, 0),
        )
        self.assertEqual([item.packet["t"] for item in result.packets], [4])
        self.assertTrue(result.packets[0].packet["b"])

    def test_expired_backlog_never_becomes_fresh(self):
        now = 4_000_000_000
        result = drain_kernel_packets(
            FakeSocket([row(now - 250_000_000, t=1)]),
            TIMESTAMPNS, TIMESPEC, now, .2,
        )
        self.assertFalse(result.packets)
        self.assertIn("到达已过期", result.reason)

    def test_bound_peer_rejects_other_sender(self):
        now = 5_000_000_000
        peer = ("10.42.0.2", 5006)
        other = ("10.42.0.3", 5006)
        result = drain_kernel_packets(
            FakeSocket([row(now - 1_000_000, source=other, t=1)]),
            TIMESTAMPNS, TIMESPEC, now, .2, peer=peer,
        )
        self.assertFalse(result.packets)
        self.assertEqual(result.foreign_source, other)
        self.assertIn("仍绑定", result.reason)

    def test_kernel_flags_reject_packet(self):
        now = 6_000_000_000
        result = drain_kernel_packets(
            FakeSocket([row(now - 1_000_000, flags=1, t=1)]),
            TIMESTAMPNS, TIMESPEC, now, .2,
        )
        self.assertFalse(result.packets)
        self.assertIsNotNone(result.reason)

    def test_stale_stop_is_stop_only_and_blocks_newer_motion(self):
        now = 7_000_000_000
        result = drain_kernel_packets(
            FakeSocket([
                row(now - 250_000_000, t=1, b=1),
                row(now - 1_000_000, t=2),
            ]),
            TIMESTAMPNS, TIMESPEC, now, .2,
            peer=PEER, previous_buttons=(0,) * 9,
        )
        self.assertEqual([item.packet["t"] for item in result.packets], [1])
        self.assertTrue(result.packets[0].stop_only)

    def test_tracking_and_trigger_changes_are_not_pose_coalesced(self):
        now = 8_000_000_000
        result = drain_kernel_packets(
            FakeSocket([
                row(now - 4_000_000, t=1),
                row(now - 3_000_000, t=2, vl=1),
                row(now - 2_000_000, t=3, vl=0, rt=2.0),
                row(now - 1_000_000, t=4),
            ]),
            TIMESTAMPNS, TIMESPEC, now, .2,
            peer=PEER, previous_buttons=(0, 0, 0, 0, 0, 0, 0, 0., 0.),
        )
        self.assertEqual([item.packet["t"] for item in result.packets], [2, 3, 4])

    def test_gap_trace_reports_kernel_dequeue_solve_and_send(self):
        lines = []
        trace = TargetGapTrace(80_000_000, lambda text, **_kwargs: lines.append(text))
        received = drain_kernel_packets(
            FakeSocket([row(9_000_000_000, t=12)]),
            TIMESTAMPNS, TIMESPEC, 9_001_000_000, .2,
        ).packets[0]
        trace.begin(received, 9_001_000_000, 17, 16)
        trace.finish(9_001_000_000, 9_101_000_000, 9_106_000_000)
        self.assertEqual(len(lines), 1)
        payload = json.loads(lines[0])
        self.assertEqual(payload["source_t"], 12)
        self.assertEqual(payload["backlog_count"], 17)
        self.assertEqual(payload["solve_ms"], 100.0)


if __name__ == "__main__":
    unittest.main()
