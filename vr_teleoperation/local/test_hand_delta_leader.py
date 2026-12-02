import time
import unittest

import numpy as np
from dora_openarm_kinematics.ik import build_qpos_output
from dora_openarm_vr.quest_receiver import _map_trigger_to_gripper

from four_camera.fixed_start import positions
from four_camera.hand_start import PROFILE
from hand_delta_leader import DeltaLeader, RETURN_SPEED_RAD_S
from neck_sim import SIDES
from test_neck_sim import pose


class LeaderTest(unittest.TestCase):
    def setUp(self):
        self.outputs = []
        self.leader = DeltaLeader(
            lambda n, v, m: self.outputs.append((n, v[0].as_py(), m)))
        self.p = dict(lc=pose(-.2), rc=pose(.2), rf=pose(), v=0, vl=0, vr=0,
                      a=0, b=0, x=0, y=0, lt=0., rt=0.)
        self.now = time.monotonic()

    def frame(self, **fields):
        self.now += .01
        self.p.update(t=self.now, **fields)
        self.outputs.clear()
        self.leader.packet(self.p, self.now, time.time_ns())
        return {name: value for name, value, _ in self.outputs}

    def start(self):
        self.leader.arm("start", time.time_ns())
        self.frame(y=0)
        return self.frame(y=1)

    def test_hand_delta_to_official_ik_grippers_and_x(self):
        self.assertFalse(self.frame())
        home = self.start()
        out = self.frame(rf=pose(x=.3, yaw=42), rt=1., x=1)
        for s, trigger in (("left", 0.), ("right", 1.)):
            q = out["position_" + s]["qpos"]
            np.testing.assert_allclose(q[:-1], home["position_" + s]["qpos"][:-1], atol=1e-4)
            self.assertAlmostEqual(q[-1], _map_trigger_to_gripper(trigger, s), places=6)
        self.assertEqual(out["operator"], "toggle")
        self.assertNotIn("operator", self.frame(rc=pose(.2, .02)))

    def test_loss_and_stop_override_buttons(self):
        self.start()
        self.assertEqual(self.frame(vl=1)["vr_receive_times"], 0)
        self.assertNotIn("position_right", self.frame(vl=0, y=1))
        self.frame(y=0)
        self.assertIn("position_right", self.frame(y=1))
        self.assertEqual(self.frame(b=1, vl=2, x=1)["arm_command"], "stop")
        self.assertNotIn("position_right", self.frame(vl=0, b=0, y=1))
        self.leader.arm("soft_stop", time.time_ns())
        self.leader.arm("start", time.time_ns())
        self.assertFalse(self.leader.enabled)

    def test_silence_requires_reanchor_and_clears_readiness(self):
        self.start()
        self.outputs.clear()
        self.leader.tick(self.now + .21, time.time_ns())
        self.assertEqual({n: v for n, v, _ in self.outputs}, {"vr_receive_times": 0})
        self.assertNotIn("position_left", self.frame())

    def test_home_retry_requires_both_stopped_and_new_long_press(self):
        self.start()
        self.leader.retry_stop("left", time.time_ns())
        self.frame(a=0)
        self.assertFalse(any(self.frame(a=1).get("operator") for _ in range(165)))
        self.leader.retry_stop("right", time.time_ns())
        self.assertFalse(any(self.frame(a=1).get("operator") for _ in range(165)))
        self.frame(a=0)
        self.assertEqual([v for _ in range(170) if (v := self.frame(a=1).get("operator"))],
                         ["arm_start"])
        self.leader.arm("soft_stop", time.time_ns())
        self.frame(a=0)
        self.assertFalse(any(self.frame(a=1).get("operator") for _ in range(165)))


