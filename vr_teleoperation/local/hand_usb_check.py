"""Quest loopback UDP -> USB ADB -> read-only host diagnostic. No robot outputs."""

import argparse
import codecs
import json
import math
import os
from pathlib import Path
import selectors
import subprocess
import sys
import time
import uuid

from four_camera.quest_wear import check_quest


ADB = Path("/home/pan/.local/opt/android-platform-tools-20261107/platform-tools/adb")
DECODER = json.JSONDecoder()


class PacketStream:
    """ADB transports bytes; a single host read is not necessarily one datagram."""

    def __init__(self):
        self.text = ""
        self.utf8 = codecs.getincrementaldecoder("utf8")()

    def feed(self, chunk):
        self.text += self.utf8.decode(chunk)
        frames = []
        while True:
            self.text = self.text.lstrip()
            if not self.text:
                return frames
            if not self.text.startswith("{"):
                raise ValueError("Unexpected bytes on the USB pose stream")
            try:
                packet, end = DECODER.raw_decode(self.text)
            except json.JSONDecodeError:
                if len(self.text) > 8192:
                    raise ValueError("Malformed or oversized USB pose packet")
                return frames
            if end > 8192:
                raise ValueError("Oversized USB pose packet")
            frames.append(packet)
            self.text = self.text[end:]


def finite(n):
    return type(n) in (float, int) and math.isfinite(n)


def control_frame(p):
    return (isinstance(p, dict) and finite(p.get("t"))
            and all(type(p.get(k)) is int and p[k] in (0, 1, 2) for k in ("v", "vl", "vr"))
            and all(p.get(k) in (0, 1) for k in ("a", "b", "x", "y"))
            and all(finite(p.get(k)) and 0 <= p[k] <= 1 for k in ("lt", "rt")))


def valid_packet(p):
    return control_frame(p) and all(isinstance(p.get(s), dict) and
                                    all(finite(p[s].get(k)) for k in ("x", "y", "z", "qx", "qy", "qz", "qw"))
                                    for s in ("lc", "rc"))


def run(seconds):
    check_quest(str(ADB))
    tag = "/data/local/tmp/openarm-usb-" + uuid.uuid4().hex
    cmd = [str(ADB), "-d", "shell", "-T",
           f"umask 077; echo $$ > {tag}; exec toybox nc -4 -u -l -s 127.0.0.1 -p 5006"]
    stream = PacketStream()
    frames = poses = tracked = invalid = holes = out_of_order = batched = 0
    last_rx = last_src = first_rx = None
    worst = 0.
    print("仅测 USB。Pose Transmitter 目标应为 127.0.0.1:5006；测试期间请移动双手。", flush=True)
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc, selectors.DefaultSelector() as sel:
        sel.register(proc.stdout, selectors.EVENT_READ)
        deadline = time.monotonic() + seconds
        try:
            while (remaining := deadline-time.monotonic()) > 0:
                if not sel.select(remaining):
                    break
                data = os.read(proc.stdout.fileno(), 65536)
                rx = time.monotonic()
                if not data:
                    raise RuntimeError("ADB 流提前关闭：请检查 USB 连接、设备授权及头显端口占用")
                packets = stream.feed(data)
                batched += max(0, len(packets)-1)
                for p in packets:
                    if not control_frame(p):
                        invalid += 1
                        continue
                    frames += 1
                    pose = valid_packet(p)
                    poses += pose
                    tracked += pose and (p["v"], p["vl"], p["vr"]) == (0, 0, 0)
                    if last_rx is not None:
                        gap = (rx-last_rx)*1000
                        worst = max(worst, gap)
                        out_of_order += p["t"] <= last_src
                        if gap >= 100:
                            holes += 1
                            print(f"USB 主机交付空窗 {gap:.1f} ms，发送端差 {(p['t']-last_src)*1000:.1f} ms", flush=True)
                    else:
                        first_rx = rx
                    last_rx, last_src = rx, p["t"]
        finally:
            # Killing only the host adb client can leave an orphaned UDP listener.
            script = (f'p=$(cat {tag} 2>/dev/null); case "$p" in ""|*[!0-9]*) ;; *) '
                      'if [ "$(tr "\\000" " " < /proc/$p/cmdline 2>/dev/null)" = '
                      '"toybox nc -4 -u -l -s 127.0.0.1 -p 5006 " ]; then kill "$p"; fi;; esac; '
                      f'rm -f {tag}')
            try:
                subprocess.run([str(ADB), "-d", "shell", script], timeout=3, check=False)
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
    print(f"{seconds}s USB：控制包 {frames}，含双手位姿 {poses}，双手追踪 OK {tracked}，格式不合格 {invalid}，"
          f"源时间不递增 {out_of_order}，同一次读取附带的额外包 {batched}。")
    if frames < 2:
        raise ValueError("真实样本不足，无法比较 USB 时序。请在左手菜单核对头显内的目标 IP 和端口。")
    print(f"首末包跨度 {last_rx-first_rx:.2f}s，末包至结束 {max(0., deadline-last_rx):.2f}s；"
          f"主机交付最大间隔 {worst:.1f} ms，>=100 ms 共 {holes} 次（不是单向延迟）。")
    if not tracked:
        raise ValueError("USB 已传输控制包，但没有双手追踪 OK 的位姿帧；不能据此验收遥操。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=int, default=30, choices=range(5, 121), metavar="5..120")
    try:
        run(parser.parse_args().seconds)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f"USB 手柄测试：{error}")
