#!/usr/bin/env python3
"""Answer "what is the memory system actually doing" from its own logs.

Reads logs/events.jsonl (server: routes, tools, selector, cosine) and logs/hooks.jsonl (host: every hook
decision, including the ones that never reach the server).

    python3 events.py                     # summary of the last 24h
    python3 events.py --since 2h
    python3 events.py --session 58fae4c7  # everything one chat did
    python3 events.py --errors            # only failures
    python3 events.py --tail 30           # raw recent events, both files merged
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import glob
import json
import os
import statistics

LOGS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")


def load(pattern: str, since: dt.datetime) -> list[dict]:
    out = []
    for f in sorted(glob.glob(os.path.join(LOGS, pattern)), reverse=True):   # rotated .N files first
        for ln in open(f, errors="replace"):
            try:
                d = json.loads(ln)
                t = dt.datetime.fromisoformat(d["ts"])
            except Exception:
                continue
            if t >= since:
                d["_t"] = t
                out.append(d)
    out.sort(key=lambda d: d["_t"])
    return out


def parse_since(s: str) -> dt.datetime:
    n, unit = int(s[:-1]), s[-1]
    delta = {"m": dt.timedelta(minutes=n), "h": dt.timedelta(hours=n), "d": dt.timedelta(days=n)}[unit]
    return dt.datetime.now(dt.timezone.utc) - delta


def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p * (len(xs) - 1))))] if xs else 0


def line(d: dict) -> str:
    src = d.get("event") or f"hook.{d.get('hook')}"
    skip = {"ts", "_t", "event", "hook", "cwd"} | {k for k in d if k.endswith("_sha1")}
    rest = {k: v for k, v in d.items() if k not in skip}
    return f"{d['_t'].strftime('%m-%d %H:%M:%S')}  {src:26} {json.dumps(rest, default=str)[:260]}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="24h")
    ap.add_argument("--session")
    ap.add_argument("--errors", action="store_true")
    ap.add_argument("--tail", type=int)
    a = ap.parse_args()

    since = parse_since(a.since)
    ev, hk = load("events.jsonl*", since), load("hooks.jsonl*", since)

    if a.session:
        ev = [e for e in ev if (e.get("session") or "").startswith(a.session)]
        hk = [h for h in hk if (h.get("session") or "").startswith(a.session)]
    if a.errors:
        both = [d for d in ev + hk if d.get("ok") is False or d.get("error") or any(k.endswith("_error") for k in d)]
        for d in sorted(both, key=lambda d: d["_t"]):
            print(line(d))
        print(f"\n{len(both)} failure events since {since:%Y-%m-%d %H:%M}Z")
        return 0
    if a.tail or a.session:
        merged = sorted(ev + hk, key=lambda d: d["_t"])
        for d in merged[-(a.tail or len(merged)):]:
            print(line(d))
        return 0

    print(f"window: since {since:%Y-%m-%d %H:%M}Z | server events {len(ev)} | hook runs {len(hk)}\n")

    # --- sessions
    sessions = {h["session"] for h in hk if h.get("session")}
    starts = [h for h in hk if h["hook"] == "session_start"]
    print(f"SESSIONS  {len(sessions)} seen, {len(starts)} session starts")
    if starts:
        toks = [h.get("context_tok_est") or 0 for h in starts]
        by_scope = collections.defaultdict(list)
        for h in starts:
            by_scope[h.get("scope")].append(h.get("context_tok_est") or 0)
        print(f"  injected at start: median ~{int(statistics.median(toks))} tok")
        for sc, v in sorted(by_scope.items()):
            print(f"    {sc:34} {len(v):3} starts  ~{int(statistics.median(v))} tok")
        fails = [h for h in starts if h.get("context_error")]
        if fails:
            print(f"  !! {len(fails)} starts could not reach the server: {fails[-1].get('context_error')}")

    # --- prompt hook
    up = [h for h in hk if h["hook"] == "user_prompt"]
    if up:
        dec = collections.Counter(h.get("decision") for h in up)
        called = [h for h in up if h.get("decision") == "called_prompt"]
        printed = [h for h in called if (h.get("printed_chars") or 0) > 0]
        deduped = sum(len(h.get("ids_deduped") or []) for h in called)
        print(f"\nPROMPT HOOK  {len(up)} prompts: {dict(dec)}")
        print(f"  reached server {len(called)} | injected something {len(printed)} | ids suppressed as already seen {deduped}")
        mt = collections.Counter(h.get("machine_tag") for h in up if h.get("decision") == "skipped_machine")
        if mt:
            print(f"  machine turns skipped by tag: {dict(mt)}")

    # --- recall, the core question
    rec = [e for e in ev if e["event"] == "tool.lessons_recall"]
    grd = [e for e in ev if e["event"] == "http.prompt"]
    for label, rows in (("RECALL (lessons_recall tool)", rec), ("GUARDRAIL (/prompt)", grd)):
        if not rows:
            print(f"\n{label}  none")
            continue
        path = collections.Counter(e.get("path") or "no-text" for e in rows)
        why = collections.Counter(e.get("reason") for e in rows if e.get("path") == "cosine")
        empty = sum(1 for e in rows if (e.get("n") or 0) == 0)
        print(f"\n{label}  {len(rows)} calls | path {dict(path)} | returned nothing {empty}")
        if why:
            print(f"  why cosine: {dict(why)}")
        xs = [e["id"] if False else None for e in rows]
        cross = sum(1 for e in rows if e.get("cross_scope"))
        if cross:
            print(f"  served a memory from outside the session's scope: {cross}")
        ms = [e["ms"] for e in rows if e.get("ms") is not None]
        print(f"  latency ms: p50 {pct(ms, .5):.0f}  p95 {pct(ms, .95):.0f}  max {max(ms):.0f}")

    sel = [e for e in ev if e["event"] == "selector.call"]
    if sel:
        ok = [e for e in sel if e.get("ok")]
        bad = [e for e in sel if not e.get("ok")]
        ms = [e["ms"] for e in ok]
        print(f"\nSELECTOR MODEL  {len(sel)} calls, {len(bad)} failed | p50 {pct(ms, .5):.0f}ms p95 {pct(ms, .95):.0f}ms"
              + (f" | models {dict(collections.Counter(e.get('model') for e in ok))}" if ok else ""))
        cold = [e for e in ok if e["ms"] > 5000]
        if cold:
            print(f"  cold prefills (>5s): {len(cold)}")
        if bad:
            print(f"  last failure: {bad[-1].get('error', '')[:160]}")
    builds = [e for e in ev if e["event"] == "selector.index_build"]
    if builds:
        print(f"  index builds: {len(builds)}, last {builds[-1].get('records')} records ~{builds[-1].get('tok_est')} tok")

    # --- writes and evolution
    writes = [e for e in ev if e["event"] in ("tool.lesson_record", "tool.note_record", "http.note")]
    if writes:
        w = collections.Counter((e["event"], "written" if e.get("written") else (e.get("reason") or "?")) for e in writes)
        print("\nWRITES  " + ", ".join(f"{k[0].split('.')[-1]}:{k[1]} {v}" for k, v in sorted(w.items())))
    fb = [e for e in ev if e["event"] == "tool.lesson_feedback"]
    sup = [e for e in ev if e["event"] == "tool.lesson_supersede"]
    print(f"\nEVOLUTION  feedback {len(fb)} {dict(collections.Counter(e.get('outcome') for e in fb))}"
          f" | supersede {len(sup)} | retired by feedback {sum(1 for e in fb if e.get('retired'))}")
    if rec and not fb:
        print(f"  !! {len(rec)} recalls and zero feedback: confidence cannot move")

    # --- other hooks
    sc = [h for h in hk if h["hook"] == "stop_check"]
    if sc:
        blocked = [h for h in sc if h.get("decision") == "blocked"]
        print(f"\nSTOP HOOK  {len(sc)} runs, blocked {len(blocked)}")
        for h in blocked[-3:]:
            print(f"  blocked ({h.get('done_match')!r}, no evidence word) ...{(h.get('report_tail') or '')[-110:]}")
    ho = [h for h in hk if h["hook"] == "write_handoff"]
    if ho:
        print(f"\nHANDOFF  {len(ho)} runs: {dict(collections.Counter(h.get('decision') for h in ho))}")

    other = collections.Counter(e["event"] for e in ev if e["event"].startswith("tool.")
                                and e["event"] not in ("tool.lessons_recall", "tool.lesson_record", "tool.note_record",
                                                       "tool.lesson_feedback", "tool.lesson_supersede"))
    if other:
        print(f"\nOTHER TOOLS  {dict(other)}")
    errs = [d for d in ev + hk if d.get("ok") is False or d.get("error") or any(k.endswith("_error") for k in d)]
    print(f"\nFAILURES  {len(errs)}" + ("   (run with --errors)" if errs else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
