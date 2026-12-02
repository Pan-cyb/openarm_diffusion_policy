import json
import unittest

from hand_usb_check import PacketStream, control_frame, valid_packet


class UsbStreamTests(unittest.TestCase):
    def test_realistic_frames_coalesced_and_fragmented_across_reads(self):
        hand = dict(x=0., y=.1, z=.2, qx=0., qy=0., qz=0., qw=1.)
        p = dict(t=.1, lc=hand, rc=hand, a=0, b=0, x=0, y=0, lt=.2, rt=0., v=0, vl=0, vr=0)
        second = dict(p, t=.12, b=1, v=1, vr=1)
        encoded = "".join(json.dumps(row) for row in (p, second)).encode()
        for chunk_size in (1, 41, len(encoded)):
            stream = PacketStream()
            parsed = [row for i in range(0, len(encoded), chunk_size)
                      for row in stream.feed(encoded[i:i+chunk_size])]
            self.assertEqual(parsed, [p, second])
            self.assertTrue(all(valid_packet(row) for row in parsed))

    def test_invalid_stream_not_a_pose(self):
        self.assertFalse(valid_packet({"t": 0.}))
        for raw in (b"error", b"{"+b" "*8193):
            with self.assertRaises(ValueError):
                PacketStream().feed(raw)

    def test_untracked_real_controller_status_counts_only_for_transport(self):
        frame = dict(t=1., a=False, b=False, x=False, y=False, lt=0., rt=0., v=2, vl=2, vr=2)
        self.assertTrue(control_frame(frame))
        self.assertFalse(valid_packet(frame))
