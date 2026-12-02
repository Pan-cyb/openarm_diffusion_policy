"""Measure datagram arrival gaps on the Quest link without opening CAN or cameras."""
import argparse
import json
import socket
import struct
import time


def run(seconds):
    timestampns = getattr(socket, "SO_TIMESTAMPNS", 35)
    fmt = struct.Struct("@ll")
    peer = last = None
    holes = frames = 0
    worst = 0.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, timestampns, 1)
        sock.settimeout(.25)
        sock.bind(("10.42.0.1", 5006))
        print("仅测 Wi-Fi 手柄 UDP，不开相机或 CAN。请正常移动双手；不要同时运行 capture。", flush=True)
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                raw, ancillary, flags, address = sock.recvmsg(8192, socket.CMSG_SPACE(fmt.size))
            except socket.timeout:
                continue
            ts = next((fmt.unpack_from(b) for lvl, typ, b in ancillary
                       if (lvl,typ)==(socket.SOL_SOCKET,timestampns) and len(b)>=fmt.size), None)
            if flags or ts is None or peer not in (None, address):
                continue
            try:
                data = json.loads(raw)
                if not isinstance(data, dict) or not {"rc","lc","vl","vr","t"} <= data.keys():
                    continue
                src = float(data["t"])
            except (TypeError, ValueError, OverflowError):
                continue
            stamp = ts[0]*10**9+ts[1]
            if last is not None:
                gap = (stamp-last[0])/1e6
                worst = max(worst,gap)
                if gap >= 100:
                    holes += 1
                    print(f"内核收包空窗 {gap:.1f} ms，同一对包的发送端时间差 {(src-last[1])*1000:.1f} ms",flush=True)
            frames += 1
            peer, last = address, (stamp,src)
    print(f"{seconds}s 收到 {frames} 个有效格式手柄包，相邻收包最大间隔 {worst:.1f} ms，>=100 ms 共 {holes} 次。")
    if frames < 2:
        raise SystemExit("样本不足：未验证链路。请确认热点、发送目标及端口占用。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=int, default=30, choices=range(5,121), metavar="5..120")
    run(parser.parse_args().seconds)
