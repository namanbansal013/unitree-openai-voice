"""Robot speech-to-speech agent.

Architecture:
    G1 mic (UDP multicast 239.168.123.161:5555, 16 kHz mono int16 LE PCM)
      --> OpenAI Realtime API (gpt-realtime-2) over WebSocket
            input  audio/pcm @ 16 kHz
            output audio/pcm @ 16 kHz, voice "alloy"
      --> AudioClient.PlayStream(pcm_bytes) --> robot chest speaker

The robot's onboard audio service already runs AEC + beamforming on
its mic array, so the published multicast PCM is largely echo-free.
That removes the need for any client-side echo cancellation.

Usage:
    python3 robot_s2s_agent.py <iface_name> <iface_ip>
Example:
    # From Mac
    python3 robot_s2s_agent.py en7 192.168.123.99
    # From the robot dev computer (.164)
    python3 robot_s2s_agent.py eth0 192.168.123.164

Ctrl+C to stop.
"""

from __future__ import annotations

import argparse
import audioop
import base64
import json
import os
import socket
import struct
import sys
import threading
import time
from collections import Counter, deque

import websocket

import _env_loader

_env_loader.load_env()

from persona import INSTRUCTIONS, ROBOT_NAME
from web_search import WebSearchError, run_web_search
from unitree_sdk2py.core.channel import ChannelFactoryInitialize
from unitree_sdk2py.g1.audio.g1_audio_client import AudioClient


OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")
REALTIME_URL = "wss://api.openai.com/v1/realtime?model=gpt-realtime-2"

MIC_GROUP_IP = "239.168.123.161"
MIC_PORT = 5555
# G1 mic and PlayStream both use 16 kHz mono int16 LE.
ROBOT_RATE = 16000
# OpenAI Realtime requires sample rate >= 24 kHz on both input and output.
OPENAI_RATE = 24000
SAMPLE_WIDTH = 2  # bytes per sample (int16)

# Software gain applied to OpenAI's output PCM before PlayStream. The
# robot's hardware volume is already capped at 100, but OpenAI's "alloy"
# voice ships PCM at a lower amplitude than Unitree TtsMaker, so the
# chest speaker sounds quieter than the built-in voice. 2.0 (≈ +6 dB) is
# a safe default; 3.0 / 4.0 boost more but risk clipping distortion.
# Override at runtime with the G1_OUTPUT_GAIN env var.
OUTPUT_GAIN = float(os.environ.get("G1_OUTPUT_GAIN", "2.0"))

# Turn-detection config. Semantic VAD uses a classifier that is much
# better than energy-threshold VAD at ignoring echo leakage of the bot's
# own voice, so the agent doesn't interrupt itself when the chest
# speaker is loud.
#   eagerness=low    -> the most patient setting; waits longer before
#                       declaring the user is speaking. Best for noisy
#                       rooms and loud playback. Real barge-in still
#                       works because interrupt_response is on.
#   eagerness=medium -> default ("auto" maps to this).
#   eagerness=high   -> the model jumps in fast; interrupts more often.
# Tune at runtime with G1_VAD_EAGERNESS=low|medium|high|auto.
VAD_EAGERNESS = os.environ.get("G1_VAD_EAGERNESS", "low").lower()
# Allow the demo operator to disable barge-in entirely if a heckler
# keeps tripping VAD: G1_VAD_INTERRUPT=0 makes the bot finish every
# response no matter what.
VAD_INTERRUPT = os.environ.get("G1_VAD_INTERRUPT", "1") not in ("0", "false", "False")

CHUNK_MS = 80
CHUNK_BYTES = int(ROBOT_RATE * SAMPLE_WIDTH * CHUNK_MS / 1000)  # 80 ms @ 16k mono int16

PLAYSTREAM_APP = "openai_voice"
PLAY_BATCH_MS = 200  # how much audio to batch before calling PlayStream
PLAY_BATCH_BYTES = int(ROBOT_RATE * SAMPLE_WIDTH * PLAY_BATCH_MS / 1000)


