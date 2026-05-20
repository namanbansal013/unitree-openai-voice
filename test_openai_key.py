"""Smoke test for the OpenAI Realtime WebSocket endpoint.

Connects, sends a `session.update`, waits briefly for at least one event,
then closes. Verifies that the API key is valid and the Realtime endpoint
is reachable.
"""

import json
import os
import sys
import time

import websocket

import _env_loader

_env_loader.load_env()


REALTIME_URL = "wss://api.openai.com/v1/realtime?model=gpt-realtime-2"


def main() -> int:
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        print("OPENAI_API_KEY is not set.")
        return 1

    headers = [f"Authorization: Bearer {api_key}"]
    print(f"Connecting to {REALTIME_URL} ...")
    try:
        ws = websocket.create_connection(REALTIME_URL, header=headers, timeout=15)
    except websocket.WebSocketBadStatusException as e:
        print(f"HTTP error from Realtime endpoint: {e}")
        body = getattr(e, "resp_body", None)
        if body:
            try:
                print("Body:", body.decode("utf-8", errors="replace"))
            except Exception:
                pass
        return 2
    except Exception as e:
        print(f"Connection failed: {e}")
        return 3

    print("Connected. Sending session.update (text-only) ...")
    ws.send(
        json.dumps(
            {
                "type": "session.update",
                "session": {
                    "type": "realtime",
                    "instructions": "You are a connection smoke test. Respond very briefly if asked.",
                    "output_modalities": ["text"],
                },
            }
        )
    )

    deadline = time.time() + 6
    saw_session = False
    while time.time() < deadline:
        try:
            ws.settimeout(max(0.5, deadline - time.time()))
            raw = ws.recv()
        except websocket.WebSocketTimeoutException:
            break
        except Exception as e:
            print(f"Receive error: {e}")
            break
        try:
            msg = json.loads(raw)
        except Exception:
            print("Non-JSON message:", raw[:200])
            continue
        et = msg.get("type", "")
        print(f"  <- {et}")
        if et.startswith("session."):
            saw_session = True
        if et == "error":
            print("OpenAI error event:", json.dumps(msg, indent=2)[:600])
            ws.close()
            return 4

    ws.close()
    if not saw_session:
        print("Connected but did not receive a session.* event. Auth still appears OK.")
    print("OpenAI Realtime smoke test complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
