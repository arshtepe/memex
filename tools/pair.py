#!/usr/bin/env python3
"""Pair this memory server with another one so they sync (see docs/two-servers.md). Run on the machine, talks to its own server.

On the machine that already has memories (e.g. the Mac):
    python3 tools/pair.py code                                  # shows a 7-character code, valid 60 seconds, one use
On the other machine (e.g. the PC), within those 60 seconds:
    python3 tools/pair.py connect https://<first machine's IP>:8767 --code <code>

That is all: both servers now trust each other's key and sync. Nothing is copied between the machines but the code.
Other commands: status (peers and last sync), now (sync immediately), remove <peer>.

The code is shown to a person and typed once, so it is fine for it to appear in a chat; it dies after one use or
60 seconds, and five wrong codes lock pairing for 10 minutes. No key or token is ever printed.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hooks"))
import server_auth  # noqa: E402  this machine's token (~/.memex/token), which its own server requires

LOCAL = os.environ.get("LESSONS_LOCAL_SERVER", "http://127.0.0.1:8765")
SYNC_PORT = int(os.environ.get("LESSONS_SYNC_PORT", "8767"))


def local(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(LOCAL + path, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json",
                                          **({"Authorization": "Bearer " + server_auth.TOKEN} if server_auth.TOKEN else {})},
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode() or "{}")
        except ValueError:
            return e.code, {"error": f"HTTP {e.code}"}
    except urllib.error.URLError as e:
        sys.exit(f"cannot reach the memory server on this machine ({LOCAL}): {e.reason}. Is it running? docker compose up -d")


def my_address_towards(host: str) -> str:
    """The local IP this machine uses to reach `host` (no packet is sent)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, 9))
        return s.getsockname()[0]
    finally:
        s.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("code", help="show the pairing code for the other machine")
    c = sub.add_parser("connect", help="pair with the machine showing the code")
    c.add_argument("url", help=f"https://<that machine's IP>:{SYNC_PORT}")
    c.add_argument("--code", required=True)
    c.add_argument("--my-url", help=f"how that machine reaches this one (default: https://<this machine's IP>:{SYNC_PORT})")
    sub.add_parser("status", help="peers and how the last sync went")
    sub.add_parser("now", help="sync with every peer now")
    r = sub.add_parser("remove", help="stop syncing with a peer and forget its key")
    r.add_argument("name")
    a = ap.parse_args()

    if a.cmd == "code":
        code, body = local("GET", "/sync/code")
        if code != 200:
            print(body.get("error") or body)
            return 1
        print(f"Pairing code: {body['code']}   (valid {body['expires_in_s']}s, one use, this server is '{body['node']}')")
        print(f"On the other machine run:  python3 tools/pair.py connect https://{my_ip_hint()}:{SYNC_PORT} --code '{body['code']}'")
        return 0

    if a.cmd == "connect":
        u = urlparse(a.url if "://" in a.url else f"https://{a.url}")
        url = f"https://{u.hostname}:{u.port or SYNC_PORT}"
        my_url = a.my_url or f"https://{my_address_towards(u.hostname)}:{SYNC_PORT}"
        code, body = local("POST", "/sync/connect", {"url": url, "my_url": my_url, "code": a.code})
        if code != 200:
            print(f"not paired: {body.get('error') or body}")
            return 1
        print(f"paired with '{body['peer']}' at {body['url']}; it reaches this machine at {my_url}")
        time.sleep(1)
        local("POST", "/sync/now", {})
        return print_status()

    if a.cmd == "status":
        return print_status()
    if a.cmd == "now":
        local("POST", "/sync/now", {})
        return print_status()
    if a.cmd == "remove":
        _, body = local("POST", "/sync/peers/remove", {"name": a.name})
        print("removed" if body.get("removed") else f"no peer named {a.name}")
        return 0
    return 2


def my_ip_hint() -> str:
    try:
        return my_address_towards("192.168.0.1")
    except OSError:
        return "<this machine's IP>"


def print_status() -> int:
    code, st = local("GET", "/sync/status")
    if code != 200:
        print(st)
        return 1
    print(f"this server: '{st['node']}', {st['ops']} operations{', PAUSED' if st.get('paused') else ''}")
    if not st["peers"]:
        print("no peers yet: run `pair.py code` here and `pair.py connect` on the other machine")
    for p in st["peers"]:
        when = time.strftime("%H:%M:%S", time.localtime(p["ok_at"])) if p.get("ok_at") else "never"
        line = f"  peer '{p['name']}' {p['url']}: last good sync {when}, pulled {p.get('pulled', 0)}, pushed {p.get('pushed', 0)}"
        if p.get("error"):
            line += f"; last error: {p['error']}"
            if p.get("fails"):
                wait = max(0, int((p.get("retry_at") or 0) - time.time()))
                line += f" ({p['fails']} failures in a row, next try in {wait}s; `pair.py now` tries at once)"
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
