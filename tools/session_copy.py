#!/usr/bin/env python3
"""Copy this Mac's Claude Code CLI sessions into the Claude desktop app on another Mac, so they show up in its Code tab.

    python3 tools/session_copy.py push art@arts-macbook-pro.local --dry-run   # what it would copy
    python3 tools/session_copy.py push art@arts-macbook-pro.local             # copy what changed since the last push
    python3 tools/session_copy.py push art@arts-macbook-pro.local --all       # look at every CLI session again

What it copies, for each CLI session (a top-level transcript in ~/.claude/projects whose lines carry
"entrypoint":"cli"): the transcript, its side folder (subagents, tool-results), its scratchpad folder under
/private/tmp/claude-<uid>/, and a session entry in the app's list
(~/Library/Application Support/Claude/claude-code-sessions/<account>/<org>/local_<uuid>.json).

The other Mac may have another user name, so every path under this home is rewritten to the other home, in file
contents and in the encoded folder names (/Users/artem -> /Users/art, -Users-artem -> -Users-art). Scratchpads are
copied as they are (they hold cloned repos and work files, not transcripts).

It never loses what happened on the other Mac. A transcript there that is unchanged or a prefix of this Mac's
(rewritten) version is replaced by the longer one; one that differs otherwise was continued there and is left alone
and reported as a conflict. Scratchpads use rsync --update with no delete. A session that already has an app entry
there gets no second one, and existing entries are never edited.

It refuses when the CLI account here is not the account the app there is signed in to: the app lists sessions per
account, and continuing a session there would run on that account. Folders the sessions ran in are created there
(empty) so the app can open them; projects themselves are not copied.

State (last push per host) is kept in ~/.memex/state/session-copy-<host>.json. Standard library only (Python 3.9).
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime

HOME = os.path.expanduser("~")
PROJECTS = os.path.join(HOME, ".claude", "projects")
CLI_CONFIG = os.path.join(HOME, ".claude-truthsystems", ".claude.json")   # the zsh `claude` alias's config dir
STATE_DIR = os.path.join(HOME, ".memex", "state")
APP_SESSIONS = "Library/Application Support/Claude/claude-code-sessions"  # relative to the other Mac's home
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
MARGIN_S = 300          # also look at sessions touched shortly before the last push
TEXT_EXT = (".jsonl", ".json", ".md", ".txt", ".log")


def encode(path: str) -> str:
    """Claude Code's folder name for a cwd: every character that is not a letter or digit becomes '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def rewriter(src_home: str, dst_home: str):
    # Only a home followed by a path or quoting character, so prose like "/Users/artem;" stays as written. The first
    # copy (2026-11-13) used exactly these rules; changing them makes those transcripts look like conflicts.
    plain = re.compile(re.escape(src_home) + r"(?=[/\"\\\s'`)\]]|$)")
    enc = re.compile(re.escape(encode(src_home)) + r"(?=[-/\"\\\s'`)\]]|$)")
    dst_enc = encode(dst_home)
    return lambda s: enc.sub(lambda _: dst_enc, plain.sub(lambda _: dst_home, s))


def is_cli(path: str, max_lines: int = 200) -> bool:
    with open(path, errors="replace") as fh:
        for i, line in enumerate(fh):
            if '"entrypoint":"cli"' in line or '"entrypoint": "cli"' in line:
                return True
            if '"entrypoint":' in line or i >= max_lines:
                return False
    return False


def newest_mtime(transcript: str) -> float:
    t = os.path.getmtime(transcript)
    side = transcript[:-len(".jsonl")]
    for d, _, fs in os.walk(side):
        for f in fs:
            p = os.path.join(d, f)
            if not os.path.islink(p):
                t = max(t, os.path.getmtime(p))
    return t


def summarize(path: str) -> dict:
    """cwd, first/last timestamps, title, model and prompt count of a transcript."""
    out = {"cwd": None, "first": None, "last": None, "title": None, "model": None, "prompts": 0, "first_prompt": None}
    with open(path, errors="replace") as fh:
        for line in fh:
            try:
                o = json.loads(line)
            except ValueError:
                continue
            out["cwd"] = out["cwd"] or o.get("cwd")
            if o.get("timestamp"):
                out["first"] = out["first"] or o["timestamp"]
                out["last"] = o["timestamp"]
            if o.get("type") in ("ai-title", "summary") and (o.get("aiTitle") or o.get("summary")):
                out["title"] = o.get("aiTitle") or o.get("summary")
            m = o.get("message") or {}
            if o.get("type") == "assistant" and m.get("model"):
                out["model"] = m["model"]
            if o.get("type") == "user" and not o.get("isMeta") and not o.get("isSidechain"):
                c = m.get("content")
                if isinstance(c, list):
                    c = next((x.get("text") for x in c if isinstance(x, dict) and x.get("type") == "text"), None)
                if isinstance(c, str) and c.strip() and not c.lstrip().startswith("<"):
                    out["prompts"] += 1
                    out["first_prompt"] = out["first_prompt"] or c
    return out


