"""Phase 1 voice agent: Mac mic -> OpenAI Realtime -> Unitree TTS.

Usage:
    python3 phase1_voice_agent.py <unitree_network_interface> [--quiet]
Example:
    python3 phase1_voice_agent.py en7

Press Ctrl+C to stop.

Verbose by default; pass --quiet to suppress per-event logs.
"""

import argparse
import base64
import json
import os
import sys
import threading
import time
from collections import Counter

import numpy as np
import sounddevice as sd
import websocket

import _env_loader

_env_loader.load_env()

from unitree_sdk2py.core.channel import ChannelFactoryInitialize
from unitree_sdk2py.g1.audio.g1_audio_client import AudioClient


OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")
REALTIME_URL = "wss://api.openai.com/v1/realtime?model=gpt-realtime-2"
SAMPLE_RATE = 24000
CHANNELS = 1
CHUNK_MS = 40
CHUNK_SAMPLES = int(SAMPLE_RATE * CHUNK_MS / 1000)

MIC_REPORT_INTERVAL_S = 1.0
SILENCE_RMS_THRESHOLD = 1e-4

# Events that are too chatty to print one-line each (we just count them).
NOISY_EVENT_TYPES = {
    "response.audio.delta",
    "response.audio_transcript.delta",
    "response.output_audio.delta",
    "response.output_audio_transcript.delta",
    "response.output_text.delta",
    "response.text.delta",
}


def now_str() -> str:
    return time.strftime("%H:%M:%S")


def log(prefix: str, msg: str) -> None:
    print(f"[{now_str()}] {prefix} {msg}", flush=True)


def pcm16_bytes(audio_np: np.ndarray) -> bytes:
    audio_np = np.clip(audio_np, -1.0, 1.0)
    return (audio_np * 32767).astype(np.int16).tobytes()


def pcm16_base64(audio_np: np.ndarray) -> str:
    return base64.b64encode(pcm16_bytes(audio_np)).decode("utf-8")


class UnitreeSpeaker:
    def __init__(self, iface: str):
        log("UNITREE", f"Initializing DDS channel on interface: {iface}")
        ChannelFactoryInitialize(0, iface)
        self.audio = AudioClient()
        self.audio.SetTimeout(10.0)
        self.audio.Init()
        rc = self.audio.SetVolume(100)
        vol = self.audio.GetVolume()
        log("UNITREE", f"SetVolume(100) ret={rc}; GetVolume={vol}")

    def speak(self, text: str) -> None:
        text = text.strip()
        if not text:
            return
        text = text[:600]
        log("UNITREE", f"TTS -> {text!r}")
        ret = self.audio.TtsMaker(text, 1)  # speaker_id=1 = English voice on the G1.
        if ret != 0:
            log("UNITREE", f"WARN: TtsMaker returned non-zero: {ret}")


