#!/usr/bin/env python3
"""Daily backup of the memory store to compressed files on the host disk, outside Docker.

The store lives in a Docker volume (qdrant_data). If Docker's disk is lost or corrupted (2026-10-13: a full C: hung
the PC's Docker engine for an hour and left its image store damaged), every memory goes with it. This takes a Qdrant
snapshot of each live collection, downloads it, gzips it into the backup folder, deletes the snapshot inside the
container again, and keeps the newest --keep days. Turned on and scheduled by tools/install_backup.py.

    python3 tools/backup.py run                      # back up now (what the daily job runs)
    python3 tools/backup.py list
    python3 tools/backup.py restore <file.snapshot.gz> --yes   # REPLACES that collection with the backup

Settings come from the environment or .env: LESSONS_BACKUP_DIR (default ~/.memex/backups), LESSONS_BACKUP_KEEP
(days, default 14), QDRANT_URL (default http://127.0.0.1:6333) and QDRANT_API_KEY. Standard library only, so the
scheduler can run it with the system Python (3.9 on macOS).
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import gzip
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKIP_PREFIXES = ("lessons_test",)          # the test suite's collections
# memex-<collection>-<YYYYmmdd-HHMMSS>-<host>.snapshot.gz: host names contain dashes, so the stamp anchors the parse
NAME = re.compile(r"^memex-(?P<collection>.+?)-(?P<stamp>\d{8}-\d{6})-(?P<host>.+)\.snapshot\.gz$")


def env(name: str, default: str = "") -> str:
    if os.environ.get(name):
        return os.environ[name]
    try:
        with open(os.path.join(ROOT, ".env")) as fh:
            for line in fh:
                if line.startswith(name + "="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return default


def backup_dir() -> str:
    return os.path.expanduser(env("LESSONS_BACKUP_DIR", "~/.memex/backups"))


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line)
    try:
        os.makedirs(os.path.join(ROOT, "logs"), exist_ok=True)
        with open(os.path.join(ROOT, "logs", "backup.log"), "a") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def request(method: str, path: str, body: bytes | None = None, headers: dict | None = None, timeout: float = 600):
    url = env("QDRANT_URL", "http://127.0.0.1:6333").rstrip("/") + path
    h = {**({"api-key": env("QDRANT_API_KEY")} if env("QDRANT_API_KEY") else {}), **(headers or {})}
    return urllib.request.urlopen(urllib.request.Request(url, data=body, method=method, headers=h), timeout=timeout)


def q(name: str) -> str:
    """A collection or snapshot name as one URL path segment."""
    return urllib.parse.quote(str(name), safe="")


def collections() -> list[str]:
    with request("GET", "/collections", timeout=30) as r:
        names = [c["name"] for c in json.load(r)["result"]["collections"]]
    return [n for n in names if not n.startswith(SKIP_PREFIXES)]


def points(collection: str) -> int:
    with request("GET", f"/collections/{q(collection)}", timeout=30) as r:
        return int(json.load(r)["result"].get("points_count") or 0)


def back_up(collection: str, folder: str) -> str:
    """Snapshot one collection into folder/memex-<collection>-<stamp>-<host>.snapshot.gz; returns the path."""
    with request("POST", f"/collections/{q(collection)}/snapshots?wait=true") as r:
        name = json.load(r)["result"]["name"]
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    out = os.path.join(folder, f"memex-{collection}-{stamp}-{socket.gethostname().split('.')[0]}.snapshot.gz")
    part = out + ".part"
    try:
        # it holds every memory: owner only, like .env, from the moment it exists
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with request("GET", f"/collections/{q(collection)}/snapshots/{q(name)}") as r, os.fdopen(fd, "wb") as raw, \
                gzip.GzipFile(fileobj=raw, mode="wb") as fh:
            shutil.copyfileobj(r, fh, 1 << 20)
        os.replace(part, out)                 # a half-written file never looks like a backup
        if os.name != "nt":
            os.chmod(out, 0o600)
    finally:
        if os.path.exists(part):
            os.remove(part)
        try:
            request("DELETE", f"/collections/{q(collection)}/snapshots/{q(name)}", timeout=60).close()
        except OSError as e:
            log(f"warning: could not delete snapshot {name} inside Qdrant: {e}")
    return out


def prune(folder: str, keep_days: int, now: float | None = None) -> list[str]:
    """Delete backups older than keep_days, but never the newest one of each collection."""
    now = now or time.time()
    files = sorted(glob.glob(os.path.join(folder, "memex-*.snapshot.gz")), key=os.path.getmtime)
    newest = {}
    for f in files:
        m = NAME.match(os.path.basename(f))
        newest[(m.group("collection"), m.group("host")) if m else f] = f
    gone = []
    for f in files:
        if f not in newest.values() and now - os.path.getmtime(f) > keep_days * 86400:
            os.remove(f)
            gone.append(f)
    return gone


def run() -> int:
    folder = backup_dir()
    os.makedirs(folder, mode=0o700, exist_ok=True)
    if os.name != "nt":
        os.chmod(folder, 0o700)               # makedirs' mode is ignored for a folder that already exists
    try:
        names = collections()
    except OSError as e:
        log(f"backup FAILED: Qdrant not reachable at {env('QDRANT_URL', 'http://127.0.0.1:6333')}: {e}")
        return 1
    failed = 0
    for c in names:
        try:
            n = points(c)
            path = back_up(c, folder)
            log(f"backup ok: {c} ({n} points) -> {path} ({os.path.getsize(path) / 1e6:.1f} MB)")
        except (OSError, ValueError, KeyError) as e:
            failed += 1
            log(f"backup FAILED: {c}: {type(e).__name__}: {e}")
    for f in prune(folder, int(env("LESSONS_BACKUP_KEEP", "14"))):
        log(f"pruned {f}")
    return 1 if failed else 0


def restore(path: str, collection: str | None, yes: bool) -> int:
    base = os.path.basename(path)
    if not collection:
        m = NAME.match(base)
        collection = m.group("collection") if m else ""
    if not collection:
        print("cannot tell the collection from the file name; pass --collection")
        return 2
    if not yes:
        print(f"This REPLACES collection '{collection}' with {path}. Run again with --yes to do it.")
        return 2
    with tempfile.TemporaryDirectory() as tmp:
        raw = os.path.join(tmp, "restore.snapshot")
        with gzip.open(path, "rb") as src, open(raw, "wb") as dst:
            shutil.copyfileobj(src, dst, 1 << 20)
        boundary = uuid.uuid4().hex
        with open(raw, "rb") as fh:
            data = fh.read()
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"snapshot\"; filename=\"restore.snapshot\"\r\n"
                f"Content-Type: application/octet-stream\r\n\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
        with request("POST", f"/collections/{q(collection)}/snapshots/upload?priority=snapshot&wait=true", body,
                     {"Content-Type": f"multipart/form-data; boundary={boundary}"}) as r:
            json.load(r)
    log(f"restored {collection} from {path}: {points(collection)} points")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("list")
    r = sub.add_parser("restore")
    r.add_argument("file")
    r.add_argument("--collection")
    r.add_argument("--yes", action="store_true")
    a = ap.parse_args()
    if a.cmd == "run":
        return run()
    if a.cmd == "list":
        for f in sorted(glob.glob(os.path.join(backup_dir(), "memex-*.snapshot.gz"))):
            print(f"{f}  {os.path.getsize(f) / 1e6:.1f} MB  {time.strftime('%Y-%m-%d %H:%M', time.localtime(os.path.getmtime(f)))}")
        return 0
    return restore(a.file, a.collection, a.yes)


if __name__ == "__main__":
    sys.exit(main())
