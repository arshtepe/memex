#!/usr/bin/env python3
"""The weekly memory cleanup routine's worklist, from the server's /lessons/cleanup (server.do_cleanup_worklist).

    python3 tools/cleanup_worklist.py [--days 8] [--cap 10]

Prints JSON: near duplicates, memories contradicted in the last --days that nobody superseded, low confidence, facts
not verified for weeks, leftovers in retired scopes, and proposed memories waiting for the user. Each list is capped at
--cap; "counts" has the full sizes. The routine prompt is config/cleanup-routine.md.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hooks"))
import server_auth  # noqa: E402  adds this device's token to memory-server requests only


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=8)
    ap.add_argument("--cap", type=int, default=10)
    a = ap.parse_args()
    url = f"{server_auth.SERVER}/lessons/cleanup?days={a.days}&cap={a.cap}"
    with urllib.request.urlopen(url, timeout=300) as r:
        print(json.dumps(json.loads(r.read().decode()), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
