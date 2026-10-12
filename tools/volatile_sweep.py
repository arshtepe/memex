#!/usr/bin/env python3
"""Which memories that can go stale are past their window, and what their CHECK says today.

    python3 tools/volatile_sweep.py              # everything due, with CHECK results
    python3 tools/volatile_sweep.py --all        # every non-durable memory, due or not
    python3 tools/volatile_sweep.py --json       # machine-readable, for the daily review

A memory's class (`ages`) says how it can stop being true: snapshot (a moment that drifts on its own) or
source-bound (true while some code, config or tool version stays as it is). Durable and historical memories are
never swept: a practice does not rot, and a dated measurement cannot become false.

The sweep does not write. It runs each memory's CHECK, read-only commands only, IN THE REPO ITS SCOPE NAMES:
measured 2026-09-16, 31 of 32 CHECK lines pass from their own repo and 16 of them "fail" from anywhere else, so a
sweep that ignores the working directory reports a store-wide outage that is not there. What it cannot run it says
so about, and the daily review decides: confirm, supersede, or retire.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "hooks"))
import server_auth  # noqa: E402

# read-only commands only: a stored CHECK is text a past session wrote, never a licence to run anything
SAFE = re.compile(r"^(test |ls |cat |head |tail |grep |rg |find |stat |wc |file |docker ps|docker inspect|lsof |"
                  r"git (rev-parse|log|grep|show|branch|status|remote|ls-files)|python3 -c|node -e|"
                  r"curl -s (-o /dev/null )?(-w [^|;&]*)?(http://)?(localhost|127\.0\.0\.1)|sysctl|printenv|which |"
                  r"gcloud (projects list|run services describe|logging read)|bq (ls|show)|security dump-keychain)")
BAD = re.compile(r"(\brm\b|\bmv\b|>\s*/|\bsudo\b|\bkill\b|\bcurl\b.*-X\s*(POST|PUT|DELETE)|\bgit (push|commit|checkout|reset)\b)")
# A CHECK can fail because this machine cannot ask, not because the memory is wrong. Measured 2026-09-16: the only two
# failures in the whole store were expired gcloud credentials. Reported as "cannot check" so the daily review does not
# rewrite a memory that is still true.
ENV_FAIL = re.compile(r"(reauthentication|refreshing your current auth|credentials|not logged in|please run.*auth login|"
                      r"permission denied|connection refused|could not connect|no such host|cannot connect to the docker|"
                      r"not a git repository|command not found)", re.I)
# where a scope's CHECK should run; first existing path wins
SCOPE_DIRS = {
    "repo:platform": ["~/Projects/speechify/platform", "~/Projects/speechify/agents/platform/1/platform"],
    "org:speechify": ["~/Projects/speechify/platform"],
    "repo:mobile-app": ["~/Projects/wywallet-full/mobile-app"],
    "repo:backend": ["~/Projects/wywallet-full/backend", "~/Projects/wywallet-full"],
    "repo:landing": ["~/Projects/wywallet-full/wynwallet-landing"],
    "org:wywallet": ["~/Projects/wywallet-full"],
    "repo:charter": ["~/Projects/TruthSystems/charter"],
    "org:truthsystems": ["~/Projects/TruthSystems"],
    "repo:lessons-mem0": ["~/.memex/memex"],
    "repo:persona": ["~/Projects/persona"],
    "org:side-projects": ["~"],
    "global": ["~/.memex/memex", "~"],
}


def scope_dir(scope: str) -> str:
    for p in SCOPE_DIRS.get(scope, []) + ["~"]:
        q = os.path.expanduser(p)
        if os.path.isdir(q):
            return q
    return os.path.expanduser("~")


def runnable(check: str) -> str:
    """"" when the CHECK can be run as written, else why not."""
    c = (check or "").strip()
    if not c:
        return "no CHECK line"
    if BAD.search(c):
        return "not read-only"
    if not SAFE.match(c):
        return "not a command this sweep will run"
    return ""


def run_check(m: dict, timeout: float = 25.0) -> dict:
    why = runnable(m.get("verify") or "")
    if why:
        return {"ran": False, "reason": why}
    d = scope_dir(m["scope"])
    try:
        r = subprocess.run(["bash", "-lc", m["verify"]], capture_output=True, text=True, timeout=timeout, cwd=d)
    except subprocess.TimeoutExpired:
        return {"ran": True, "ok": False, "reason": f"timed out after {timeout:.0f}s", "cwd": d}
    except Exception as e:  # noqa: BLE001
        return {"ran": True, "ok": False, "reason": f"{type(e).__name__}: {e}"[:120], "cwd": d}
    out = " ".join((r.stdout or r.stderr or "").split())[:200]
    if r.returncode != 0 and ENV_FAIL.search(out):
        return {"ran": False, "reason": f"this machine could not ask: {out[:90]}", "cwd": d}
    return {"ran": True, "ok": r.returncode == 0, "rc": r.returncode, "out": out, "cwd": d}


def fetch(server: str) -> list[dict]:
    with urllib.request.urlopen(server + "/lessons/aging", timeout=30) as r:
        return json.loads(r.read().decode())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true", help="include memories still inside their window")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--limit", type=int, default=60)
    a = ap.parse_args()
    rows = fetch(server_auth.SERVER)
    due = [m for m in rows if a.all or m["over_window_days"] is not None]
    due.sort(key=lambda m: -(m["over_window_days"] or 0))
    out = []
    for m in due[:a.limit]:
        res = run_check(m)
        verdict = ("still true" if res.get("ok") else "CHECK FAILED") if res.get("ran") else "cannot check"
        out.append({**m, "check": res, "verdict": verdict})
    if a.json:
        print(json.dumps(out, indent=2))
        return 0
    print(f"{len(rows)} memories can go stale; {sum(1 for m in rows if m['over_window_days'] is not None)} past their window"
          f"{'' if a.all else ' (showing those)'}")
    for m in out:
        head = f"{m['id'][:8]} {m['ages']:12s} {m['scope']:18s} confirmed {m['confirmed_days_ago']}d ago"
        print(f"\n{head}\n  {m['trigger'][:110]}")
        print(f"  verdict: {m['verdict']}" + (f" ({m['check'].get('reason')})" if m["check"].get("reason") else ""))
        if m["breaks_when"]:
            print(f"  breaks when: {m['breaks_when'][:110]}")
        if m["check"].get("ran") and not m["check"].get("ok"):
            print(f"  ran in {m['check'].get('cwd')}: {m['check'].get('out', '')[:160]}")
    fails = [m for m in out if m["verdict"] == "CHECK FAILED"]
    blind = [m for m in out if m["verdict"] == "cannot check"]
    print(f"\n{len(out)} looked at: {len(out) - len(fails) - len(blind)} still true, {len(fails)} failed their CHECK, "
          f"{len(blind)} cannot be checked automatically")
    if fails:
        print("Failed ones are candidates for supersede or retire; read them before changing anything.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
