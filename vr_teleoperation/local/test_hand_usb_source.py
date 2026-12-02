import json
import struct
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from hand_usb_source import decode, select_rows, UsbPoseNotReady, UsbSource, ENTRY, HEADER
from hand_delta_leader import hand_source


def raw(t, **kw):
    p = dict(t=t, v=0, vl=0, vr=0, x=False, a=False, b=False, y=False, lt=0., rt=0.)
    return json.dumps(dict(p, **kw)).encode()


class UsbSourceTests(unittest.TestCase):
    def test_partial_response_and_unrelated_sequence(self):
        p = raw(1)
        frame = HEADER.pack(b'OAU1', 7, 1) + ENTRY.pack(35, len(p)) + p
        for i in range(len(frame)):
            self.assertIsNone(decode(frame[:i], 7))
        self.assertEqual(decode(frame, 7), [(35, p)])
        for msg in (frame+b'?', HEADER.pack(b'OAU1', 7, 65), frame):
            with self.assertRaises(ValueError):
                decode(msg, 9 if msg == frame else 7)

    def test_preserves_age_and_rejects_device_and_host_backlog(self):
        t = 1_000_000_000
        fresh = select_rows([(2_000_000,raw(1))], t-8_000_000, t, t*20, None)
        self.assertEqual(fresh.packets[0].stamp_ns, t*20-10_000_000)
        self.assertFalse(select_rows([(210_000_000,raw(1))], t,t,t,None).packets)
        self.assertFalse(select_rows([(0,raw(2))], t-210_000_000,t,t,None).packets)
        self.assertFalse(select_rows([(0,raw(2)),(0,raw(1))],t,t,t,None).packets)

    def test_b_from_delayed_batch_has_priority(self):
        r = select_rows([(0,raw(1,x=True)),(300_000_000,raw(2,b=True)),(0,raw(3))],0,0,1,None)
        self.assertEqual(len(r.packets),1)
        self.assertTrue(r.packets[0].stop_only)

    def test_disconnect_and_stopped_relay_do_not_reconnect(self):
        for eof in (True,False):
            s=UsbSource()
            s.proc=MagicMock()
            s.proc.poll.return_value=None if eof else 1
            s.proc.stdout.read.return_value=b''
            s.requested=s.last_sample=time.monotonic_ns()
            s.has_input=s.latched=False
            with self.assertRaises(RuntimeError):
                s.poll()
            with self.assertRaisesRegex(RuntimeError, "locked"):
                s.poll()

    def test_usb_runtime_failure_before_and_after_ready_sets_driver_fault(self):
        for starting in (True,False):
            with tempfile.TemporaryDirectory() as tmp, patch("hand_usb_source.UsbSource") as cls:
                root=Path(tmp)
                source=cls.return_value.__enter__.return_value
                if starting:
                    source.wait_tracked.side_effect=RuntimeError("disconnect")
                with self.assertRaises(RuntimeError):
                    with hand_source(True,root):
                        self.assertTrue((root/"usb-leader-ready").exists())
                        raise RuntimeError("disconnect")
                self.assertTrue((root/"gravity-trial.fault").exists())
                self.assertFalse((root/"usb-start-pose-unconfirmed").exists())
                self.assertFalse((root/"usb-leader-ready").exists())

    def test_initial_pose_timeout_distinct_from_driver_failure(self):
        with tempfile.TemporaryDirectory() as tmp, patch("hand_usb_source.UsbSource") as cls:
            root = Path(tmp)
            cls.return_value.__enter__.return_value.wait_tracked.side_effect = UsbPoseNotReady()
            with self.assertRaises(UsbPoseNotReady), hand_source(True, root):
                self.fail("unconfirmed input must not release the startup gate")
            self.assertTrue((root/"gravity-trial.fault").is_file())
            self.assertTrue((root/"usb-start-pose-unconfirmed").is_file())
            self.assertFalse((root/"usb-leader-ready").exists())
