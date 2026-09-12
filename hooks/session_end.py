#!/usr/bin/env python3
"""SessionEnd: give back every path this session holds and drop its status line, so the next session is not
left waiting for the idle timeout."""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from hooklog import Run  # noqa: E402
import server_auth  # noqa: E402,F401  adds this device's token to memory-server requests

SERVER = os.environ.get("LESSONS_SERVER", "http://127.0.0.1:8765")   # tests point hooks at the test server

try:
    payload = json.load(sys.stdin)
except Exception:
    sys.exit(0)
run = Run("session_end", payload)
try:
    req = urllib.request.Request(SERVER + "/session/end",
                                 data=json.dumps({"session_id": payload.get("session_id") or ""}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=4) as r:
        run.done(released=json.loads(r.read().decode()).get("released"))
except Exception as e:
    run.done(error=f"{type(e).__name__}: {e}"[:200])