TOOLS = [
    {
        "type": "function",
        "name": "web_search",
        "description": (
            "Search the live internet for up-to-date or factual information you "
            "do NOT already know. Use this for things like: current news, today's "
            "weather, sports scores, recent JIIT events or rankings, this year's "
            "fees or cut-offs, anything that depends on the current date. Do NOT "
            "use it for general knowledge questions you can already answer from "
            "your training. After the tool returns, give a short spoken-style "
            "reply in one or two sentences."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": (
                        "A focused web search query in English. Examples: "
                        "'JIIT Noida placement statistics 2025', "
                        "'weather in Noida today', 'latest news Jaypee Group'."
                    ),
                }
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
]


# Events that arrive frequently — we only count them.
NOISY_EVENT_TYPES = {
    "response.audio.delta",
    "response.audio_transcript.delta",
    "response.output_audio.delta",
    "response.output_audio_transcript.delta",
}

# Boilerplate OpenAI events that aren't useful in the conversation view.
# Shown anyway under --verbose.
QUIET_EVENT_TYPES = {
    "conversation.item.added",
    "conversation.item.done",
    "conversation.item.created",
    "response.created",
    "response.output_item.added",
    "response.output_item.done",
    "response.content_part.added",
    "response.content_part.done",
    "response.audio.done",
    "response.output_audio.done",
    "response.audio_transcript.done",
    "input_audio_buffer.committed",
    "rate_limits.updated",
}

_VERBOSE = False


def _ts() -> str:
    return time.strftime("%H:%M:%S")


def log(tag: str, msg: str) -> None:
    """Single-line log: ``HH:MM:SS  tag   message`` with a 5-char tag column."""
    print(f"{_ts()}  {tag:<5}  {msg}", flush=True)


def dbg(tag: str, msg: str) -> None:
    """Like log() but only prints when --verbose is on."""
    if _VERBOSE:
        log(tag, msg)


def _short_bytes(n: int) -> str:
    """Pretty-print a byte count: '4.4MB', '812KB', '2050B'."""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}MB"
    if n >= 1_000:
        return f"{n / 1_000:.0f}KB"
    return f"{n}B"


_INT16_MIN = -32768
_INT16_MAX = 32767


def boost_pcm(pcm: bytes, gain: float) -> bytes:
    """Multiply int16 LE mono PCM samples by `gain`, saturating at int16
    limits. Returns the original bytes unchanged when gain == 1.0."""
    if gain == 1.0 or not pcm:
        return pcm
    n = len(pcm) // 2
    if n == 0:
        return pcm
    samples = struct.unpack("<" + "h" * n, pcm)
    boosted = [
        _INT16_MAX
        if (v := int(s * gain)) > _INT16_MAX
        else (_INT16_MIN if v < _INT16_MIN else v)
        for s in samples
    ]
    return struct.pack("<" + "h" * n, *boosted)


class Resampler:
    """Stateful streaming sample-rate converter (mono, int16 LE).

    Wraps audioop.ratecv so consecutive calls with chunks of audio
    produce a continuous output stream without phase glitches at
    boundaries. audioop is stdlib in Python 3.8-3.12."""

    def __init__(self, in_rate: int, out_rate: int):
        self.in_rate = in_rate
        self.out_rate = out_rate
        self._state = None

    def __call__(self, pcm: bytes) -> bytes:
        if not pcm:
            return b""
        if self.in_rate == self.out_rate:
            return pcm
        out, self._state = audioop.ratecv(
            pcm, SAMPLE_WIDTH, 1, self.in_rate, self.out_rate, self._state
        )
        return out


