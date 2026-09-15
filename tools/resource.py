#!/usr/bin/env python3
"""Shared machine resources from the shell (see resources.py and resources.json).

    python3 tools/resource.py status [gpu]
    python3 tools/resource.py acquire gpu --session <id> --purpose "render intro video" [--units 1] [--ttl 60]
    python3 tools/resource.py release [gpu] --session <id>
    python3 tools/resource.py run gpu --session <id> --purpose "render" [--wait 1800] -- ffmpeg -i in.mov ...

`run` is the one to use for jobs: it waits in the queue (up to --wait seconds, 0 = give up at once), runs the
command once granted, renews the hold while it runs so a long job never loses it, and releases it on exit,
failure or Ctrl-C. Exit codes: the command's own; 75 when the resource never became free in time.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.request
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hooks"))
import server_auth  # noqa: E402  adds this device's token to memory-server requests

SERVER = server_auth.SERVER          # LESSONS_SERVER; the token for it is added by server_auth
EX_TEMPFAIL = 75


def call(path: str, body: dict | None = None) -> dict | list:
    req = urllib.request.Request(SERVER + path, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"}, method="POST" if body is not None else "GET")
    return json.loads(urllib.request.urlopen(req, timeout=10).read().decode())


def show(r: dict) -> str:
    rows = [f"{r['resource']}: {r['used']}/{r['capacity']} in use"]
    rows += [f"  held by {h['session']} x{h['units']} for {h['held_min']} min: {h.get('purpose') or '-'}" for h in r["holders"]]
    rows += [f"  waiting #{i + 1}: {q['session']} x{q['units']}: {q.get('purpose') or '-'}" for i, q in enumerate(r["queue"])]
    return "\n".join(rows)


def acquire(a) -> dict:
    return call("/resource/acquire", {"session_id": a.session, "resource": a.resource, "units": a.units,
                                      "purpose": a.purpose, "ttl_s": a.ttl * 60})


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["status", "acquire", "release", "run"])
    ap.add_argument("resource", nargs="?", default="")
    ap.add_argument("--session", default=f"cli-{os.getpid():06d}", help="your Claude session id (a CLI id otherwise)")
    ap.add_argument("--purpose", default="")
    ap.add_argument("--units", type=int, default=1)
    ap.add_argument("--ttl", type=float, default=60, help="minutes a hold lasts without renewal")
    ap.add_argument("--wait", type=float, default=1800, help="run: seconds to wait in the queue")
    argv = sys.argv[1:]
    command = argv[argv.index("--") + 1:] if "--" in argv else []     # everything after -- is the job, untouched
    a = ap.parse_args(argv[:argv.index("--")] if "--" in argv else argv)

    if a.cmd == "status":
        rows = call("/resource/status" + (f"?resource={a.resource}" if a.resource else ""))
        print("\n".join(show(r) for r in rows) or "nothing declared or in use")
        return 0
    if a.cmd == "release":
        print(call("/resource/release", {"session_id": a.session, "resource": a.resource or None}))
        return 0
    if not a.resource:
        ap.error("a resource name is required")
    if a.cmd == "acquire":
        r = acquire(a)
        print(("GRANTED" if r["granted"] else f"WAIT (#{r.get('position')})") + "\n" + show(r))
        return 0 if r["granted"] else EX_TEMPFAIL

    if not command:
        ap.error("run needs a command after --")
    deadline, last = time.time() + a.wait, None
    while True:
        try:
            r = acquire(a)
        except Exception as e:  # noqa: BLE001  the server restarting (a deploy) must not drop this place in line
            if time.time() >= deadline:
                print(f"resource: memory server not answering: {e}", file=sys.stderr)
                return EX_TEMPFAIL
            time.sleep(5)
            continue
        if r.get("error"):
            print(f"resource: {r['error']}", file=sys.stderr)
            return 2
        if r["granted"]:
            break
        if time.time() >= deadline:
            print(f"resource: {a.resource} still busy after {a.wait:.0f}s\n{show(r)}", file=sys.stderr)
            call("/resource/release", {"session_id": a.session, "resource": a.resource})
            return EX_TEMPFAIL
        if r.get("position") != last:
            print(f"resource: waiting for {a.resource}, #{r.get('position')} in queue\n{show(r)}", file=sys.stderr)
            last = r.get("position")
        time.sleep(15)

    stop = threading.Event()

    def renew():                                  # keep the hold alive for as long as the command runs
        while not stop.wait(max(30.0, a.ttl * 60 / 3)):
            try:
                acquire(a)
            except Exception:  # noqa: BLE001
                pass

    threading.Thread(target=renew, daemon=True).start()
    print(f"resource: {a.resource} granted to {a.session}, running: {' '.join(command)}", file=sys.stderr)
    proc = None
    try:
        proc = subprocess.Popen(command)
        signal.signal(signal.SIGTERM, lambda *_: proc.terminate())
        return proc.wait()
    except FileNotFoundError as e:
        print(f"resource: cannot start {command[0]}: {e}", file=sys.stderr)
        return 127
    except KeyboardInterrupt:
        if proc:
            proc.terminate()
            return proc.wait()
        return 130
    finally:
        stop.set()
        try:
            call("/resource/release", {"session_id": a.session, "resource": a.resource})
        except Exception:  # noqa: BLE001
            print("resource: release failed; the hold will expire on its own", file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