class FixedLeaderTest(unittest.TestCase):
    def setUp(self):
        self.outputs = []
        self.fixed = {
            key: np.asarray(value, dtype=float)
            for key, value in positions().items()
        }
        def in_pose(side, q):
            return bool(np.max(np.abs(np.asarray(q) - self.fixed[side + "_arm"])) < .005)
        self.leader = DeltaLeader(
            lambda n, v, m: self.outputs.append((n, v[0].as_py(), m)),
            PROFILE, True, self.fixed, in_pose,
        )
        self.p = dict(lc=pose(-.2), rc=pose(.2), rf=pose(), v=0, vl=0, vr=0,
                      a=0, b=0, x=0, y=0, lt=0., rt=0.)
        self.now = time.monotonic()

    def frame(self, **fields):
        self.now += .01
        self.p.update(t=self.now, **fields)
        self.outputs.clear()
        self.leader.packet(self.p, self.now, time.time_ns())
        return list(self.outputs)

    def status(self, side, value, epoch=3):
        self.leader.status(
            side, value, {"timestamp": time.time_ns(), "start_epoch": epoch},
            time.time_ns())

    def obs(self, side, q=None, epoch=3):
        q = self.fixed[side + "_arm"] if q is None else np.asarray(q)
        stamp = time.time_ns()
        self.leader.observation(
            side, build_qpos_output(q),
            {"observation_timestamp": stamp, "start_epoch": epoch}, stamp)

    def values(self, rows=None):
        return {name: value for name, value, _ in (self.outputs if rows is None else rows)}

    def align_and_request_begin(self):
        self.leader.arm("start", time.time_ns())
        self.status("left", "started")
        self.status("right", "started")
        self.frame(x=0, y=0, rt=0., lt=0.)
        rows = self.frame(x=1)
        self.assertEqual(self.leader.fixed_phase, "aligning_fixed")
        for side in ("left", "right"):
            np.testing.assert_allclose(
                self.values(rows)["position_" + side]["qpos"],
                self.fixed[side + "_arm"])
        self.status("left", "aligned")
        self.status("right", "aligned")
        self.outputs.clear()
        self.obs("right")
        self.obs("left")
        begin = [row for row in self.outputs if row[0] == "operator"]
        self.assertEqual([row[1] for row in begin], ["fixed_begin"])
        self.assertEqual(begin[0][2]["start_epoch"], 3)
        self.assertEqual(begin[0][2]["timestamp"], self.leader.begin_request_ns)
        return begin[0][2]["timestamp"]

    def start_tracking(self, episode=11, proof_first=False):
        self.align_and_request_begin()
        if proof_first:
            self.leader.fixed_start_status("fixed_ready", {"episode_number": episode})
        self.leader.recording_status("started", {"episode_number": episode})
        if not proof_first:
            self.leader.fixed_start_status("fixed_ready", {"episode_number": episode})
        self.frame(x=0, rt=0., lt=0.)
        self.assertEqual(self.leader.fixed_phase, "tracking")

    def test_one_x_anchors_without_y_then_feedback_gates_begin(self):
        request = self.align_and_request_begin()
        self.assertEqual(self.p["y"], 0)
        self.assertEqual(self.leader.fixed_phase, "awaiting_fixed_ready")
        self.leader.fixed_start_status("fixed_ready", {"episode_number": 99})
        self.assertEqual(self.leader.fixed_phase, "awaiting_fixed_ready")
        self.leader.fixed_ui_status("begin_rejected", {"request_ns": request - 1})
        self.assertEqual(self.leader.fixed_phase, "awaiting_fixed_ready")
        self.leader.fixed_ui_status("begin_rejected", {"request_ns": request})
        self.assertEqual(self.leader.fixed_phase, "ready_to_begin")
        self.assertFalse([r for r in self.frame(x=1) if r[0] == "operator"])
        self.frame(x=0)
        rows = self.frame(x=1)
        event = next(r for r in rows if r[0] == "operator")
        self.assertEqual(event[1], "fixed_begin")
        self.assertGreater(event[2]["timestamp"], request)

    def test_fixed_ready_may_precede_started_and_x_ends_matching_episode(self):
        self.start_tracking(episode=7, proof_first=True)
        self.frame(x=0, rc=pose(.21))
        rows = self.frame(x=1)
        event = next(r for r in rows if r[0] == "operator")
        self.assertEqual(event[1], "fixed_end")
        self.assertEqual(event[2]["episode_number"], 7)
        self.assertEqual(event[2]["start_epoch"], 3)
        self.assertEqual(self.leader.fixed_phase, "saving")
        self.leader.recording_status("ended:success", {"episode_number": 6})
        self.assertEqual(self.leader.fixed_phase, "saving")
        self.leader.recording_status("ended:success", {"episode_number": 7})
        self.assertEqual(self.leader.fixed_phase, "saved_wait_return")

    def test_boot_stopped_race_and_squeezed_finish_keep_safe_state(self):
        source_start = time.time_ns() - 20_000_000
        self.leader.arm("start", source_start)
        # A boot STOPPED can be delivered later and receive a newer Dora edge stamp.
        self.leader.status("left", "stopped",
                           {"timestamp": time.time_ns(), "start_epoch": 0}, time.time_ns())
        self.leader.status("right", "stopped",
                           {"timestamp": time.time_ns(), "start_epoch": 0}, time.time_ns())
        self.assertTrue(self.leader.enabled)
        self.assertEqual(self.leader.fixed_phase, "waiting_started")
        for side in SIDES:
            self.leader.status(side, "started",
                               {"timestamp": source_start, "start_epoch": 3}, time.time_ns())
        self.assertEqual(self.leader.fixed_phase, "waiting_anchor_x")

        self.start_tracking(episode=12)
        self.frame(x=0)
        rows = self.frame(x=1, rt=1.)
        self.assertEqual(next(row[1] for row in rows if row[0] == "operator"), "fixed_end")
        self.assertIn("position_left", self.values(rows))
        rows = self.frame(x=0, rt=1.)
        self.assertIn("position_right", self.values(rows))
        self.assertEqual(self.leader.fixed_phase, "saving")

    def test_finish_x_returns_without_a_or_tracking_and_waits_for_disk(self):
        self.start_tracking(episode=12)
        def marked(rows):
            return [m.get("fixed_post_end") for n, _, m in rows if n.startswith("position_")]
        self.assertEqual(marked(self.frame(x=0)), [None, None])
        home = self.fixed
        for s in SIDES:
            self.leader.hold_q[s][0] += .12
            self.obs(s,self.leader.hold_q[s])
        self.assertEqual(marked(self.frame(x=1)), [True, True])
        seal = {"episode_number":12,"episode_end_timestamp_ns":time.time_ns()}
        last = self.leader.hold_q["left"].copy()
        self.frame(x=0,v=1,vr=1)
        np.testing.assert_array_equal(last, self.leader.hold_q["left"])
        self.leader.recording_status("sealed:success", dict(seal,episode_number=99))
        self.assertEqual(self.leader.fixed_phase,"saving")
        self.leader.recording_status("sealed:success", seal)
        self.assertEqual(self.leader.fixed_phase,"returning_fixed")
        for _ in range(80):
            for s in SIDES:
                self.obs(s,self.leader.hold_q[s])
            rows = self.frame(a=0,x=0)
            self.assertEqual(marked(rows), [True, True])
            self.assertNotIn("operator",self.values(rows))
            q = self.leader.hold_q["left"]
            self.assertLessEqual(np.max(abs(q-last)), RETURN_SPEED_RAD_S*.04+1e-8)
            last = q.copy()
        self.assertEqual(self.leader.fixed_phase, "home_wait_save")
        np.testing.assert_allclose(last,home["left_arm"])
        self.assertNotIn("operator", self.values(self.frame(x=1,v=0,vr=0)))
        self.leader.recording_status("ended:success",{"episode_number":12})
        self.frame(x=0)
        begin = self.frame(x=1)
        self.assertEqual(self.values(begin)["operator"],"fixed_begin")
        self.assertEqual(marked(begin), [None, None])

    def test_b_after_finish_x_cancels_pending_automatic_return(self):
        self.start_tracking(episode=8)
        self.frame(x=1)
        self.assertEqual(self.values(self.frame(b=1,v=1,vr=1))["arm_command"],"stop")
        self.leader.recording_status("sealed:success",{"episode_number":8,"episode_end_timestamp_ns":time.time_ns()})
        self.assertEqual(self.leader.fixed_phase,"stopped")

    def test_saved_long_a_returns_from_fresh_feedback_without_arm_restart(self):
        self.start_tracking(episode=8)
        self.frame(x=0)
        self.frame(x=1)
        self.leader.recording_status("ended:success", {"episode_number": 8})
        start_q = {
            side: self.fixed[side + "_arm"] + .02 for side in SIDES
        }
        self.frame(x=0, a=0, rt=0., lt=0.)
        seen = []
        for _ in range(155):
            self.obs("right", start_q["right"])
            self.obs("left", start_q["left"])
            seen.extend(self.frame(a=1))
        self.assertIn(self.leader.fixed_phase, ("returning_fixed", "return_verify",
                                                "ready_to_begin"))
        self.assertNotIn("arm_start", [row[1] for row in seen if row[0] == "operator"])
        before = {side: self.leader.hold_q[side].copy() for side in SIDES}
        self.obs("right", start_q["right"])
        self.obs("left", start_q["left"])
        rows = self.frame(a=0)
        for side in SIDES:
            issued = np.asarray(self.values(rows)["position_" + side]["qpos"])
            self.assertLessEqual(float(np.max(np.abs(issued - before[side]))),
                                 RETURN_SPEED_RAD_S * .011)
        for _ in range(20):
            self.obs("right", start_q["right"])
            self.obs("left", start_q["left"])
            self.frame(a=0)
        self.assertEqual(self.leader.fixed_phase, "return_verify")
        self.obs("right")
        self.obs("left")
        self.assertEqual(self.leader.fixed_phase, "ready_to_begin")
        # Solver state is rebuilt at the fixed joint pose before the next hand anchor.
        self.frame(x=0)
        rows = self.frame(x=1)
        self.assertEqual(next(row[1] for row in rows if row[0] == "operator"), "fixed_begin")
        self.leader.recording_status("started", {"episode_number": 9})
        self.leader.fixed_start_status("fixed_ready", {"episode_number": 9})
        rows = self.frame(x=0)
        for side in SIDES:
            np.testing.assert_allclose(
                self.values(rows)["position_" + side]["qpos"],
                self.fixed[side + "_arm"], atol=.005)

    def test_return_confirmation_cancels_on_trigger_and_requires_new_a_release(self):
        self.start_tracking(episode=10)
        self.frame(x=0)
        self.frame(x=1)
        self.leader.recording_status("ended:success", {"episode_number": 10})
        q = {side: self.leader.hold_q[side].copy() for side in SIDES}
        self.frame(x=0, a=0)
        for _ in range(100):
            self.obs("right", q["right"])
            self.obs("left", q["left"])
            self.frame(a=1)
        self.obs("right", q["right"])
        self.obs("left", q["left"])
        rows = self.frame(a=1, rt=1.)
        self.assertIn("position_left", self.values(rows))
        self.assertEqual(self.leader.fixed_phase, "saved_wait_return")
        for _ in range(100):
            self.obs("right", q["right"])
            self.obs("left", q["left"])
            self.frame(a=1, rt=0.)
        self.assertEqual(self.leader.fixed_phase, "saved_wait_return")
        self.frame(a=0)
        for _ in range(155):
            self.obs("right", q["right"])
            self.obs("left", q["left"])
            self.frame(a=1)
        self.assertIn(self.leader.fixed_phase, ("returning_fixed", "return_verify",
                                                "ready_to_begin"))

    def test_tracking_fault_does_not_resume_or_move_home(self):
        self.start_tracking(episode=9)
        self.frame(x=0)
        self.frame(vl=2)
        self.assertEqual(self.leader.fixed_phase, "failed_hold")
        self.frame(vl=1)
        rows = self.frame(vl=0, x=0)
        self.assertEqual(self.leader.fixed_phase, "failed_hold")
        self.assertNotIn("position_left", self.values(rows))
        self.assertNotIn("operator", self.values(rows))

    def test_brief_stale_tracking_discards_displacement_keeps_episode(self):
        self.start_tracking(episode=9)
        last = self.values(self.frame(rc=pose(.21), rt=.3))
        last_stamp = self.leader.latest_input_stamp
        for _ in range(32):
            self.assertEqual(self.frame(v=1, vr=1, x=1, rt=1.), [])
            self.assertEqual(self.leader.latest_input_stamp, last_stamp)
            self.assertEqual(self.leader.fixed_phase, "tracking_gap")
        self.assertEqual(self.frame(v=0, vr=0, rc=pose(.25)), [])  # Trigger still differs.
        resumed = self.values(self.frame(rt=.3))
        self.assertEqual(self.leader.active_episode, 9)
        self.assertEqual(self.leader.fixed_phase, "tracking")
        self.assertNotIn("operator", resumed)
        stationary = self.values(self.frame())
        for s in SIDES:
            np.testing.assert_array_equal(resumed["position_"+s]["qpos"], last["position_"+s]["qpos"])
            np.testing.assert_allclose(stationary["position_"+s]["qpos"], last["position_"+s]["qpos"], atol=.005)
        self.frame(x=0)
        self.assertEqual(self.values(self.frame(x=1))["operator"], "fixed_end")

    def test_stale_packets_do_not_extend_one_second_deadline(self):
        self.start_tracking()
        for _ in range(80):
            self.assertEqual(self.frame(v=1, vr=1), [])
        self.leader.tick(self.leader.latest_input_now + 1., time.time_ns())
        self.assertEqual(self.leader.fixed_phase, "failed_hold")
        self.assertEqual(self.values().get("vr_receive_times"), 0)
        self.assertNotIn("position_left", self.values(self.frame(v=0,vr=0)))

    def test_b_still_stops_during_stale_gap(self):
        self.start_tracking()
        self.assertEqual(self.frame(v=1, vr=1), [])
        self.assertEqual(self.values(self.frame(b=1))["arm_command"], "stop")
        self.assertFalse(self.leader.enabled)

    def test_valid_flag_after_gap_does_not_bypass_pose_jump_check(self):
        self.start_tracking()
        self.assertEqual(self.frame(v=1, vr=1), [])
        out = self.values(self.frame(v=0, vr=0, rc=pose(.55)))
        self.assertEqual(out, {"vr_receive_times": 0})
        self.assertEqual(self.leader.fixed_phase, "failed_hold")

    def test_tracking_reanchors_at_current_hands_and_preserves_input_clock(self):
        self.align_and_request_begin()
        self.leader.recording_status("started", {"episode_number": 2})
        self.frame(x=0, rc=pose(.30))
        self.leader.fixed_start_status("fixed_ready", {"episode_number": 2})
        self.frame(rt=.7)
        self.assertEqual(self.leader.fixed_phase, "awaiting_fixed_ready")
        rows = self.frame(rt=0., rc=pose(.32))
        result = self.values(rows)
        self.assertEqual(self.leader.fixed_phase, "tracking")
        self.assertEqual(result["vr_receive_times"], self.leader.latest_input_stamp)
        for s in SIDES:
            np.testing.assert_allclose(result["position_"+s]["qpos"], self.fixed[s+"_arm"], atol=.005)

    def test_late_begin_reply_cannot_clear_tracking_fault(self):
        request = self.align_and_request_begin()
        self.frame(vl=1)
        self.leader.fixed_ui_status("begin_rejected", {"request_ns": request})
        self.assertEqual(self.leader.fixed_phase, "failed_hold")


if __name__ == "__main__":
    unittest.main()
