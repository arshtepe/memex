#!/usr/bin/env python3
"""Put a job that no Claude session started on the background-jobs board (hooks/jobs.py), for as long as it runs.

Claude sessions' background commands are recorded by the hooks. A Windows scheduled task, a .cmd pipeline or a cron
job never passes through a hook, so it would be invisible to the sessions deciding whether the machine is free.
Wrap it:

    python tools/jobs.py run --what "auto_pipeline: @mutuals_fun reels" -- cmd /c auto_pipeline.cmd

The job is listed while the command runs and removed when it exits (also on failure or Ctrl-C). The command runs
even when the memory server is down: the board is information, never a gate. Exit code: the command's own.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import uuid
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hooks"))
import server_auth  # noqa: E402  adds this device's token to memory-server requests

SERVER = server_auth.SERVER


def post(path: str, body: dict) -> None:
    try:
        req = urllib.request.Request(SERVER + path, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=3).read()
    except Exception as e:  # noqa: BLE001
        print(f"jobs: board not updated ({type(e).__name__}); running anyway", file=sys.stderr)


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="op", required=True)
    r = sub.add_parser("run")
    r.add_argument("--what", required=True, help="what the job is, as other sessions should read it")
    r.add_argument("--session", default="", help="defaults to task:<hostname>")
    r.add_argument("cmd", nargs=argparse.REMAINDER)
    a = ap.parse_args()
    cmd = a.cmd[1:] if a.cmd[:1] == ["--"] else a.cmd
    if not cmd:
        ap.error("give the command after --")
    sess = a.session or f"task:{socket.gethostname()}"[:12]
    jid = f"ext-{uuid.uuid4().hex[:12]}"
    post("/jobs/start", {"session_id": sess, "id": jid, "what": a.what, "cwd": os.getcwd()})
    try:
        return subprocess.call(cmd)
    except KeyboardInterrupt:
        return 130
    finally:
        post("/jobs/end", {"session_id": sess, "id": jid})


if __name__ == "__main__":
    sys.exit(main())