class MulticastMic:
    """UDP multicast subscriber for the G1 mic stream.

    Yields chunked bytes via a thread-safe queue. Each chunk is
    CHUNK_BYTES of 16 kHz mono int16 LE PCM."""

    def __init__(self, iface_ip: str):
        self.iface_ip = iface_ip
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except OSError:
            pass
        self.sock.setsockopt(
            socket.IPPROTO_IP,
            socket.IP_MULTICAST_IF,
            socket.inet_aton(iface_ip),
        )
        self.sock.bind(("", MIC_PORT))
        mreq = struct.pack(
            "=4s4s",
            socket.inet_aton(MIC_GROUP_IP),
            socket.inet_aton(iface_ip),
        )
        self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        self.sock.settimeout(1.0)
        self._buf = bytearray()
        self._stop = threading.Event()
        self.bytes_received = 0
        self.packets = 0

    def close(self) -> None:
        self._stop.set()
        try:
            self.sock.close()
        except Exception:
            pass

    def iter_chunks(self):
        """Yield CHUNK_BYTES-sized PCM chunks. Caller must run this in a thread."""
        while not self._stop.is_set():
            try:
                data, _ = self.sock.recvfrom(65536)
            except socket.timeout:
                continue
            except OSError:
                break
            if len(data) % 2 == 1:
                data = data[:-1]
            self.packets += 1
            self.bytes_received += len(data)
            self._buf.extend(data)
            while len(self._buf) >= CHUNK_BYTES:
                yield bytes(self._buf[:CHUNK_BYTES])
                del self._buf[:CHUNK_BYTES]


