"""Live subscriber for the Unitree G1 ASR transcript topic.

Usage:
    python3 tools/listen_audio_msg.py <interface>
    python3 tools/listen_audio_msg.py en7

Listens on multiple audio-related DDS topics and prints anything that
comes through, so you can verify the robot's onboard ASR is publishing
once you flip its interaction mode from the app or joystick.
"""

import json
import os
import sys
import time
from dataclasses import dataclass
from typing import Optional

from cyclonedds.idl import IdlStruct


@dataclass
class String_(IdlStruct, typename="std_msgs.msg.dds_.String_"):
    data: str


TOPICS = [
    "rt/audio_msg",
    "rt/audio_msg/filter",
    "rt/gpt_state",
    "rt/gpt_cmd",
    "rt/gptflowfeedback",
    "rt/servicestate",
    "rt/multiplestate",
    "rt/servicestateactivate",
    "rt/event/action_store",
]


def now() -> str:
    return time.strftime("%H:%M:%S")


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: python3 tools/listen_audio_msg.py <interface>")
        return 1

    iface = sys.argv[1]
    os.environ["CYCLONEDDS_URI"] = (
        f'<CycloneDDS><Domain><General><Interfaces>'
        f'<NetworkInterface name="{iface}"/></Interfaces></General></Domain></CycloneDDS>'
    )

    from cyclonedds.domain import DomainParticipant
    from cyclonedds.topic import Topic
    from cyclonedds.sub import DataReader

    dp = DomainParticipant(0)
    readers = {}
    for name in TOPICS:
        try:
            t = Topic(dp, name, String_)
            readers[name] = DataReader(dp, t)
        except Exception as e:
            print(f"WARN: could not subscribe to {name}: {e}")

    print(f"[{now()}] Listening on: {', '.join(readers.keys())}")
    print(f"[{now()}] Speak near the robot, change app settings, etc. Ctrl+C to stop.")
    print("-" * 78)

    counts = {n: 0 for n in readers}
    last_status = time.time()
    try:
        while True:
            for name, r in readers.items():
                for s in r.take(N=20):
                    if s is None:
                        continue
                    data = getattr(s, "data", "")
                    counts[name] += 1
                    pretty: Optional[str] = None
                    try:
                        obj = json.loads(data)
                        pretty = json.dumps(obj, ensure_ascii=False)
                    except Exception:
                        pass
                    line = pretty if pretty else repr(data)
                    if len(line) > 240:
                        line = line[:240] + "…(truncated)"
                    print(f"[{now()}] {name:24} {line}")
            time.sleep(0.05)

            if time.time() - last_status >= 10.0:
                summary = ", ".join(f"{k}:{v}" for k, v in counts.items() if v) or "(no messages yet)"
                print(f"[{now()}] STATUS  {summary}")
                last_status = time.time()
    except KeyboardInterrupt:
        print()
        print(f"[{now()}] Stopping.")
        print(f"Final counts: {counts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
