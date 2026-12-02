"""Pinned task pose and its matching dataset images. No device access."""
from deployment_release import reference_images, selected_release, VIEWS

RELEASE = selected_release()
DEC02_27 = RELEASE.arch == "official-cnn" and RELEASE.checkpoint.parents[2].name == "official_dp_20261202_only52_27ep"
ACTION_ACCEPT_AGE_NS = 200_000_000 if DEC02_27 else 100_000_000
ACTION_REPLACEMENT_WAIT_NS = 100_000_000 if DEC02_27 else 0  # Wait only: 200 ms + 100 ms from the old anchor.
CAPTURE_WIDE_HOME = RELEASE.arch == "official-cnn"
HOME_LABEL = "加宽启动位（左右各外移 4 cm）" if CAPTURE_WIDE_HOME else "官方启动位"
DATA = RELEASE.data
DEMO_ID, DEMO_FRAME = RELEASE.episode, RELEASE.frame
DEMO = RELEASE.demo

def reference(episode, frame):
    return reference_images(RELEASE, episode, frame)