class RobotSpeaker:
    """Streams PCM bytes to the robot chest speaker via PlayStream.

    Batches incoming PCM into PLAY_BATCH_BYTES blocks and dispatches
    them on a worker thread to avoid blocking the websocket loop on
    each RPC call."""

    def __init__(self, audio: AudioClient):
        self.audio = audio
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._queue: deque[bytes] = deque()
        self._cv = threading.Condition()
        self._stop = threading.Event()
        self._stream_id = str(int(time.time() * 1000))
        self._worker = threading.Thread(target=self._run, daemon=True)
        self._worker.start()
        self.batches_sent = 0
        self.bytes_sent = 0

    def append(self, pcm: bytes) -> None:
        if not pcm:
            return
        with self._lock:
            self._buf.extend(pcm)
            while len(self._buf) >= PLAY_BATCH_BYTES:
                batch = bytes(self._buf[:PLAY_BATCH_BYTES])
                del self._buf[:PLAY_BATCH_BYTES]
                with self._cv:
                    self._queue.append(batch)
                    self._cv.notify()

    def flush(self) -> None:
        with self._lock:
            if self._buf:
                batch = bytes(self._buf)
                self._buf.clear()
                with self._cv:
                    self._queue.append(batch)
                    self._cv.notify()

    def cancel(self) -> None:
        """Drop any queued audio and tell the robot to stop the current stream."""
        with self._lock:
            self._buf.clear()
        with self._cv:
            self._queue.clear()
            self._cv.notify()
        try:
            self.audio.PlayStop(PLAYSTREAM_APP)
        except Exception as e:
            log("warn", f"PlayStop: {e}")
        # Use a fresh stream id for the next response so the audio service
        # treats it as a new playback.
        self._stream_id = str(int(time.time() * 1000))
        dbg("dbg ", f"speaker cancelled; new stream_id={self._stream_id}")

    def stop(self) -> None:
        self._stop.set()
        with self._cv:
            self._cv.notify_all()
        self._worker.join(timeout=2)

    def _run(self) -> None:
        while not self._stop.is_set():
            with self._cv:
                while not self._queue and not self._stop.is_set():
                    self._cv.wait(timeout=0.5)
                if self._stop.is_set():
                    break
                batch = self._queue.popleft()
            try:
                ret = self.audio.PlayStream(PLAYSTREAM_APP, self._stream_id, batch)
                if isinstance(ret, tuple):
                    code = ret[0]
                else:
                    code = ret
                if code != 0:
                    log("warn", f"PlayStream ret={code}")
                self.batches_sent += 1
                self.bytes_sent += len(batch)
            except Exception as e:
                log("err ", f"PlayStream: {e}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Unitree G1 speech-to-speech voice agent.",
    )
    parser.add_argument("iface", help="DDS network interface (e.g. en7 on Mac, eth0 on robot)")
    parser.add_argument(
        "iface_ip",
        nargs="?",
        default=None,
        help="IPv4 address of that interface (default: derive from iface)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Log every OpenAI event (default: only conversational events).",
    )
    args = parser.parse_args()

    global _VERBOSE
    _VERBOSE = args.verbose

    if OPENAI_API_KEY is None:
        log("err", "OPENAI_API_KEY is not set (looked for .env and env vars).")
        return 1

    iface_ip = args.iface_ip
    if iface_ip is None:
        # Derive interface IP from the OS so the caller can omit it.
        try:
            import subprocess

            out = subprocess.check_output(["ifconfig", args.iface]).decode()
            for line in out.splitlines():
                line = line.strip()
                if line.startswith("inet ") and not line.startswith("inet6"):
                    iface_ip = line.split()[1]
                    break
        except Exception:
            pass
        if iface_ip is None:
            log("err", f"could not derive IP for iface {args.iface!r}; pass iface_ip explicitly.")
            return 1

    valid_eagerness = {"low", "medium", "high", "auto"}
    if VAD_EAGERNESS not in valid_eagerness:
        log(
            "err",
            f"G1_VAD_EAGERNESS={VAD_EAGERNESS!r} must be one of {sorted(valid_eagerness)}",
        )
        return 2

    log("boot", f"G1 voice agent  iface={args.iface}  ip={iface_ip}")
    log("boot", f"persona={ROBOT_NAME!r} ({len(INSTRUCTIONS)} chars)  gain={OUTPUT_GAIN:.2f}x")
    log(
        "boot",
        f"vad=semantic eagerness={VAD_EAGERNESS} "
        f"interrupt={'on' if VAD_INTERRUPT else 'off'}",
    )

    ChannelFactoryInitialize(0, args.iface)
    audio = AudioClient()
    audio.SetTimeout(10.0)
    audio.Init()
    code = audio.SetVolume(100)
    vol_info = audio.GetVolume()
    if isinstance(vol_info, tuple) and len(vol_info) >= 2 and isinstance(vol_info[1], dict):
        vol = vol_info[1].get("volume", "?")
    else:
        vol = vol_info
    if code != 0:
        log("warn", f"SetVolume returned non-zero: {code}")
    log("net ", f"DDS up  volume={vol}")

    speaker = RobotSpeaker(audio)

    mic = MulticastMic(iface_ip)
    log("net ", f"mic multicast joined ({MIC_GROUP_IP}:{MIC_PORT} via {iface_ip})")

    headers = [
        f"Authorization: Bearer {OPENAI_API_KEY}",
        "OpenAI-Safety-Identifier: unitree-robot-s2s",
    ]
    ws = websocket.create_connection(REALTIME_URL, header=headers, timeout=30)
    log("net ", "OpenAI Realtime connected (gpt-realtime-2)")

    turn_detection = {
        "type": "semantic_vad",
        "eagerness": VAD_EAGERNESS,
        "create_response": True,
        "interrupt_response": VAD_INTERRUPT,
    }
    session_update = {
        "type": "session.update",
        "session": {
            "type": "realtime",
            "instructions": INSTRUCTIONS,
            "tools": TOOLS,
            "tool_choice": "auto",
            "audio": {
                "input": {
                    "format": {"type": "audio/pcm", "rate": OPENAI_RATE},
                    "turn_detection": turn_detection,
                },
                "output": {
                    "format": {"type": "audio/pcm", "rate": OPENAI_RATE},
                    "voice": "alloy",
                },
            },
        },
    }
    log(
        "net ",
        f"session ready  tools=[{', '.join(t['name'] for t in TOOLS)}]  "
        f"audio={ROBOT_RATE}↔{OPENAI_RATE} Hz",
    )
    ws_send_lock = threading.Lock()

    def ws_send(payload: dict) -> None:
        """Thread-safe wrapper around ws.send so tool workers and the mic
        loop don't trample each other."""
        with ws_send_lock:
            ws.send(json.dumps(payload))

    ws_send(session_update)

    up = Resampler(ROBOT_RATE, OPENAI_RATE)
    down = Resampler(OPENAI_RATE, ROBOT_RATE)

    state = {
        "events_in": Counter(),
        "session_updated": False,
        "speaking": False,
        "speech_started_at": None,
        "last_response_id": None,
        "audio_chunks_out": 0,
        "audio_bytes_out": 0,
        "tool_calls": 0,
        # Mic gating: while a tool call is in flight, we drop mic audio so
        # the user can't trigger spurious VAD and so OpenAI's send buffer
        # doesn't fill up while we wait for the tool result.
        "mic_gated": False,
        "gated_at": None,
        "gated_chunks_dropped": 0,
    }
    # Safety net: must be at least a few seconds longer than
    # web_search.DEFAULT_TIMEOUT + HARD_TIMEOUT_GRACE (60 + 5 = 65), so a
    # legitimately slow web search can finish before we force-unmute.
    GATE_TIMEOUT_SEC = 90.0
    stop_event = threading.Event()

    def gate_mic(reason: str) -> None:
        if state["mic_gated"]:
            return
        state["mic_gated"] = True
        state["gated_at"] = time.time()
        dbg("gate", f"mic muted ({reason})")
        # Drop any half-utterance buffered server-side so the next user
        # turn starts clean once we unmute.
        try:
            ws_send({"type": "input_audio_buffer.clear"})
        except Exception as e:
            log("warn", f"input_audio_buffer.clear failed: {e}")

    def ungate_mic(reason: str) -> None:
        if not state["mic_gated"]:
            return
        held_for = time.time() - (state["gated_at"] or time.time())
        state["mic_gated"] = False
        state["gated_at"] = None
        dbg("gate", f"mic live ({reason}, held {held_for:.2f}s)")

    def handle_function_call(item: dict) -> None:
        """Execute a tool the model asked for, then return the result to the model."""
        name = item.get("name") or "?"
        call_id = item.get("call_id") or ""
        raw_args = item.get("arguments") or "{}"
        state["tool_calls"] += 1
        try:
            args = json.loads(raw_args) if raw_args else {}
        except Exception as e:
            log("warn", f"bad tool arguments JSON: {e}")
            args = {}

        try:
            if name == "web_search":
                query = (args.get("query") or "").strip()
                log("tool", f"-> web_search({query!r})")
                if not query:
                    output = json.dumps({"error": "query was empty"})
                else:
                    t0 = time.time()
                    answer = run_web_search(query)
                    dt = time.time() - t0
                    log("tool", f"<- web_search done ({dt:.2f}s)  {answer[:160]!r}")
                    output = json.dumps({"result": answer})
            else:
                log("warn", f"unknown tool requested: {name}")
                output = json.dumps({"error": f"unknown tool: {name}"})
        except WebSearchError as e:
            log("warn", f"web_search failed: {e}")
            output = json.dumps(
                {
                    "error": "web search is unavailable right now",
                    "detail": str(e)[:200],
                }
            )
        except Exception as e:
            log("err ", f"tool error: {e}")
            output = json.dumps({"error": f"tool error: {e}"})

        if stop_event.is_set():
            return
        try:
            ws_send(
                {
                    "type": "conversation.item.create",
                    "item": {
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": output,
                    },
                }
            )
            ws_send({"type": "response.create"})
        except Exception as e:
            log("err ", f"failed to send tool result: {e}")

    # Accumulated transcript text per output_item.id; flushed at .done or
    # on response.cancelled (barge-in).
    transcripts: dict[str, list[str]] = {}

    def flush_transcript(item_id: str, *, interrupted: bool = False) -> None:
        chunks = transcripts.pop(item_id, None)
        if not chunks:
            return
        text = "".join(chunks).strip()
        if not text:
            return
        suffix = "  (interrupted)" if interrupted else ""
        log("bot ", f'"{text}"{suffix}')

    def receiver_loop() -> None:
        while not stop_event.is_set():
            try:
                raw = ws.recv()
            except websocket.WebSocketConnectionClosedException:
                if not stop_event.is_set():
                    log("warn", "OpenAI connection closed by server.")
                break
            except Exception as e:
                if not stop_event.is_set():
                    log("err ", f"receiver: {e}")
                break

            try:
                event = json.loads(raw)
            except Exception:
                dbg("dbg ", f"non-JSON inbound: {str(raw)[:80]!r}")
                continue
            etype = event.get("type", "<no-type>")
            state["events_in"][etype] += 1

            # ---- Audio out (most frequent) -----------------------------
            if etype in ("response.audio.delta", "response.output_audio.delta"):
                if state["mic_gated"]:
                    ungate_mic("response audio started")
                b64 = event.get("delta") or event.get("audio") or ""
                if b64:
                    try:
                        pcm = base64.b64decode(b64)
                    except Exception as e:
                        log("warn", f"audio decode error: {e}")
                        continue
                    speaker.append(boost_pcm(down(pcm), OUTPUT_GAIN))
                continue

            # ---- Bot transcript (streamed text of what bot is saying) ---
            if etype in (
                "response.audio_transcript.delta",
                "response.output_audio_transcript.delta",
            ):
                item_id = event.get("item_id") or ""
                delta = event.get("delta") or ""
                if item_id and delta:
                    transcripts.setdefault(item_id, []).append(delta)
                continue

            if etype in (
                "response.audio_transcript.done",
                "response.output_audio_transcript.done",
            ):
                item_id = event.get("item_id") or ""
                # OpenAI also sends the full transcript here in `transcript`;
                # prefer that for accuracy.
                full = event.get("transcript")
                if isinstance(full, str) and full.strip():
                    transcripts[item_id] = [full]
                flush_transcript(item_id)
                continue

            # ---- Bot audio end + response end --------------------------
            if etype in ("response.audio.done", "response.output_audio.done"):
                speaker.flush()
                continue

            if etype == "response.done":
                resp = event.get("response") or {}
                state["last_response_id"] = resp.get("id")
                # Flush any transcripts that didn't get an explicit .done.
                for item in (resp.get("output") or []):
                    iid = item.get("id")
                    if iid:
                        flush_transcript(iid)
                # Dispatch any tool calls the model asked for.
                fcs = [
                    item
                    for item in (resp.get("output") or [])
                    if item.get("type") == "function_call"
                ]
                if fcs:
                    names = ", ".join(fc.get("name", "?") for fc in fcs)
                    gate_mic(f"tool call: {names}")
                for item in fcs:
                    threading.Thread(
                        target=handle_function_call,
                        args=(item,),
                        daemon=True,
                    ).start()
                continue

            if etype == "response.cancelled":
                # Barge-in: flush any text we got with an "interrupted" tag,
                # silence the speaker, unmute the mic.
                for iid in list(transcripts.keys()):
                    flush_transcript(iid, interrupted=True)
                if state["mic_gated"]:
                    ungate_mic("response cancelled")
                speaker.cancel()
                dbg("dbg ", "response.cancelled (barge-in)")
                continue

            # ---- User VAD events ---------------------------------------
            if etype == "input_audio_buffer.speech_started":
                state["speaking"] = True
                state["speech_started_at"] = time.time()
                log("user", "speaking")
                speaker.cancel()
                continue
            if etype == "input_audio_buffer.speech_stopped":
                dur = time.time() - (state["speech_started_at"] or time.time())
                state["speaking"] = False
                log("user", f"done ({dur:.2f}s)")
                continue

            # ---- Session lifecycle -------------------------------------
            if etype == "session.created":
                dbg("dbg ", "session.created")
                continue
            if etype == "session.updated":
                state["session_updated"] = True
                dbg("dbg ", "session.updated")
                continue

            # ---- Errors ------------------------------------------------
            if etype == "error":
                err = event.get("error") or {}
                msg = err.get("message") or json.dumps(err)[:200]
                code = err.get("code") or err.get("type") or "?"
                log("err ", f"OpenAI error ({code}): {msg}")
                if state["mic_gated"]:
                    ungate_mic("server error")
                continue

            # ---- Boilerplate / chatter (only with --verbose) -----------
            if etype in QUIET_EVENT_TYPES or etype in NOISY_EVENT_TYPES:
                dbg("dbg ", f"<- {etype}")
                continue

            # Anything we don't recognise: log under verbose only.
            body = json.dumps(event)
            if len(body) > 160:
                body = body[:160] + "…"
            dbg("dbg ", f"<- {etype}  {body}")

    recv_thread = threading.Thread(target=receiver_loop, daemon=True)
    recv_thread.start()

    log("info", "ready — speak near the robot, Ctrl+C to stop")

    MIC_REPORT_INTERVAL_S = 5.0
    started_at = time.time()
    mic_stats = {
        "next_report": started_at + MIC_REPORT_INTERVAL_S,
        "peak_since_last": 0,
        "rms_acc": 0.0,
        "rms_n": 0,
    }

    try:
        for chunk in mic.iter_chunks():
            # Track simple mic stats.
            n = len(chunk) // 2
            if n:
                arr = struct.unpack("<" + "h" * n, chunk)
                peak = max(abs(x) for x in arr)
                rms = (sum(x * x for x in arr) / n) ** 0.5
                if peak > mic_stats["peak_since_last"]:
                    mic_stats["peak_since_last"] = peak
                mic_stats["rms_acc"] += rms
                mic_stats["rms_n"] += 1

            # Safety: if a tool call somehow stalls past GATE_TIMEOUT,
            # auto-release the gate so the mic doesn't go dead permanently.
            if state["mic_gated"]:
                age = time.time() - (state["gated_at"] or time.time())
                if age > GATE_TIMEOUT_SEC:
                    log("warn", f"mic gate timed out after {age:.1f}s, releasing")
                    ungate_mic("safety timeout")

            if state["mic_gated"]:
                state["gated_chunks_dropped"] += 1
            else:
                up_chunk = up(chunk)
                try:
                    ws_send(
                        {
                            "type": "input_audio_buffer.append",
                            "audio": base64.b64encode(up_chunk).decode(),
                        }
                    )
                    state["audio_chunks_out"] += 1
                    state["audio_bytes_out"] += len(up_chunk)
                except Exception as e:
                    log("err ", f"mic WS send: {e}")
                    break

            now = time.time()
            if now >= mic_stats["next_report"]:
                mean_rms = (
                    mic_stats["rms_acc"] / mic_stats["rms_n"]
                    if mic_stats["rms_n"]
                    else 0
                )
                bar_len = min(20, mic_stats["peak_since_last"] // 1600)
                bar = "#" * bar_len + "·" * (20 - bar_len)
                muted = "  (muted)" if state["mic_gated"] else ""
                log(
                    "mic ",
                    f"peak={mic_stats['peak_since_last']:>5d}  rms={int(mean_rms):>4d}  "
                    f"pkts={mic.packets}  out={state['audio_chunks_out']}  "
                    f"|{bar}|{muted}",
                )
                mic_stats["peak_since_last"] = 0
                mic_stats["rms_acc"] = 0.0
                mic_stats["rms_n"] = 0
                mic_stats["next_report"] = now + MIC_REPORT_INTERVAL_S
    except KeyboardInterrupt:
        log("info", "shutting down…")
    finally:
        stop_event.set()
        mic.close()
        speaker.stop()
        try:
            audio.PlayStop(PLAYSTREAM_APP)
        except Exception:
            pass
        try:
            ws.close()
        except Exception:
            pass
        uptime = time.time() - started_at
        events_in = state["events_in"]
        user_turns = events_in.get("input_audio_buffer.speech_started", 0)
        bot_responses = events_in.get("response.done", 0)
        log(
            "stat",
            f"uptime={uptime:.0f}s  user_turns={user_turns}  "
            f"bot_responses={bot_responses}  tool_calls={state['tool_calls']}",
        )
        log(
            "stat",
            f"mic: {mic.packets} pkts / {_short_bytes(mic.bytes_received)}  ·  "
            f"sent: {state['audio_chunks_out']} chunks / "
            f"{_short_bytes(state['audio_bytes_out'])}",
        )
        log(
            "stat",
            f"play: {speaker.batches_sent} batches / "
            f"{_short_bytes(speaker.bytes_sent)}  ·  "
            f"dropped: {state['gated_chunks_dropped']} chunks (gated)",
        )
        if _VERBOSE:
            log("dbg ", f"events_in={dict(events_in)}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
