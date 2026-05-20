"""Smoke test for the Mac microphone using sounddevice.

Records ~3 seconds of audio at 24 kHz mono and prints simple stats.
The first run may trigger a macOS permission prompt; click Allow.
"""

import sys

import numpy as np
import sounddevice as sd


def main() -> int:
    print("Input/Output devices:")
    print(sd.query_devices())

    duration_s = 3
    sample_rate = 24000
    print(
        f"\nRecording {duration_s} seconds from default microphone at {sample_rate} Hz..."
    )
    audio = sd.rec(
        int(duration_s * sample_rate),
        samplerate=sample_rate,
        channels=1,
        dtype="float32",
    )
    sd.wait()

    flat = audio.reshape(-1)
    peak = float(np.max(np.abs(flat)))
    rms = float(np.sqrt(np.mean(flat * flat)))
    print(f"Recorded shape: {audio.shape}")
    print(f"Peak amplitude (0..1): {peak:.4f}")
    print(f"RMS amplitude  (0..1): {rms:.6f}")
    if peak < 1e-4:
        print(
            "WARNING: Recorded audio is essentially silent. "
            "Check macOS Privacy & Security -> Microphone permissions."
        )
        return 2
    print("Mic test complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
