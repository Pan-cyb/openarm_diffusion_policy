"""Pinned common task pose for newly recorded OpenArm V2 hand demonstrations."""
import math
from four_camera import hand_start

PROFILE = "wide-40mm-direct-open-v1"
LEGACY_PROFILE = "ep11-frame1-open-v1"
MAPPING = "native-hand-delta-fixed-start-v1"
POSE_SHA = "430f25e8bfae5477309955f2f67ec8ee2625461d4fdfdaef9ebb251420d1c6c5"
ARM_TOL_RAD = .03
GRIP_TOL_RAD = .03
# J1-J7 are the float32 observations of ep11:1, not a newly solved IK pose.
_ARMS = {
    "left": (.30193790793418884, -.056267641484737396, -.09670405089855194,
             1.8331807851791382, -.059319447726011276, .05970092490315437, -.05207141116261482),
    "right": (-.05893797054886818, .20428015291690826, .1356145590543747,
              1.6004806756973267, .21992065012454987, -.1035706102848053, .2958342730998993),
}


def positions(profile=PROFILE):
    if profile == PROFILE:
        q = hand_start.positions()
    elif profile == LEGACY_PROFILE:  # Offline verification of previously collected episodes only.
        q = {s+"_arm": list(axes) for s, axes in _ARMS.items()}
    else:
        raise ValueError(f"Unknown fixed start: {profile}")
    return {s: [*axes[:7], math.pi/4 if s == "left_arm" else -math.pi/4] for s, axes in q.items()}


def in_pose(side, q, profile=PROFILE):
    target = positions(profile)[side+"_arm"]
    return len(q) == 8 and all(abs(x-y) <= tol for x,y,tol in
                               zip(q, target, [ARM_TOL_RAD]*7+[GRIP_TOL_RAD]))


def contract(profile=PROFILE):
    source = (dict(source="real_20261128_202032/ep11:1/obs", source_pose_sha256=POSE_SHA)
              if profile == LEGACY_PROFILE else dict(source=hand_start.PROFILE))
    return dict(profile=profile, **source, target_rad=positions(profile),
                arm_tolerance_rad=ARM_TOL_RAD, gripper_tolerance_rad=GRIP_TOL_RAD,
                required_training_anchors=2, period_ns=100_000_000)


def driver_config():
    from four_camera.hand_start import driver_config as wide_config
    config = wide_config()  # Check the pinned vendor baseline; replace its single destination.
    move, = config["start"]["moves"]
    q = positions()
    for side,values in q.items():
        if not all(lo <= x <= hi for x,(lo,hi) in zip(values,config["joint_limits"][side])):
            raise ValueError(f"fixed start outside {side} limits")
    move.update(name=PROFILE, position=q)
    return config
