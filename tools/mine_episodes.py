#!/usr/bin/env python3
"""Extract correction episodes from recent Claude Code transcripts.

A correction episode is: what I said, what the user said back that reads like a correction, and how the
next turn recovered. These are where every good memory in this store came from, so they are what the
miner reads. No LLM here: this only selects and formats.

usage: mine_episodes.py [days] [--json] [--skip <session_id>] [--root <config dir>/projects ...]
"""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import glob
import json
import signal
import os
import re
import sys
import time

# `| head` closes the pipe; without this the script dies with a traceback instead of stopping.
try:
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
except (AttributeError, ValueError):
    pass

_values = {i + 1 for i, a in enumerate(sys.argv) if a in ("--root", "--skip")}
days = float(next((a for i, a in enumerate(sys.argv) if i and i not in _values and not a.startswith("-")), 7))
as_json = "--json" in sys.argv
skip = sys.argv[sys.argv.index("--skip") + 1] if "--skip" in sys.argv else ""

CORR = re.compile(
    r"told you|i told|as i said|\bagain\b|i asked|not what i asked|forgot about|wtf|crap|idiotic|dumb|"
    r"\bbro\b|you missed|why (did|didn't|do|don't|we|it) |you fixed wrong|don'?t guess|stop guessing|"
    r"check .*(docs|yourself)|are you sure|did you (check|guess)|answer (first|only|for now)|"
    r"don'?t (run|fix|change|do|touch)|but don'?t|\bwait\b|no,|nope|wrong|looks bad|overcomplic|simpler|"
    r"why so|isn'?t|shouldn'?t|should be|instead|remember|save to|never|always|don'?t need|do we need|"
    r"why do we", re.I)
NOISE = re.compile(r"<system-reminder>.*?</system-reminder>|<local-command-[^>]*>.*?</local-command-[^>]*>|"
                   r"<command-(?:name|message|args)>.*?</command-(?:name|message|args)>|"
                   r"\[Request interrupted[^\]]*\]", re.S)


def clean(t, n):
    t = NOISE.sub("", t or "")
    return (lambda s: s[:n] + ("…" if len(s) > n else ""))(re.sub(r"\s+", " ", t).strip())


# Every Claude Code config dir keeps its own transcripts: --root <dir>/projects for each one besides ~/.claude
# (a work account behind CLAUDE_CONFIG_DIR, for instance). A projects dir symlinked to another is read once.
roots = [os.path.expanduser("~/.claude/projects")] + [sys.argv[i + 1] for i, a in enumerate(sys.argv[:-1]) if a == "--root"]
roots = list(dict.fromkeys(os.path.realpath(os.path.expanduser(r)) for r in roots))
cutoff = time.time() - days * 86400
out, seen_first = [], set()
for f in sorted((g for root in roots for g in glob.glob(os.path.join(root, "*", "*.jsonl"))), key=os.path.getmtime):
    if os.path.getmtime(f) < cutoff or (skip and skip in f):
        continue
    proj = re.sub(r"^-(?:Users|home)-[^-]+-(?:Projects-)?", "", os.path.basename(os.path.dirname(f)))
    turns, entry = [], "?"
    for line in open(f, encoding="utf-8", errors="ignore"):   # Windows would read cp1252 otherwise
        try:
            m = json.loads(line)
        except Exception:
            continue
        if m.get("entrypoint") and entry == "?":
            entry = m["entrypoint"]
        if m.get("isMeta") or m.get("isCompactSummary"):
            continue
        role, c = m.get("type"), (m.get("message") or {}).get("content")
        if role not in ("user", "assistant"):
            continue
        if isinstance(c, list):
            if role == "user" and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
                continue
            text = "\n".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text")
            ntools = sum(1 for b in c if isinstance(b, dict) and b.get("type") == "tool_use")
        else:
            text, ntools = (c if isinstance(c, str) else ""), 0
        text = NOISE.sub("", text or "")
        if role == "user" and (not text.strip() or text.lstrip().startswith("<")
                               or text.startswith("This session is being continued")):
            continue
        if role == "assistant" and not text.strip() and not ntools:
            continue
        turns.append((role, text, ntools, (m.get("timestamp") or "")[:16]))
    if not turns:
        continue
    first = next((t for r, t, _, _ in turns if r == "user"), "")[:80]
    if first in seen_first:      # a resumed or forked copy of a session already read
        continue
    seen_first.add(first)
    for i, (r, t, n, ts) in enumerate(turns):
        if r != "user" or not CORR.search(t) or len(t.strip()) < 12:
            continue
        prev, tools = "", 0
        for j in range(i - 1, max(-1, i - 8), -1):
            if turns[j][0] == "assistant":
                tools += turns[j][2]
                prev = prev or turns[j][1]
            if turns[j][0] == "user":
                break
        nxt = ""
        for j in range(i + 1, min(len(turns), i + 8)):
            if turns[j][0] == "assistant" and turns[j][1]:
                nxt = turns[j][1]
                break
            if turns[j][0] == "user":
                break
        out.append({"when": ts, "client": entry, "project": proj, "tools_before": tools,
                    "claude_said": clean(prev, 300), "user_said": clean(t, 350), "recovered": clean(nxt, 250)})

if as_json:
    print(json.dumps(out, indent=1))
else:
    print(f"{len(out)} correction episodes over {days:g} days\n")
    for e in out:
        print(f"[{e['when']}] {e['client']} · {e['project']} · {e['tools_before']} tools")
        print(f"   CLAUDE: {e['claude_said']}")
        print(f"   USER:   {e['user_said']}")
        print(f"   NEXT:   {e['recovered']}\n")
