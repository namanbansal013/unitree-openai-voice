# Unitree G1 voice agent

A live, interrupt-able **speech-to-speech** voice agent for the **Unitree G1**
humanoid, built on **OpenAI Realtime (`gpt-realtime-2`)** over WebSocket.

The robot listens with its onboard mic array (built-in beamforming + AEC),
talks via its chest speaker, and **runs either on a laptop tethered over
USB-C ethernet or directly on the robot's onboard Jetson** (see
[Onboard deployment](#onboard-deployment-no-laptop) for the autonomous
mode). It speaks **English or Hindi**, mirrors the user's language
(Hinglish welcome), and can **search the live internet** for specific
facts it doesn't know.

Built for an auditorium demo at Jaypee Institute of Information Technology
(JIIT), but the agent itself is generic — just edit `persona.py` to point it
at your own org / persona.

## Quick start (laptop mode)

```bash
git clone https://github.com/namanbansal013/unitree-openai-voice.git
cd unitree-openai-voice
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
git clone https://github.com/unitreerobotics/unitree_sdk2_python.git
pip install -e ./unitree_sdk2_python

cp .env.example .env
# edit .env and paste your OPENAI_API_KEY

# Find the network interface your USB-C ethernet adapter is on:
ifconfig | grep -B1 192.168.123 | head -5

python3 robot_s2s_agent.py <iface>     # e.g. en7 on Mac, eth0 on the robot
```

Walk up to the robot and start talking. `Ctrl+C` to stop.

