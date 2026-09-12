#!/usr/bin/env python3
"""Device tokens for the memory server's LAN port (see auth.py). Run on the Mac that hosts the server.

    python3 tools/tokens.py create --name macbook-air --write-to /path/on/this/mac/token   # writes it, prints nothing secret
    python3 tools/tokens.py create --name windows-pc     # prints the token ONCE, for you to copy to that device by hand
    python3 tools/tokens.py list
    python3 tools/tokens.py revoke --name windows-pc

Tokens are 256-bit random (secrets.token_urlsafe(32)); only their SHA-256 is stored, in secrets/tokens.json
(chmod 600, gitignored, mounted read-only into the server, which re-reads it when it changes). On the device, put the
token in ~/.claude/lessons-mem0/.server_token (chmod 600) and set LESSONS_SERVER=http://<this-mac>:8766.
Never paste a token into a chat.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import secrets
import sys

FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "secrets", "tokens.json")


def load() -> dict:
    try:
        with open(FILE) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"devices": []}


def save(d: dict) -> None:
    os.makedirs(os.path.dirname(FILE), exist_ok=True)
    tmp = FILE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(d, fh, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, FILE)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["create", "list", "revoke"])
    ap.add_argument("--name")
    ap.add_argument("--write-to", help="create: write the token to this file (chmod 600) instead of printing it")
    a = ap.parse_args()
    d = load()
    if a.cmd == "list":
        for x in d["devices"]:
            print(f"{x['name']:20} created {x['created'][:10]}  {'REVOKED' if x.get('revoked') else 'active'}  sha256 {x['sha256'][:8]}…")
        return 0
    if not a.name or not all(c.isalnum() or c in "-_." for c in a.name):
        ap.error("--name is required: letters, digits, - _ .")
    if a.cmd == "revoke":
        hit = [x for x in d["devices"] if x["name"] == a.name and not x.get("revoked")]
        for x in hit:
            x["revoked"] = dt.datetime.now().isoformat(timespec="seconds")
        save(d)
        print(f"revoked {len(hit)} token(s) for {a.name}")
        return 0 if hit else 1
    if any(x["name"] == a.name and not x.get("revoked") for x in d["devices"]):
        ap.error(f"{a.name} already has an active token; revoke it first")
    token = secrets.token_urlsafe(32)
    d["devices"].append({"name": a.name, "sha256": hashlib.sha256(token.encode()).hexdigest(),
                         "created": dt.datetime.now().isoformat(timespec="seconds")})
    save(d)
    if a.write_to:
        path = os.path.expanduser(a.write_to)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(token + "\n")
        print(f"created a token for {a.name}, written to {path} (not shown)")
    else:
        print(f"token for {a.name} (shown once; copy it to that device's ~/.claude/lessons-mem0/.server_token):", file=sys.stderr)
        print(token)
    return 0


if __name__ == "__main__":
    sys.exit(main())
