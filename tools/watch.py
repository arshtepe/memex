#!/usr/bin/env python3
"""Live view of the memory system: one line per real selection, and every sign of trouble.

Tails logs/events.jsonl and logs/hooks.jsonl from their current end. Lines start with a tag:
  SEL    a prompt or recall the selector served (session, ms, ids, prompt)
  WRITE  a memory written, or feedback given
  BLOCK  the Stop hook blocked a report
  ISSUE  anything wrong: selector down, fallback used, near-timeout, invented ids, hook errors

    python3 watch.py [--exclude 1a2b3c4d,LOGTEST] [--slow-ms 2500]
"""
from __future__ import annotations

import argparse
import json
import os
import time

LOGS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")


def follow(paths):
    fhs = {}
    for p in paths:
        while not os.path.exists(p):
            time.sleep(1)
        fh = open(p, errors="replace")
        fh.seek(0, 2)
        fhs[p] = (fh, os.stat(p).st_ino)
    while True:
        got = False
        for p, (fh, ino) in list(fhs.items()):
            line = fh.readline()
            if line:
                got = True
                yield p, line
                continue
            try:                                   # rotated underneath us: reopen from the start
                if os.stat(p).st_ino != ino:
                    fh.close()
                    nf = open(p, errors="replace")
                    fhs[p] = (nf, os.stat(p).st_ino)
            except FileNotFoundError:
                pass
        if not got:
            time.sleep(0.5)


def out(tag: str, msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {tag:5} {msg}", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--exclude", default=",".join(filter(None, [os.environ.get("LESSONS_EXCLUDE_SESSIONS", ""),
                                                                "LOGTEST,TST,GUARD-,TESTSESS,WINSESS,PYPROBE"])))
    ap.add_argument("--slow-ms", type=int, default=10000)
    a = ap.parse_args()
    excl = tuple(x for x in a.exclude.split(",") if x)

    for path, raw in follow([os.path.join(LOGS, "events.jsonl"), os.path.join(LOGS, "hooks.jsonl")]):
        try:
            d = json.loads(raw)
        except Exception:
            continue
        sess = (d.get("session") or "")
        if sess.startswith(excl):
            continue
        s8 = sess[:8] or "-"

        if path.endswith("hooks.jsonl"):
            errs = {k: v for k, v in d.items() if k.endswith("error")}
            if errs:
                out("ISSUE", f"hook {d.get('hook')} sess={s8} {json.dumps(errs)[:220]}")
            elif d.get("hook") == "stop_check" and d.get("decision") == "blocked":
                out("BLOCK", f"sess={s8} matched {d.get('done_match')!r}, no evidence word | ...{(d.get('report_tail') or '')[-120:]}")
            elif d.get("hook") == "path_guard" and d.get("decision") == "denied":
                out("LOCK", f"DENIED sess={s8} {d.get('tool')} {d.get('targets')}")
            elif d.get("hook") == "write_handoff" and d.get("decision") == "write_failed":
                out("ISSUE", f"handoff write failed sess={s8}")
            continue

        ev = d.get("event", "")
        if ev == "selector.call":
            if not d.get("ok"):
                out("ISSUE", f"selector call failed ({d.get('purpose')}) {d.get('ms')}ms: {(d.get('error') or '')[:180]}")
            elif d.get("purpose") == "prompt" and (d.get("ms") or 0) > a.slow_ms:
                out("SLOW", f"selector {d.get('ms')}ms on the prompt path (limit 20000) index_age={d.get('index_age_s')}s")
            continue
        if ev == "selector.index_build" and not d.get("ok"):
            out("ISSUE", f"index build failed: {d.get('error')}")
            continue
        if ev in ("http.prompt", "tool.lessons_recall"):
            where = "prompt" if ev == "http.prompt" else "recall"
            path_ = d.get("path")
            ids = d.get("injected_ids") if ev == "http.prompt" else d.get("ids")
            text = d.get("prompt_preview") or d.get("situation_preview") or ""
            ctx = d.get("context_len")
            line = (f"{where} sess={s8} path={path_} {d.get('ms')}ms ids={ids or []}"
                    + (f" ctx={ctx}c" if ctx else "") + f" | {text[:90]!r}")
            if d.get("unknown_ids"):
                out("ISSUE", f"selector invented ids {d['unknown_ids']} | {line}")
            if path_ == "selector":
                out("SEL", line + (f" cross-scope={d['cross_scope']}" if d.get("cross_scope") else ""))
            else:
                out("ISSUE", f"{line} reason={d.get('reason')} {(d.get('selector_error') or '')[:120]}")
            continue
        if ev in ("tool.lesson_record", "tool.note_record") and d.get("written") is not None:
            if d.get("written"):
                out("WRITE", f"{ev.split('.')[-1]} {d.get('kind')} {d.get('scope')} id={d.get('id')}")
            else:
                out("WRITE", f"{ev.split('.')[-1]} NOT written: {d.get('reason')} {d.get('dup_ids') or ''}")
            continue
        if ev == "http.lock_check":
            if d.get("allowed") is False:
                denied = ", ".join(f"{x.get('type')} {x.get('path')}" for x in d.get("denied") or [])
                out("LOCK", f"stopped sess={s8} {denied}")
            continue
        if ev in ("tool.path_lock", "tool.path_unlock"):
            out("LOCK", f"{ev.split('.')[-1]} sess={s8} {json.dumps({k: d.get(k) for k in ('path', 'granted', 'exclusive', 'forced', 'released') if d.get(k) is not None})}")
            continue
        if ev == "tool.lesson_feedback":
            out("WRITE", f"feedback {d.get('outcome')} id={d.get('id')} conf {d.get('conf_before')}->{d.get('conf_after')}")
            continue
        if d.get("ok") is False or d.get("error"):
            out("ISSUE", f"{ev} {str(d.get('error'))[:200]}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        pass