def ms(ts: str | None) -> int:
    return int(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() * 1000) if ts else 0


def app_entry(sid: str, info: dict, cwd: str) -> dict:
    title = info["title"] or (info["first_prompt"] or "CLI session").strip().splitlines()[0]
    lid = "local_" + str(uuid.uuid4())
    return {"sessionId": lid, "cliSessionId": sid, "cwd": cwd, "originCwd": cwd, "createdAt": ms(info["first"]),
            "lastActivityAt": ms(info["last"]), "lastFocusedAt": ms(info["last"]), "model": info["model"] or "claude-opus-5-5",
            "effort": "high", "isArchived": False, "title": title[:80], "titleSource": "auto", "permissionMode": "default",
            "completedTurns": info["prompts"], "lastAssistantCliSessionId": sid}


def decide(new: bytes, remote: dict | None) -> str:
    """copy, same or conflict, for one file given the other Mac's {size, sha} of it (None: not there)."""
    if remote is None:
        return "copy"
    if remote["size"] == len(new) and remote["sha"] == hashlib.sha256(new).hexdigest():
        return "same"
    if remote["size"] < len(new) and remote["sha"] == hashlib.sha256(new[:remote["size"]]).hexdigest():
        return "copy"
    return "conflict"


PROBE = r'''
import hashlib, json, os, glob
want = json.loads(%r)
home = os.path.expanduser("~")
acct = (json.load(open(os.path.join(home, ".claude.json"))).get("oauthAccount") or {})
a, o = acct.get("accountUuid"), acct.get("organizationUuid")
entries = set()
for f in glob.glob(os.path.join(home, %r, str(a), str(o), "local_*.json")):
    try:
        entries.add(json.load(open(f)).get("cliSessionId"))
    except Exception:
        pass
files = {}
for rel in want:
    p = os.path.join(home, rel)
    if os.path.isfile(p):
        files[rel] = {"size": os.path.getsize(p), "sha": hashlib.sha256(open(p, "rb").read()).hexdigest()}
print(json.dumps({"home": home, "uid": os.getuid(), "account": a, "org": o, "entries": sorted(x for x in entries if x),
                  "files": files}))
'''


def ssh_python(host: str, code: str) -> dict:
    r = subprocess.run(SSH + [host, "python3", "-"], input=code, capture_output=True, text=True, timeout=600)
    if r.returncode:
        sys.exit(f"ssh {host} failed: {r.stderr.strip()[-400:]}")
    return json.loads(r.stdout.strip().splitlines()[-1])


def local_cli_account() -> str | None:
    try:
        return (json.load(open(CLI_CONFIG)).get("oauthAccount") or {}).get("accountUuid")
    except (OSError, ValueError):
        return None


def candidates(since: float) -> list[str]:
    out = []
    for f in sorted(glob.glob(os.path.join(PROJECTS, "*", "*.jsonl"))):
        if newest_mtime(f) >= since and is_cli(f):
            out.append(f)
    return out


def session_files(transcript: str) -> list[str]:
    side = transcript[:-len(".jsonl")]
    files = [transcript]
    for d, _, fs in os.walk(side):
        files += [os.path.join(d, f) for f in fs if not os.path.islink(os.path.join(d, f))]
    return files


