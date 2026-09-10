#!/usr/bin/env python3
"""Run every hook the way Claude Code does (a JSON payload on stdin, the real script) and fail on any crash.

Hooks take effect in every open session the moment they change, so a hook that crashes is an outage everywhere at
once. On 2026-09-10 an edit to user_prompt.py deleted session_context() while the new function was tested on its
own; the hook raised NameError on every prompt for nine minutes and no session got memory. Unit-testing a
function is not testing the hook. This runs the hooks.

    python3 tests/test_hooks.py        (also run by .git/hooks/pre-commit)
"""
from __future__ import annotations

import glob
import json
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOKS = os.path.join(ROOT, "hooks")
LOG = os.path.join(ROOT, "logs", "hooks.jsonl")
SID = f"HOOKSMOKE-{int(time.time())}"
PY = os.environ.get("HOOK_PYTHON", "/usr/bin/python3")   # the interpreter hooks may meet: macOS system python 3.9


def transcript() -> str:
    t = sorted(glob.glob(os.path.expanduser("~/.claude/projects/*/*.jsonl")), key=os.path.getmtime)
    return t[-1] if t else ""


def main() -> int:
    cwd = os.path.expanduser("~/.claude/lessons-mem0")
    base = {"session_id": SID, "cwd": cwd, "transcript_path": transcript()}
    cases = [
        ("session_start.py", {**base, "hook_event_name": "SessionStart", "source": "startup"}, {0}),
        ("user_prompt.py", {**base, "hook_event_name": "UserPromptSubmit", "prompt": "about to push the branch and open a PR"}, {0}),
        ("user_prompt.py", {**base, "hook_event_name": "UserPromptSubmit", "prompt": "<task-notification>CI done</task-notification>"}, {0}),
        ("path_guard.py", {**base, "hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "git status"}}, {0}),
        ("path_guard.py", {**base, "hook_event_name": "PreToolUse", "tool_name": "Edit",
                           "tool_input": {"file_path": os.path.join(cwd, "tests", "smoke-target.txt")}}, {0, 2}),
        ("stop_check.py", {**base, "hook_event_name": "Stop", "stop_hook_active": False}, {0}),
        ("stop_feedback.py", {**base, "hook_event_name": "Stop", "stop_hook_active": False}, {0}),
        ("write_handoff.py", {**base, "hook_event_name": "PreCompact", "trigger": "manual", "transcript_path": "/nonexistent"}, {0}),
        ("session_end.py", {**base, "hook_event_name": "SessionEnd", "reason": "other"}, {0}),
    ]
    bad = 0
    for script, payload, ok_codes in cases:
        t0 = time.perf_counter()
        r = subprocess.run([PY, os.path.join(HOOKS, script)], input=json.dumps(payload), capture_output=True, text=True, timeout=60)
        crashed = "Traceback" in r.stderr or r.returncode not in ok_codes
        errs = []
        try:                                    # errors the hook caught and logged instead of raising
            for ln in open(LOG).readlines()[-3:]:
                d = json.loads(ln)
                if d.get("session", "") == SID[:12] and d.get("hook") == script[:-3]:
                    errs = [f"{k}={v}" for k, v in d.items() if k.endswith("error") and v and
                            ("NameError" in str(v) or "AttributeError" in str(v) or "TypeError" in str(v) or "ImportError" in str(v))]
        except OSError:
            pass
        fail = crashed or errs
        bad += bool(fail)
        what = payload.get("prompt") or payload.get("tool_name") or payload.get("source") or payload.get("trigger") or ""
        print(f"{'BAD' if fail else 'ok '} {script:18} {str(what)[:40]:42} exit={r.returncode} {time.perf_counter() - t0:.1f}s"
              + (f"\n      {r.stderr.strip().splitlines()[-1] if r.stderr.strip() else ''} {' '.join(errs)}" if fail else ""))
    print(f"interpreter: {PY}")
    print("ALL OK" if not bad else f"{bad} FAILURES")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
