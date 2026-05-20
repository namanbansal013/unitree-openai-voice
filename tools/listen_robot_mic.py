"""Listen to the Unitree G1's raw microphone stream over UDP multicast.

The G1's audio service publishes 16 kHz mono signed-int16 LE PCM to
multicast group 239.168.123.161 on UDP port 5555. Joining requires
binding via the interface that's on the robot's 192.168.123.0/24 LAN.

Reference: https://github.com/unitreerobotics/unitree_sdk2_python/pull/133

Usage:
    python3 tools/listen_robot_mic.py <iface_ip> [seconds] [output_wav]

Example:
    python3 tools/listen_robot_mic.py 192.168.123.99 5 /tmp/g1_record.wav
"""

import math
import socket
import struct
import sys
import time
import wave


GROUP_IP = "239.168.123.161"
PORT = 5555
SAMPLE_RATE = 16000
NUM_CHANNELS = 1
RECV_BUF = 65536


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: python3 tools/listen_robot_mic.py <iface_ip> [seconds] [out.wav]")
        print("Example: python3 tools/listen_robot_mic.py 192.168.123.99 5 /tmp/g1_record.wav")
        return 1

    iface_ip = sys.argv[1]
    seconds = float(sys.argv[2]) if len(sys.argv) > 2 else 5.0
    out_path = sys.argv[3] if len(sys.argv) > 3 else None

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    except OSError:
        pass
    sock.setsockopt(
        socket.IPPROTO_IP,
        socket.IP_MULTICAST_IF,
        socket.inet_aton(iface_ip),
    )
    sock.bind(("", PORT))
    mreq = struct.pack(
        "=4s4s", socket.inet_aton(GROUP_IP), socket.inet_aton(iface_ip)
    )
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
    sock.settimeout(2.0)

    print(f"Joined multicast {GROUP_IP}:{PORT} via {iface_ip}")
    print(f"Listening for {seconds}s. Talk near the robot.")

    pcm = bytearray()
    start = time.time()
    last_print = start
    win_samples = []
    win_start = start
    packets = 0

    while time.time() - start < seconds:
        try:
            data, _ = sock.recvfrom(RECV_BUF)
        except socket.timeout:
            continue
        packets += 1
        if len(data) % 2 == 1:
            data = data[:-1]
        pcm.extend(data)
        n = len(data) // 2
        if n > 0:
            arr = struct.unpack("<" + "h" * n, data)
            win_samples.extend(arr)
        now = time.time()
        if now - win_start >= 0.5 and win_samples:
            peak = max(abs(x) for x in win_samples)
            rms = math.sqrt(sum(x * x for x in win_samples) / len(win_samples))
            bar = "#" * min(40, int(peak / 800))
            print(
                f"  t={now - start:5.2f}s  pkts={packets:5d}  bytes={len(pcm):8d}  "
                f"peak={peak:5d}  rms={rms:6.0f}  |{bar}"
            )
            win_samples = []
            win_start = now
        if now - last_print > 1.0:
            last_print = now

    sock.close()
    elapsed = time.time() - start
    print()
    print(f"Total: packets={packets} bytes={len(pcm)} elapsed={elapsed:.2f}s")
    inferred_rate = len(pcm) / elapsed / 2 if elapsed > 0 else 0
    print(
        f"Inferred sample rate: {inferred_rate:.0f} Hz  (expected ~{SAMPLE_RATE} Hz)"
    )

    if out_path:
        n = len(pcm) // 2
        with wave.open(out_path, "wb") as w:
            w.setnchannels(NUM_CHANNELS)
            w.setsampwidth(2)
            w.setframerate(SAMPLE_RATE)
            w.writeframes(bytes(pcm))
        print(f"Wrote {out_path} ({n} samples)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