def preflight_mic_check() -> bool:
    """Open the mic for a brief moment so macOS asks for permission BEFORE
    the realtime session starts streaming. Returns True if any audio
    was captured."""
    log("MIC", "Pre-flight: capturing 1.5s to verify the mic works...")
    try:
        captured = sd.rec(
            int(1.5 * SAMPLE_RATE),
            samplerate=SAMPLE_RATE,
            channels=CHANNELS,
            dtype="float32",
        )
        sd.wait()
    except Exception as e:
        log("MIC", f"ERROR opening input stream: {e}")
        return False
    flat = captured.reshape(-1)
    peak = float(np.max(np.abs(flat)))
    rms = float(np.sqrt(np.mean(flat * flat)))
    log("MIC", f"Pre-flight peak={peak:.4f}  rms={rms:.6f}")
    if peak < SILENCE_RMS_THRESHOLD:
        log(
            "MIC",
            "WARN: pre-flight capture was effectively silent. macOS may have "
            "denied microphone permission. Open System Settings -> Privacy & "
            "Security -> Microphone and enable the app that's running Python.",
        )
        return False
    return True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("iface", help="Network interface for Unitree DDS, e.g. en7")
    parser.add_argument(
        "--quiet", action="store_true", help="Suppress per-event log lines."
    )
    parser.add_argument(
        "--no-mic-preflight",
        action="store_true",
        help="Skip the pre-flight mic check.",
    )
    args = parser.parse_args()

    if OPENAI_API_KEY is None:
        log("ENV", "Missing OPENAI_API_KEY. Set it in .env or export it.")
        return 1

    log("BOOT", f"Phase 1 voice agent starting (iface={args.iface})")

    speaker = UnitreeSpeaker(args.iface)

    if not args.no_mic_preflight:
        if not preflight_mic_check():
            log(
                "MIC",
                "Continuing anyway, but expect no response. Fix permissions and re-run.",
            )

    headers = [
        f"Authorization: Bearer {OPENAI_API_KEY}",
        "OpenAI-Safety-Identifier: unitree-local-dev",
    ]
    log("OPENAI", f"Connecting to {REALTIME_URL}")
    try:
        ws = websocket.create_connection(REALTIME_URL, header=headers, timeout=30)
    except Exception as e:
        log("OPENAI", f"Connection failed: {e}")
        return 2
    log("OPENAI", "Connected.")

    session_update = {
        "type": "session.update",
        "session": {
            "type": "realtime",
            "instructions": (
                "You are a helpful voice assistant running on a Unitree robot. "
                "Reply in short, spoken sentences in ENGLISH. "
                "Do not claim you can move the robot. "
                "Do not issue physical robot actions."
            ),
            "audio": {
                "input": {
                    "format": {"type": "audio/pcm", "rate": SAMPLE_RATE},
                    "turn_detection": {"type": "server_vad"},
                },
                "output": {
                    "format": {"type": "audio/pcm", "rate": SAMPLE_RATE},
                    "voice": "alloy",
                },
            },
        },
    }
    log("OPENAI", "-> session.update")
    ws.send(json.dumps(session_update))

    assistant_text_parts: list[str] = []
    text_lock = threading.Lock()
    stop_event = threading.Event()

    state = {
        "events_in": Counter(),
        "audio_chunks_out": 0,
        "audio_bytes_out": 0,
        "session_updated": False,
        "speech_started_at": None,
        "last_speech_started_at": None,
        "last_response_id": None,
    }

    def receiver_loop() -> None:
        nonlocal assistant_text_parts
        while not stop_event.is_set():
            try:
                raw = ws.recv()
            except websocket.WebSocketConnectionClosedException:
                if not stop_event.is_set():
                    log("OPENAI", "Connection closed by server.")
                break
            except Exception as e:
                if not stop_event.is_set():
                    log("OPENAI", f"Receiver error: {e}")
                break

            try:
                event = json.loads(raw)
            except Exception:
                log("OPENAI", f"<- non-JSON: {str(raw)[:80]!r}")
                continue

            event_type = event.get("type", "<no-type>")
            state["events_in"][event_type] += 1

            text_delta_types = (
                "response.output_text.delta",
                "response.text.delta",
                "response.audio_transcript.delta",
                "response.output_audio_transcript.delta",
            )
            response_done_types = (
                "response.done",
                "response.completed",
            )

            if event_type in text_delta_types:
                delta = event.get("delta", "")
                with text_lock:
                    assistant_text_parts.append(delta)
                if not args.quiet:
                    sys.stdout.write(delta)
                    sys.stdout.flush()
            elif event_type in response_done_types:
                with text_lock:
                    text = "".join(assistant_text_parts).strip()
                    assistant_text_parts = []
                resp_id = (
                    event.get("response", {}).get("id")
                    or event.get("id")
                    or "?"
                )
                if not args.quiet:
                    print()
                log(
                    "OPENAI",
                    f"<- {event_type} (response_id={resp_id}, text_len={len(text)})",
                )
                if text:
                    speaker.speak(text)
                else:
                    log("OPENAI", "WARN: response.done with no accumulated text.")
            elif event_type == "session.updated":
                state["session_updated"] = True
                log("OPENAI", "<- session.updated")
            elif event_type == "session.created":
                log("OPENAI", "<- session.created")
            elif event_type == "input_audio_buffer.speech_started":
                state["last_speech_started_at"] = time.time()
                log("OPENAI", "<- input_audio_buffer.speech_started (VAD: speaking)")
            elif event_type == "input_audio_buffer.speech_stopped":
                started = state.get("last_speech_started_at")
                dur = (time.time() - started) if started else 0.0
                log(
                    "OPENAI",
                    f"<- input_audio_buffer.speech_stopped (spoke for {dur:.2f}s)",
                )
            elif event_type == "input_audio_buffer.committed":
                log("OPENAI", "<- input_audio_buffer.committed")
            elif event_type == "response.created":
                rid = event.get("response", {}).get("id")
                state["last_response_id"] = rid
                log("OPENAI", f"<- response.created (id={rid})")
            elif event_type == "error":
                log("OPENAI", "<- error:")
                print(json.dumps(event, indent=2))
            elif event_type in NOISY_EVENT_TYPES:
                pass  # counted only
            else:
                if not args.quiet:
                    body = json.dumps(event)
                    if len(body) > 160:
                        body = body[:160] + "...(truncated)"
                    log("OPENAI", f"<- {event_type}  {body}")

    recv_thread = threading.Thread(target=receiver_loop, daemon=True)
    recv_thread.start()

    mic_stats = {
        "next_report_at": time.time() + MIC_REPORT_INTERVAL_S,
        "peak_since_last": 0.0,
        "rms_acc": 0.0,
        "rms_n": 0,
        "any_audio": False,
    }

    def mic_callback(indata, frames, time_info, status):
        if status:
            log("MIC", f"status: {status}")

        mono = indata[:, 0]
        peak = float(np.max(np.abs(mono)))
        rms = float(np.sqrt(np.mean(mono * mono)))
        if peak > mic_stats["peak_since_last"]:
            mic_stats["peak_since_last"] = peak
        mic_stats["rms_acc"] += rms
        mic_stats["rms_n"] += 1
        if peak > SILENCE_RMS_THRESHOLD:
            mic_stats["any_audio"] = True

        audio_b64 = pcm16_base64(mono)
        try:
            ws.send(
                json.dumps(
                    {"type": "input_audio_buffer.append", "audio": audio_b64}
                )
            )
            state["audio_chunks_out"] += 1
            state["audio_bytes_out"] += len(audio_b64)
        except Exception as e:
            log("MIC", f"WS send error: {e}")

        now = time.time()
        if now >= mic_stats["next_report_at"]:
            mean_rms = (
                mic_stats["rms_acc"] / mic_stats["rms_n"]
                if mic_stats["rms_n"]
                else 0.0
            )
            bar_len = min(40, int(mic_stats["peak_since_last"] * 200))
            bar = "#" * bar_len
            log(
                "MIC",
                f"peak={mic_stats['peak_since_last']:.3f} rms={mean_rms:.5f} "
                f"chunks_out={state['audio_chunks_out']} |{bar}",
            )
            mic_stats["peak_since_last"] = 0.0
            mic_stats["rms_acc"] = 0.0
            mic_stats["rms_n"] = 0
            mic_stats["next_report_at"] = now + MIC_REPORT_INTERVAL_S

    log("MIC", "Opening realtime input stream (24 kHz mono, 40 ms chunks)")
    log("INFO", "Speak into your Mac microphone. Ctrl+C to stop.")

    try:
        with sd.InputStream(
            samplerate=SAMPLE_RATE,
            channels=CHANNELS,
            dtype="float32",
            blocksize=CHUNK_SAMPLES,
            callback=mic_callback,
        ):
            # Periodic high-level status while we run.
            while True:
                time.sleep(5.0)
                top_events = ", ".join(
                    f"{k}:{v}" for k, v in state["events_in"].most_common(5)
                ) or "(none yet)"
                log(
                    "STATUS",
                    f"session_updated={state['session_updated']} "
                    f"chunks_out={state['audio_chunks_out']} "
                    f"any_mic_audio={mic_stats['any_audio']} "
                    f"top_in_events=[{top_events}]",
                )
    except KeyboardInterrupt:
        log("INFO", "Stopping...")
    finally:
        stop_event.set()
        log("STATS", f"Total inbound event types: {dict(state['events_in'])}")
        log("STATS", f"Total audio chunks sent: {state['audio_chunks_out']}")
        try:
            ws.close()
        except Exception:
            pass

    return 0


if __name__ == "__main__":
    sys.exit(main())