To unplug the laptop and let the robot run the agent on its own onboard
Jetson, jump to [Onboard deployment](#onboard-deployment-no-laptop).

```
        ┌───────────────────────────────────────────────────────────┐
        │  G1 mic array                                              │
        │   └─► UDP multicast 239.168.123.161:5555                   │
        │       (16 kHz mono int16 LE PCM, with onboard AEC)         │
        └────────────────────────┬───────────────────────────────────┘
                                 ▼
         ┌───────────────────────────────────────────────────────────┐
         │  robot_s2s_agent.py  (Mac OR robot Jetson)                 │
         │  ─ resample 16 → 24 kHz                                    │
         │  ─ WebSocket to OpenAI Realtime (`gpt-realtime-2`)         │
         │     semantic VAD, EN/HI, "alloy" voice, JIIT persona       │
         │  ─ resample 24 → 16 kHz                                    │
         │  ─ AudioClient.PlayStream(pcm) → chest speaker             │
         └────────────────────────┬───────────────────────────────────┘
                                  ▼
                          🤖  G1 chest speaker
```

## Layout

```
unitree-openai-voice/
├── robot_s2s_agent.py     # ⭐ the main agent (robot mic + speaker)
├── persona.py             # personality / system prompt
├── web_search.py          # web_search function tool implementation
├── phase1_voice_agent.py  # legacy Mac-mic + Unitree TTS agent (kept for reference)
│
├── tools/
│   ├── listen_robot_mic.py # records the robot's mic to a .wav
│   └── listen_audio_msg.py # subscribes to DDS topics (rt/audio_msg etc.)
│
├── deploy/
│   └── g1-voice.service    # systemd unit for autostart on the Jetson
│
├── test_unitree_tts.py    # G1 says "Hello…"
├── test_openai_key.py     # checks the OpenAI Realtime endpoint
├── test_mac_mic.py        # quick Mac mic level check
│
├── _env_loader.py         # tiny stdlib-only .env loader
├── .env.example           # copy to .env and fill in your OPENAI_API_KEY
├── requirements.txt
└── README.md
```

## Networking

The host (Mac or the robot's onboard dev computer) talks to the robot's
audio service over a USB-C → Ethernet adapter.

| Side                       | Value                            |
| -------------------------- | -------------------------------- |
| Host iface (example on Mac)| `en7` ("USB 10/100/1000 LAN")    |
| Host IP on that iface      | `192.168.123.99/24`              |
| G1 audio service (PC1)     | `192.168.123.161`                |
| G1 dev computer (Jetson)   | `192.168.123.164`                |
| G1 mic multicast group     | `239.168.123.161:5555`           |

Find the right interface:

```bash
ifconfig | grep -B1 192.168.123 | head -5
```

If you've never set a static IP on the host side, on macOS:

```bash
sudo networksetup -setmanual "USB 10/100/1000 LAN" \
    192.168.123.99 255.255.255.0 192.168.123.1
sudo networksetup -ordernetworkservices \
    "Wi-Fi" "USB 10/100/1000 LAN" "Thunderbolt Bridge"
```

(Wi-Fi stays first in the service order so general internet still routes
out of Wi-Fi, while the 192.168.123.0/24 subnet routes via USB-C ethernet.)

## Running the demo

```bash
source .venv/bin/activate
python3 robot_s2s_agent.py en7        # iface IP auto-derived
python3 robot_s2s_agent.py en7 192.168.123.99   # ...or pass it explicitly
python3 robot_s2s_agent.py en7 --verbose         # full event firehose for debugging
```

`Ctrl+C` to stop.

### Example session

```
17:30:00  boot   G1 voice agent  iface=en7  ip=192.168.123.99
17:30:00  boot   persona='G1' (4123 chars)  gain=2.00x
17:30:00  boot   vad=semantic eagerness=low interrupt=on
17:30:00  net    DDS up  volume=100
17:30:00  net    mic multicast joined (239.168.123.161:5555 via en7)
17:30:00  net    OpenAI Realtime connected (gpt-realtime-2)
17:30:00  net    session ready  tools=[web_search]  audio=16↔24 kHz
17:30:00  info   ready — speak near the robot, Ctrl+C to stop

17:30:08  user   speaking
17:30:09  user   done (1.34s)
17:30:10  bot    "Namaste! I'm G1, JIIT's resident humanoid robot."

17:30:20  user   speaking
17:30:22  user   done (1.78s)
17:30:23  bot    "एक सेकंड, चेक करता हूँ."
17:30:23  tool   -> web_search('JIIT Noida 2025 placement statistics')
17:30:25  tool   <- web_search done (2.14s)  'JIIT 2025 placement rate ~85%.'
17:30:25  bot    "Around 85% as per JIIT's 2025 stats."

17:30:45  mic    peak=12450  rms= 890  pkts=2750  out=2240  |#######·············|

^C
17:31:30  info   shutting down…
17:31:30  stat   uptime=90s  user_turns=2  bot_responses=3  tool_calls=1
17:31:30  stat   mic: 2750 pkts / 4.4MB  ·  sent: 2240 chunks / 358KB
17:31:30  stat   play: 22 batches / 812KB  ·  dropped: 12 chunks (gated)
```

## Onboard deployment (no laptop)

To untether the demo, install the agent on the robot's onboard dev
computer (the Jetson at `192.168.123.164`, often called "PC2"). Once
configured, you can power the robot, walk away from your laptop, and
the agent runs on its own.

Two things change vs the laptop mode:

1. **Interface name is `eth0`** on the Jetson (it's the built-in NIC on
   the G1 LAN), not `en7`.
2. **The Jetson needs its own internet** (Wi-Fi or any wired uplink) to
   reach the OpenAI API. The laptop is no longer in the loop.

### 1. SSH into the Jetson

Default Unitree credentials (change them with `passwd` after first login):

```bash
ssh unitree@192.168.123.164    # password: 123
```

Every command after this runs **on the robot**, not on your laptop.

### 2. Get the Jetson on Wi-Fi (or any uplink)

Verify whether it already has internet:

```bash
curl -sI https://api.openai.com/v1/responses -o /dev/null -w "%{http_code}\n"
# Expect: 401 (auth required) → good, internet works.
# 000 / hang → no internet, configure below.
```

Two common ways to bring up Wi-Fi on the Jetson:

```bash
# Option A — NetworkManager (most common Ubuntu Jetson images)
nmcli device wifi list
sudo nmcli device wifi connect "<SSID>" password "<PASSWORD>"

# Option B — netplan (no NetworkManager)
sudo nano /etc/netplan/01-wifi.yaml
sudo netplan apply
```

Re-run the `curl` check. **Do not move on until you see `401`** — without
internet the agent can't reach OpenAI.

> **Gotcha:** captive portals (Wi-Fi sign-in pages) and 802.1X
> (eduroam-style auth) don't work headlessly. For those, either tether
> via a phone hotspot or have an admin pre-register the Jetson's MAC.

### 3. Clone the repo and install dependencies

```bash
cd ~
git clone https://github.com/namanbansal013/unitree-openai-voice.git
cd unitree-openai-voice

python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

git clone https://github.com/unitreerobotics/unitree_sdk2_python.git
pip install -e ./unitree_sdk2_python
```

If `cyclonedds` fails to build, install the system package first and retry:

```bash
sudo apt install -y cmake cyclonedds-dev
pip install --no-build-isolation cyclonedds
```

### 4. Drop in your OpenAI key

```bash
cp .env.example .env
nano .env     # paste OPENAI_API_KEY=sk-…
chmod 600 .env
```

### 5. Smoke tests (recommended)

```bash
source .venv/bin/activate

python3 test_unitree_tts.py eth0      # robot says "Hello…"
python3 test_openai_key.py            # OpenAI Realtime reachable
python3 robot_s2s_agent.py eth0       # full agent, talk to it, Ctrl+C
```

Boot lines should look identical to laptop mode except `iface=eth0`.

### 6. Run for real under tmux (survives SSH disconnect)

This is the **demo-day workflow**. Inside `tmux`, the agent keeps running
when you close the SSH window or unplug your laptop.

```bash
sudo apt install -y tmux                                  # one time

tmux new -s g1
cd ~/unitree-openai-voice
source .venv/bin/activate
python3 robot_s2s_agent.py eth0
```

| Action | Keys |
| --- | --- |
| Detach (leave running) | `Ctrl-B` then `D` |
| Re-attach later | `ssh unitree@192.168.123.164 -t tmux attach -t g1` |
| Stop the agent | `Ctrl-C` inside the tmux pane |
| Kill the session | `tmux kill-session -t g1` |

### 7. (Optional) Autostart on boot via systemd

For an unattended kiosk, install the bundled unit so the agent comes up
automatically every time the robot is powered on.

```bash
# Still SSH'd into the Jetson
sudo cp ~/unitree-openai-voice/deploy/g1-voice.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now g1-voice.service

# Watch live logs:
journalctl -u g1-voice.service -f
```

Useful service commands:

```bash
sudo systemctl status   g1-voice.service       # is it running?
sudo systemctl restart  g1-voice.service       # bounce it
sudo systemctl stop     g1-voice.service       # stop until next boot
sudo systemctl disable  g1-voice.service       # don't start on boot
```

The unit assumes the repo is at `/home/unitree/unitree-openai-voice` and
the venv is at `.venv/` inside it. If you put it somewhere else, edit
`WorkingDirectory` and `ExecStart` in
[`deploy/g1-voice.service`](./deploy/g1-voice.service) before copying.

> **Heads-up:** autostart costs real money. The agent holds an OpenAI
> Realtime session open whenever the robot is on, even if nobody is
> talking. For ad-hoc demos, prefer tmux (step 6) and start the agent
> only when you want it. For a permanent kiosk, gate it on a wake word
> or a physical button.

### Updating the agent on the Jetson

After you push new code to GitHub:

```bash
ssh unitree@192.168.123.164
cd ~/unitree-openai-voice
git pull
sudo systemctl restart g1-voice.service     # if using systemd
# or, if using tmux:
tmux send-keys -t g1 C-c
tmux send-keys -t g1 'python3 robot_s2s_agent.py eth0' Enter
```

### Turn detection (semantic VAD)

The agent uses **OpenAI's semantic VAD** for turn detection, not the
default energy-threshold `server_vad`. Semantic VAD runs a small
classifier on the incoming audio and is much better at ignoring the
robot's own voice leaking back into its mic — so the bot doesn't keep
interrupting itself when the chest speaker is loud.

Default config:

| Knob | Default | Meaning |
| --- | --- | --- |
| `G1_VAD_EAGERNESS` | `low` | How quickly VAD decides "user is speaking". `low` is most patient (recommended for noisy rooms and high output gain), `medium`/`auto` is balanced, `high` interrupts the bot fast. |
| `G1_VAD_INTERRUPT` | `1` | If `0`/`false`, real human barge-in is disabled and the bot finishes every response no matter what. Useful if a heckler keeps tripping VAD. |

Tune on the fly:

```bash
# Default — louder bot, hard to interrupt by accident
python3 robot_s2s_agent.py en7

# Audience is quiet and you want fast back-and-forth
G1_VAD_EAGERNESS=medium python3 robot_s2s_agent.py en7

# Read-only "kiosk" mode — bot can't be interrupted at all
G1_VAD_INTERRUPT=0 python3 robot_s2s_agent.py en7
```

The active config is printed in the `boot` log lines.

### Output volume / gain

The robot's hardware volume is set to 100 (the max) at boot via
`AudioClient.SetVolume(100)`. OpenAI's "alloy" voice still ships PCM at a
lower amplitude than Unitree's built-in TtsMaker, so we apply software
gain on top before handing samples to `PlayStream`. The default is **2.0×
(≈ +6 dB)** with proper int16 saturation (no wraparound).

Tune it for the room with the `G1_OUTPUT_GAIN` env var:

```bash
# Louder (good for auditoriums); 3.0 ≈ +9.5 dB
G1_OUTPUT_GAIN=3.0 python3 robot_s2s_agent.py en7

# Even louder; watch for clipping/distortion above ~4.0
G1_OUTPUT_GAIN=4.0 python3 robot_s2s_agent.py en7

# Disable boost entirely
G1_OUTPUT_GAIN=1.0 python3 robot_s2s_agent.py en7
```

The active gain is printed in the `boot` log lines.

## Persona / system prompt

The robot's personality lives in **[`persona.py`](./persona.py)**.

- `ROBOT_NAME` — the name the agent uses ("G1" by default).
- `INSTRUCTIONS` — the system prompt sent at `session.update`. Tuned for the
  JIIT auditorium demo: short conversational replies that **mirror the
  user's language between English and Hindi** (Hinglish/code-mixing
  welcome), JIIT facts the model can use confidently, `web_search` for
  anything specific or current (queries always go out in English for
  better recall), no politics/religion, no claims of physical motion.

To rename the robot or adjust the persona, edit `persona.py` and restart
`robot_s2s_agent.py`. Nothing else needs to change.

## Web search (live internet)

G1 can look things up on the live internet for questions that depend on
current information (weather, news, recent JIIT events, this year's stats,
etc.). This is exposed to OpenAI Realtime as a `function` tool called
`web_search`. When the model decides to call it:

1. Realtime emits a `function_call` item with a `query`.
2. The agent calls **OpenAI's Responses API** with the built-in `web_search`
   tool from the same account / key.
3. The Responses API does the actual search and returns a short
   spoken-style summary.
4. The agent posts that string back as a `function_call_output`, and the
   model speaks the answer.

Typical end-to-end latency is ~3-7 seconds. The persona tells G1 to use
it eagerly for any specific factual question (not just live info) and to
briefly acknowledge in the same response — e.g. "let me check that for
you" — so the audience isn't left in dead air.

To try the tool directly without the agent:

```bash
python3 web_search.py "JIIT Noida placement 2025"
python3 web_search.py "current weather in Noida"
```

To disable web search, comment out `TOOLS` in `robot_s2s_agent.py` (and
remove the `web_search` paragraph from `persona.py`).

## Smoke tests

Run any of these standalone to isolate a problem. Substitute `<iface>`
with `en7` on Mac or `eth0` on the robot Jetson; substitute `<iface_ip>`
with the host's IP on that interface (e.g. `192.168.123.99` on Mac,
`192.168.123.164` on the Jetson).

