#!/usr/bin/env python3
"""Zero-maintenance short-term memory: what recent Claude Code sessions in this org were doing.

Reads the transcripts Claude Code already writes (~/.claude/projects/<encoded cwd>/*.jsonl). Scans every
project directory belonging to the same org, not just the current one, because desktop sessions are
routinely opened in one folder while the work happens in another repo. No LLM, no writes.

usage: recent_sessions.py <project_dir> [hours] [org:<name>] [session_id_to_skip]
"""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import glob
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "hooks"))
try:
    from scopes import encoded_prefix, org_for
except Exception:
    def org_for(_):
        return "org:side-projects"

    def encoded_prefix(_):
        return None

project_dir = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.getcwd())
hours = float(sys.argv[2]) if len(sys.argv) > 2 else 48
org = sys.argv[3] if len(sys.argv) > 3 else org_for(project_dir)
me = sys.argv[4] if len(sys.argv) > 4 else os.environ.get("CLAUDE_SESSION_ID", "")

root = os.path.expanduser("~/.claude/projects")
cutoff = time.time() - hours * 3600
NOISE = re.compile(r"<system-reminder>.*?</system-reminder>|<local-command-[^>]*>.*?</local-command-[^>]*>|"
                   r"<command-(?:name|message|args)>.*?</command-(?:name|message|args)>|"
                   r"\[Request interrupted[^\]]*\]", re.S)


def clean(text: str, n: int = 150) -> str:
    text = NOISE.sub("", text or "")
    text = re.sub(r"\s+", " ", text).strip()
    return text[:n] + ("…" if len(text) > n else "")


# Project dirs are the cwd with "/" replaced by "-", so an org is a prefix match on that encoding.
prefix = encoded_prefix(org)
mine = project_dir.replace("/", "-")
dirs = [d for d in glob.glob(os.path.join(root, "*"))
        if os.path.isdir(d) and (os.path.basename(d) == mine or (prefix and os.path.basename(d).startswith(prefix)))]

sessions, seen_first = [], set()
for f in glob.glob(os.path.join(root, "*", "*.jsonl")):
    if os.path.dirname(f) not in dirs or os.path.getmtime(f) < cutoff:
        continue
    if me and me in os.path.basename(f):
        continue
    first, last, count, last_ts, cwd = None, None, 0, "", ""
    for line in open(f, errors="ignore"):
        try:
            m = json.loads(line)
        except Exception:
            continue
        if not cwd and m.get("cwd"):
            cwd = m["cwd"]
        if m.get("type") != "user" or m.get("isMeta"):
            continue
        c = (m.get("message") or {}).get("content")
        if isinstance(c, list):
            c = "\n".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text")
        if not isinstance(c, str):
            continue
        c = clean(c)
        if not c or c.startswith("<") or c.startswith("This session is being continued"):
            continue
        count += 1
        first = first or c
        last, last_ts = c, (m.get("timestamp") or "")[:16].replace("T", " ")
    if count and first not in seen_first:      # same first prompt = a resumed/forked copy
        seen_first.add(first)
        sessions.append((os.path.getmtime(f), last_ts, count, first, last, cwd))

if not sessions:
    sys.exit(0)
sessions.sort(reverse=True)
print(f"\n## Recent sessions in {org} (last {int(hours)}h, read from transcripts)\n")
for _, ts, count, first, last, cwd in sessions[:6]:
    where = os.path.basename(cwd) if cwd else "?"
    print(f"- {ts} UTC · {count} prompts · {where}")
    print(f"  started: {first}")
    if last and last != first:
        print(f"  last:    {last}")
