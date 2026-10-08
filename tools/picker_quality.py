#!/usr/bin/env python3
"""How well the memory-picker subagent is doing, per model, from the real runs in Claude Code transcripts.

The picker runs in sessions, not on the server, so the only record of what it picked is the subagent transcript
(~/.claude/projects/<proj>/<session>/subagents/agent-*.jsonl). For each picker run this reads the model, duration,
the tools it used, and the ids it returned, then joins the ids to the lesson_feedback the parent session later sent
for them (logs/events.jsonl, matched by session and id, after the pick). A pick that is never reported on counts
as unrated, not as bad.

    python3 tools/picker_quality.py                       # last 7 days
    python3 tools/picker_quality.py --since 2026-10-08 --exclude-session cc1cc43b

Added 2026-10-08 when the picker moved from Sonnet 5.5 to Haiku 5.5 (37/40 vs 38/40 on eval/cases.json), to watch
whether the cheaper model holds up on real prompts.
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import re
import statistics
import sys
from collections import Counter, defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PICK = re.compile(r"^\s*[-*]?\s*`?([0-9a-f]{8})`?\s*:", re.M)
GOOD = {"helped", "confirmed"}
BAD = {"contradicted", "noise"}


def ts(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def picker_runs(since: dt.datetime, exclude: list[str]):
    for f in glob.glob(os.path.expanduser("~/.claude*/projects/*/*/subagents/agent-*.jsonl")):
        if dt.datetime.fromtimestamp(os.path.getmtime(f), dt.timezone.utc) < since:
            continue
        session = f.split("/subagents/")[0].rsplit("/", 1)[1]
        if any(session.startswith(x) for x in exclude):
            continue
        model, text, t0, t1, tools, first = None, "", None, None, [], None
        try:
            lines = open(f, errors="ignore").read().splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            m = e.get("message")
            if e.get("timestamp"):
                t0 = t0 or e["timestamp"]
                t1 = e["timestamp"]
            if not isinstance(m, dict):
                continue
            c = m.get("content")
            if first is None and e.get("type") == "user":
                first = c if isinstance(c, str) else " ".join(b.get("text", "") for b in c or [] if isinstance(b, dict))
            if m.get("model"):
                model = m["model"]
            if e.get("type") == "assistant" and isinstance(c, list):
                for b in c:
                    if b.get("type") == "tool_use":
                        tools.append(b.get("name", "") + ":" + os.path.basename(str((b.get("input") or {}).get("file_path", ""))))
                    elif b.get("type") == "text" and b.get("text", "").strip():
                        text = b["text"]
        # a picker run: its prompt names the INDEX and a SITUATION, and its reply carries the proof line
        if not first or "SITUATION:" not in first or "INDEX:" not in first or not text.lstrip().startswith("INDEX:"):
            continue
        if not t0 or ts(t0) < since:
            continue
        yield {"session": session, "model": model or "?", "start": ts(t0),
               "secs": (ts(t1) - ts(t0)).total_seconds(), "tools": tools,
               "picks": PICK.findall(text), "none": bool(re.search(r"^\s*NONE\s*$", text, re.M))}


def feedback(since: dt.datetime) -> dict:
    out = defaultdict(list)          # (session12, id8) -> [(time, outcome)]
    try:
        fh = open(os.path.join(ROOT, "logs", "events.jsonl"), errors="ignore")
    except OSError:
        return out
    for line in fh:
        if '"tool.lesson_feedback"' not in line:
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not e.get("ts") or ts(e["ts"]) < since:
            continue
        out[((e.get("session") or "")[:12], (e.get("id") or "")[:8])].append((ts(e["ts"]), e.get("outcome")))
    return out


def live_ids() -> set:
    """Active memory ids by 8-char prefix, from the picker's own index file (no Qdrant key needed)."""
    try:
        return set(re.findall(r"^([0-9a-f]{8}) ", open(os.path.join(ROOT, "logs", "memory-index.md")).read(), re.M))
    except OSError:
        return set()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", help="ISO date or datetime (default: 7 days ago)")
    ap.add_argument("--exclude-session", action="append", default=[], help="session id prefix to skip (eval runs)")
    a = ap.parse_args()
    since = ts(a.since) if a.since else dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=7)
    if since.tzinfo is None:
        since = since.replace(tzinfo=dt.timezone.utc)
    runs = list(picker_runs(since, a.exclude_session))
    fb, ids = feedback(since), live_ids()
    by = defaultdict(list)
    for r in runs:
        by[r["model"]].append(r)
    if not runs:
        print(f"no picker runs since {since.isoformat()}")
        return
    print(f"memory-picker runs since {since:%Y-%m-%d %H:%M} UTC" + (f" (excluding {', '.join(a.exclude_session)})" if a.exclude_session else ""))
    for model, rs in sorted(by.items()):
        secs = sorted(r["secs"] for r in rs)
        picks = [p for r in rs for p in r["picks"]]
        rated = Counter()
        for r in rs:
            for p in r["picks"]:
                outs = [o for t, o in fb.get((r["session"][:12], p), []) if t >= r["start"]]
                rated[outs[-1] if outs else "unrated"] += 1
        n_rated = sum(v for k, v in rated.items() if k != "unrated")
        good, bad = sum(rated[k] for k in GOOD), sum(rated[k] for k in BAD)
        extra_reads = sum(1 for r in rs if sum(1 for t in r["tools"] if t.startswith("Read:")) > 1)
        invalid = sum(1 for p in picks if ids and p not in ids)
        print(f"\n{model}: {len(rs)} runs in {len({r['session'] for r in rs})} sessions")
        print(f"  time        p50 {statistics.median(secs):.1f}s  p90 {secs[int(len(secs) * 0.9) - 1 if len(secs) > 1 else 0]:.1f}s  max {secs[-1]:.1f}s")
        print(f"  picks       {len(picks)} ({len(picks) / len(rs):.1f}/run), NONE in {sum(r['none'] for r in rs)} runs, "
              f"{invalid} ids not active now, {extra_reads} runs with more than one Read")
        print(f"  rated later {n_rated} of {len(picks)} picks: helped/confirmed {good}, not_used {rated['not_used']}, "
              f"contradicted/noise {bad}" + (f"  ->  useful {good / n_rated:.0%} of rated" if n_rated else ""))


if __name__ == "__main__":
    sys.exit(main())
