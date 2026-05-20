"""Minimal .env loader so scripts work without modifying the shell.

Loads `KEY=VALUE` lines from a .env file next to this module into os.environ
(only if not already set). Avoids adding a dependency.
"""

from __future__ import annotations

import os
from pathlib import Path


def load_env(path: str | os.PathLike | None = None) -> None:
    if path is None:
        path = Path(__file__).resolve().parent / ".env"
    p = Path(path)
    if not p.exists():
        return
    for raw in p.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value
