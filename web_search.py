"""Web search helper used by the Realtime agent as a function tool.

Calls OpenAI's Responses API with the built-in `web_search` tool, asks
the model to compress the result into a couple of spoken-style sentences,
and returns that string. Same OpenAI account / key as the Realtime
session — no extra signup needed.

This module is intentionally stdlib-only so it can be imported from any
agent without dragging in the `openai` package.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request


RESPONSES_URL = "https://api.openai.com/v1/responses"
DEFAULT_MODEL = "gpt-4o"
# urllib's per-read timeout. The Responses API has been observed to take
# 30+ seconds for sparse queries; 60s covers the long tail without
# letting the demo hang indefinitely.
DEFAULT_TIMEOUT = 60.0
# Grace period for our outer watchdog. urllib should raise its own
# timeout first; if it doesn't (SSL stalls etc.), we kill the wait
# anyway after timeout + this many seconds.
HARD_TIMEOUT_GRACE = 5.0
# Hard cap on the post-search rewrite. The web search itself is the slow
# part, but model token generation also adds time linearly. 200 tokens
# is about 150 words — comfortably above our "<=25 words" instruction
# while leaving headroom for the Responses API's internal tool-call
# bookkeeping (which also consumes from this budget).
DEFAULT_MAX_OUTPUT_TOKENS = 200

VOICE_SUMMARY_PROMPT = (
    "Web search query: {query}\n\n"
    "You are the BACKEND of a voice assistant running on a humanoid robot in "
    "front of a live audience. Search the web, then reply with the SINGLE MOST "
    "RELEVANT fact in ONE short spoken-style sentence of 25 WORDS OR FEWER. "
    "Plain prose only. No preamble, no 'I found that', no URLs, no citations, "
    "no markdown, no lists, no bracketed sources. Do not restate the question. "
    "Start with the answer itself. If the search returned nothing useful, "
    "reply in 10 words or fewer that you couldn't find it."
)


class WebSearchError(RuntimeError):
    pass


def run_web_search(
    query: str,
    *,
    model: str = DEFAULT_MODEL,
    timeout: float = DEFAULT_TIMEOUT,
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
    api_key: str | None = None,
) -> str:
    """Run a live web search and return a short spoken-style answer.

    Raises WebSearchError on transport or API failure. The agent should
    catch this and return a graceful "I couldn't reach the web" string
    to the model instead of crashing the session.
    """

    key = api_key or os.environ.get("OPENAI_API_KEY")
    if not key:
        raise WebSearchError("OPENAI_API_KEY is not set")
    if not query or not query.strip():
        raise WebSearchError("empty query")

    body = json.dumps(
        {
            "model": model,
            "input": VOICE_SUMMARY_PROMPT.format(query=query.strip()),
            "tools": [{"type": "web_search"}],
            "max_output_tokens": max_output_tokens,
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        RESPONSES_URL,
        data=body,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    # Run the request on a worker thread so a stuck SSL read can never
    # pin our caller for longer than `timeout + HARD_TIMEOUT_GRACE`. The
    # worker daemonises and will get cleaned up at interpreter exit if
    # it ever overruns.
    box: dict[str, object] = {}

    def worker() -> None:
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                box["data"] = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                err_body = e.read().decode("utf-8", errors="replace")
            except Exception:
                err_body = ""
            box["error"] = WebSearchError(f"HTTP {e.code}: {err_body[:300]}")
        except (urllib.error.URLError, TimeoutError, socket.timeout) as e:
            box["error"] = WebSearchError(f"network: {e}")
        except Exception as e:
            box["error"] = WebSearchError(f"unexpected: {e!r}")

    th = threading.Thread(target=worker, daemon=True)
    th.start()
    th.join(timeout=timeout + HARD_TIMEOUT_GRACE)
    if th.is_alive():
        raise WebSearchError(
            f"hard watchdog: web search exceeded "
            f"{timeout + HARD_TIMEOUT_GRACE:.0f}s"
        )

    err = box.get("error")
    if isinstance(err, WebSearchError):
        raise err
    data = box.get("data")
    if not isinstance(data, dict):
        raise WebSearchError("no response body")

    status = data.get("status")
    text_parts: list[str] = []
    for item in data.get("output", []) or []:
        if item.get("type") != "message":
            continue
        for c in item.get("content", []) or []:
            if c.get("type") in ("output_text", "text"):
                t = c.get("text", "")
                if t:
                    text_parts.append(t)

    answer = " ".join(text_parts).strip()
    # "incomplete" is fine as long as we got something usable; only treat
    # genuinely empty results as failures.
    if status not in (None, "completed") and not answer:
        raise WebSearchError(f"non-completed status: {status}")
    if not answer:
        raise WebSearchError("no message content in response")
    return answer


if __name__ == "__main__":
    import sys

    import _env_loader

    _env_loader.load_env()

    q = " ".join(sys.argv[1:]) or "What time is it in Noida right now?"
    t0 = time.time()
    try:
        answer = run_web_search(q)
    except WebSearchError as e:
        print(f"ERROR: {e}")
        sys.exit(1)
    print(f"[{time.time() - t0:.2f}s] {answer}")
