#!/usr/bin/env python3
"""Bundle the diagnostic log (logs/diag/, see diag.py and docs/diagnostics.md) into one file you can send.

    python3 tools/diag_export.py                 # last 14 days -> ./memex-diag-<date>.jsonl
    python3 tools/diag_export.py --days 3 --out /tmp/d.jsonl

Every line is checked again before it is written: a line with a field or value the allowlist does not permit
stops the export, and nothing is written. Nothing is uploaded: you read the summary, then send the file yourself.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import glob
import json
import os
import platform
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import diag  # noqa: E402


def version() -> dict:
    def git(*a):
        try:
            return subprocess.run(["git", "-C", ROOT, *a], capture_output=True, text=True, timeout=5).stdout.strip()
        except Exception:  # noqa: BLE001
            return ""
    commit = git("rev-parse", "--short=10", "HEAD")
    return {"memex_commit": commit if diag.LABEL_RE.match(commit or "-") else "",
            "memex_commit_date": git("log", "-1", "--format=%cs"),
            "os": platform.system(), "python": platform.python_version()}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--days", type=int, default=diag.KEEP_DAYS)
    ap.add_argument("--dir", default=os.environ.get("MEMEX_DIAG_DIR") or os.path.join(ROOT, "logs", "diag"))
    ap.add_argument("--out", default="")
    a = ap.parse_args(argv)
    since = (dt.date.today() - dt.timedelta(days=a.days - 1)).isoformat()
    files = sorted(p for p in glob.glob(os.path.join(a.dir, "????-??-??.*.jsonl")) if os.path.basename(p)[:10] >= since)
    if not files:
        print(f"no diagnostic log in {a.dir} for the last {a.days} days (is MEMEX_DIAG=0 set?)")
        return 1
    lines, problems = [], []
    for p in files:
        with open(p, encoding="utf-8", errors="replace") as fh:
            raw_lines = fh.readlines()
        for n, raw in enumerate(raw_lines, 1):
            try:
                rec = json.loads(raw)
            except ValueError:
                problems.append(f"{os.path.basename(p)}:{n}: not JSON")
                continue
            bad = diag.check(rec) if isinstance(rec, dict) else ["not an object"]
            if bad:
                problems.append(f"{os.path.basename(p)}:{n}: " + "; ".join(sorted(set(bad))[:3]))
            else:
                lines.append(rec)
    if problems:
        print(f"refusing to export: {len(problems)} line(s) are not safe to send. First ones:")
        print("\n".join("  " + x for x in problems[:10]))
        print("Nothing was written. Please report this (the line numbers only, not the lines).")
        return 2
    out = a.out or f"memex-diag-{dt.date.today().isoformat()}.jsonl"
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"header": True, "v": diag.VERSION, "days": a.days, **version()}) + "\n")
        for rec in lines:
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
    by = collections.Counter(r.get("hook") or r.get("event") or "?" for r in lines)
    labels = collections.defaultdict(set)              # every word in the file, so the user can see all of it
    for r in lines:
        for k, v in r.items():
            if k in diag.LABELS or k in diag.LABEL_LISTS:
                labels[k].update(map(str, v if isinstance(v, list) else [v]))
    print(f"wrote {out}: {len(lines)} lines from {len(files)} day files ({files[0][-22:-12]} .. {files[-1][-22:-12]})")
    print("events: " + ", ".join(f"{k} {v}" for k, v in by.most_common(12)))
    print("Every text value in the file (the rest are numbers, memory ids and hashed tags):")
    for k, vs in sorted(labels.items()):
        print(f"  {k}: {', '.join(sorted(vs))}")
    print("It holds counts, labels, memory ids and hashed names only. Read it before sending if you like: it is plain JSON lines.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