```bash
# Robot can speak (TTS, English, full volume)
python3 test_unitree_tts.py <iface>

# OpenAI Realtime is reachable with the current key
python3 test_openai_key.py

# Mac mic captures audio (only useful for the legacy phase1 agent)
python3 test_mac_mic.py

# Robot mic stream is live (records 5 s to /tmp/g1_record.wav)
python3 tools/listen_robot_mic.py <iface_ip> 5 /tmp/g1_record.wav
afplay /tmp/g1_record.wav      # macOS  (use `aplay` on Linux)

# Watch DDS audio topics (rt/audio_msg, rt/gpt_state, ...)
python3 tools/listen_audio_msg.py <iface>
```

## Legacy: phase1 Mac-mic agent

`phase1_voice_agent.py` is the older Mac-mic-to-Unitree-TTS prototype from the
original setup PDF. It works, but it has the classic echo problem (the Mac
mic re-captures the chest speaker) and the robot replies as TTS rather than
the OpenAI voice. Use only if you specifically need the Mac mic.

```bash
python3 phase1_voice_agent.py en7
```

## Implementation notes

- Realtime endpoint: `wss://api.openai.com/v1/realtime?model=gpt-realtime-2`
- Turn detection is **semantic VAD** running at OpenAI, not on the host.
- The robot's mic stream (UDP multicast on the 123.x LAN) is documented on
  the upstream SDK PR
  [unitree_sdk2_python#133](https://github.com/unitreerobotics/unitree_sdk2_python/pull/133).
- `audioop.ratecv` is used for stateful 16 ↔ 24 kHz resampling so chunk
  boundaries don't introduce phase glitches.
- `PlayStream` is dispatched on a background thread so the WebSocket loop
  never blocks on an RPC call.
- During a tool call the mic is **gated** (audio dropped before it's even
  resampled) so the search latency can't trigger spurious VAD, and so the
  bot's own pre-tool acknowledgement ("let me check that…") doesn't
  immediately self-cancel.
- On user barge-in (`speech_started`), the queued audio is flushed and a
  fresh `stream_id` is used for the next reply so the audio service treats
  it as a new playback.

## License

[MIT](./LICENSE).
