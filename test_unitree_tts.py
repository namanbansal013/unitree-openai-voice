"""Smoke test for Unitree G1 TTS.

Usage: python3 test_unitree_tts.py <network_interface>
Example: python3 test_unitree_tts.py en7
"""

import sys
import time

from unitree_sdk2py.core.channel import ChannelFactoryInitialize
from unitree_sdk2py.g1.audio.g1_audio_client import AudioClient


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: python3 test_unitree_tts.py <network_interface>")
        print("Example: python3 test_unitree_tts.py en7")
        return 1

    iface = sys.argv[1]
    print(f"Initializing DDS channel on interface: {iface}")
    ChannelFactoryInitialize(0, iface)

    audio = AudioClient()
    audio.SetTimeout(10.0)
    audio.Init()

    print("Setting volume to 100")
    audio.SetVolume(100)

    phrase = "Hello. Unitree audio is connected."
    print(f"Sending TTS (English, speaker_id=1): {phrase!r}")
    audio.TtsMaker(phrase, 1)

    time.sleep(4)
    print("TTS test complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
