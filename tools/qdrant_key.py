"""The Qdrant API key for host-side tools (daily review, judge, eval, tests), so they can still read the store.

Qdrant answers only with the `api-key` header since 2026-10-01: its port (127.0.0.1:6333) is loopback-only, but
without a key any local process, and any web page through DNS rebinding, could read every memory. The key is
QDRANT_API_KEY in .env (written by tools/install_gate.py, never printed); the containers get it through compose.
"""
from __future__ import annotations

import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def key() -> str:
    if os.environ.get("QDRANT_API_KEY"):
        return os.environ["QDRANT_API_KEY"]
    try:
        with open(os.path.join(ROOT, ".env")) as fh:
            for line in fh:
                if line.startswith("QDRANT_API_KEY="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def headers(extra: dict | None = None) -> dict:
    k = key()
    return {**({"api-key": k} if k else {}), **(extra or {})}
