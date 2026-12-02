"""Fresh, bounded Quest loopback UDP over a physical USB ADB connection."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import time

from four_camera.quest_wear import check_quest
from hand_delta_timing import DrainResult, ReceivedPacket, _coalesce
from hand_usb_check import ADB, control_frame, valid_packet

BINARY = Path(__file__).resolve().parents[1] / "deps/hand-usb-relay/relay-arm64"
DIGEST = "ed300c443e3463b2e4b1ea1c5e7f6fe8e3d0ae36b078570347d47cde74b65975"
REMOTE = "/data/local/tmp/openarm-poses-" + DIGEST[:16]
HEADER = struct.Struct(">4sQH")
ENTRY = struct.Struct(">QH")
LIMIT_NS = 200_000_000


class UsbPoseNotReady(ValueError):
    """Startup ended without three consecutive usable controller samples."""


def decode(buffer, sequence):
    if len(buffer) < HEADER.size:
        return None
    magic, seq, count = HEADER.unpack_from(buffer)
    if magic != b"OAU1" or seq != sequence or count > 64:
        raise ValueError("USB relay framing/sequence mismatch")
    pos, rows = HEADER.size, []
    for _ in range(count):
        if len(buffer) < pos + ENTRY.size:
            return None
        age, length = ENTRY.unpack_from(buffer, pos)
        pos += ENTRY.size
        if not 0 < length <= 8192:
            raise ValueError("Invalid USB datagram length")
        if len(buffer) < pos + length:
            return None
        rows.append((age, bytes(buffer[pos:pos+length])))
        pos += length
    if len(buffer) != pos:
        raise ValueError("Unsolicited USB relay bytes")
    return rows


def select_rows(rows, requested, now, wall, previous):
    packets, stale, prev_t = [], False, None
    for device_age, raw in rows:
        # Response RTT is a conservative upper bound on return transit. Neither
        # machine needs the other's wall clock. Never refresh a buffered sample.
        age = (now-requested) + device_age
        p = json.loads(raw)
        if isinstance(p, dict) and p.get("b") == 1:
            stop = ReceivedPacket(p, wall, ("USB", 5006), 0., True)
            return DrainResult((stop,), None, len(rows), len(rows)-1)
        if not control_frame(p) or (prev_t is not None and p["t"] <= prev_t):
            stale = True
        if isinstance(p, dict):
            prev_t = p.get("t") if control_frame(p) else None
        if not 0 <= age < LIMIT_NS:
            stale = True
        packets.append(ReceivedPacket(p, wall-age, ("USB", 5006), age/1e9))
    if stale:
        return DrainResult((), None, len(rows), 0, "USB 输入过期、乱序或格式不正确")
    selected, state = _coalesce(packets, previous)
    return DrainResult(selected, state, len(rows), len(rows)-len(selected))


def _adb(*args, **kwargs):
    return subprocess.run([str(ADB), "-d", *args], check=True, capture_output=True,
                          text=True, timeout=10, **kwargs).stdout.strip()


class UsbSource:
    def __enter__(self):
        check_quest(str(ADB))
        if hashlib.sha256(BINARY.read_bytes()).hexdigest() != DIGEST:
            raise ValueError("USB relay binary does not match its pinned build")
        checksum = _adb("shell", f"if [ -f {REMOTE} ]; then sha256sum {REMOTE}; fi")
        if not checksum:
            _adb("push", str(BINARY), REMOTE)
            checksum = _adb("shell", f"sha256sum {REMOTE}")
        if checksum.split()[:1] != [DIGEST]:
            raise ValueError("USB relay device checksum mismatch")
        _adb("shell", f"chmod 700 {REMOTE}")
        self.proc = subprocess.Popen([str(ADB), "-d", "shell", "-T", f"exec {REMOTE}"],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
        os.set_blocking(self.proc.stdout.fileno(), False)
        self.buffer = bytearray()
        self.seq = 0
        self.requested = None
        self.last_sample = time.monotonic_ns()
        self.has_input = False
        self.last_t = None
        self.latched = False
        return self

    def __exit__(self, *_):
        try:
            self.proc.stdin.close()  # EOF: remote relay releases UDP port.
            self.proc.wait(timeout=1)
        except (OSError, subprocess.TimeoutExpired):
            self.proc.kill()
            self.proc.wait()
        finally:
            self.proc.stdout.close()

    def poll(self, previous=None):
        if self.latched:
            raise RuntimeError("USB session locked; start a new session")
        try:
            return self._poll(previous)
        except (OSError, ValueError, RuntimeError):
            self.latched = True
            raise

    def _poll(self, previous):
        now = time.monotonic_ns()
        if self.proc.poll() is not None:
            raise RuntimeError("Quest USB relay disconnected or its port is already in use")
        if self.requested is None:
            self.seq += 1
            self.requested = now
            self.proc.stdin.write(struct.pack(">Q", self.seq))
        if now-self.requested >= 1_000_000_000 or (
                now-self.last_sample >= (1_000_000_000 if self.has_input else 4_000_000_000)):
            raise RuntimeError("USB relay/hand stream timed out")
        chunk = self.proc.stdout.read(64*(8192+ENTRY.size)+HEADER.size)
        if chunk is None:
            return DrainResult((), previous, 0, 0)
        if not chunk:
            raise RuntimeError("Quest USB stream closed")
        self.buffer.extend(chunk)
        rows = decode(self.buffer, self.seq)
        if rows is None:
            return DrainResult((), previous, 0, 0)
        self.buffer.clear()
        read_ns = time.monotonic_ns()
        result = select_rows(rows, self.requested, read_ns, time.time_ns(), previous)
        self.requested = None
        if result.packets:
            p = result.packets[-1]
            if not p.stop_only:
                first = result.packets[0].packet["t"]
                if self.last_t is not None and first <= self.last_t:
                    raise ValueError("Quest transmitter clock restarted")
                self.last_t = p.packet["t"]
            self.last_sample = read_ns
            self.has_input = True
        return result

    def wait_tracked(self, seconds=5):
        end, good, state = time.monotonic()+seconds, 0, None
        while time.monotonic() < end:
            result = self.poll(state)
            state = result.button_state
            if result.reason:
                good = 0
            for row in result.packets:
                p = row.packet
                if (not row.stop_only and valid_packet(p) and
                        not any(p[k] for k in ("v","vr","vl","b","x","a")) and
                        max(p["rt"],p["lt"]) <= .05):
                    good += 1
                    if good >= 3:
                        return
                else:
                    good = 0
            time.sleep(.002)
        raise UsbPoseNotReady("USB 未确认连续新鲜双手位姿；请松开按键和扳机，保持双手可见")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--preflight", required=True, action="store_true")
    parser.parse_args()
    try:
        with UsbSource() as source:
            source.wait_tracked()
        print("USB 双手新鲜、松键和松扳机已确认（无相机、无 CAN）。")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"USB 手柄预检失败：{exc}") from exc