def push(host: str, dry: bool, all_: bool, force: bool) -> int:
    state_file = os.path.join(STATE_DIR, "session-copy-" + re.sub(r"[^A-Za-z0-9.-]", "_", host) + ".json")
    try:
        last = json.load(open(state_file)).get("last_push", 0)
    except (OSError, ValueError):
        last = 0
    started = time.time()
    since = 0 if all_ else max(0, last - MARGIN_S)
    todo = candidates(since)
    first = ssh_python(host, PROBE % (json.dumps([]), APP_SESSIONS))
    mine = local_cli_account()
    if mine != first["account"] and not force:
        sys.exit(f"refusing: the CLI account here ({str(mine)[:8]}) is not the account the app on {host} is signed in "
                 f"to ({str(first['account'])[:8]}); --force copies anyway")
    rw = rewriter(HOME, first["home"])
    files = {t: [(f, rw(os.path.relpath(f, HOME))) for f in session_files(t)] for t in todo}
    remote = ssh_python(host, PROBE % (json.dumps([rel for fs in files.values() for _, rel in fs]), APP_SESSIONS))
    have = set(remote["entries"])
    stage = tempfile.mkdtemp(prefix="session-copy-")
    counts = {"new": 0, "updated": 0, "unchanged": 0, "conflict": 0, "files": 0, "entries": 0}
    cwds, scratch = set(), []

    def content(f: str) -> bytes:
        data = open(f, "rb").read()
        if f.endswith(TEXT_EXT):
            data = rw(data.decode("utf-8", "surrogateescape")).encode("utf-8", "surrogateescape")
        return data

    try:
        for t in todo:
            sid = os.path.basename(t)[:-len(".jsonl")]
            main_rel = files[t][0][1]
            main = content(t)
            if decide(main, remote["files"].get(main_rel)) == "conflict":
                counts["conflict"] += 1
                print(f"conflict, left alone (continued on {host}?): {sid}")
                continue
            copied = 0
            for f, rel in files[t]:
                data = main if f == t else content(f)
                if decide(data, remote["files"].get(rel)) != "copy":
                    continue
                p = os.path.join(stage, rel)
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p, "wb") as fh:
                    fh.write(data)
                copied += 1
            counts["files"] += copied
            counts["unchanged" if not copied and sid in have else "new" if sid not in have else "updated"] += 1
            info = summarize(t)
            cwd = rw(info["cwd"] or HOME)
            if cwd.startswith(first["home"]):
                cwds.add(cwd)
            if sid not in have:
                e = app_entry(sid, info, cwd)
                p = os.path.join(stage, APP_SESSIONS, first["account"], first["org"], e["sessionId"] + ".json")
                os.makedirs(os.path.dirname(p), exist_ok=True)
                json.dump(e, open(p, "w"))
                os.chmod(p, 0o600)
                counts["entries"] += 1
            enc = os.path.basename(os.path.dirname(t))
            for sp in glob.glob(f"/private/tmp/claude-{os.getuid()}/{glob.escape(enc)}/{sid}"):
                scratch.append((sp, f"/private/tmp/claude-{remote['uid']}/{rw(enc)}/{sid}"))
        print(f"{len(todo)} CLI sessions looked at: {counts['new']} new, {counts['updated']} updated, "
              f"{counts['unchanged']} unchanged, {counts['conflict']} conflicts; {counts['files']} files, "
              f"{counts['entries']} app entries, {len(scratch)} scratchpads, folders {sorted(cwds)}")
        if dry:
            print("dry run: nothing copied")
            return 0
        if counts["files"] or counts["entries"]:
            tar = subprocess.Popen(["tar", "cf", "-", "-C", stage, "."], stdout=subprocess.PIPE)
            r = subprocess.run(SSH + [host, "tar xf - -C ~"], stdin=tar.stdout, capture_output=True, text=True)
            tar.wait()
            if r.returncode or tar.returncode:
                sys.exit(f"copy failed: {r.stderr.strip()[-400:]}")
        for d in sorted(cwds):
            subprocess.run(SSH + [host, "mkdir", "-p", d], check=True)
        bad = 0
        for src, dst in scratch:
            subprocess.run(SSH + [host, "mkdir", "-p", dst], check=True)
            r = subprocess.run(["rsync", "-a", "--update", src + "/", f"{host}:{dst}/"], capture_output=True, text=True)
            if r.returncode:
                bad += 1
                print(f"scratchpad failed: {src}: {r.stderr.strip()[-200:]}")
        os.makedirs(STATE_DIR, exist_ok=True)
        json.dump({"last_push": started, "host": host, "counts": counts}, open(state_file, "w"))
        print("done" + (f", {bad} scratchpads failed" if bad else "") + ". Restart the Claude app there to see new sessions.")
        return 1 if bad else 0
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("push", help="copy CLI sessions to the Claude app on another Mac")
    p.add_argument("host", help="ssh destination, e.g. art@arts-macbook-pro.local")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--all", action="store_true", help="look at every CLI session, not only those changed since the last push")
    p.add_argument("--force", action="store_true", help="copy even when the accounts differ")
    a = ap.parse_args()
    return push(a.host, a.dry_run, a.all, a.force)


if __name__ == "__main__":
    sys.exit(main())
