#!/usr/bin/env python3
"""Stop hook: one nag when a turn reports work as done without saying what actually ran.

Fires only when the final message claims completion, the session edited files or ran commands, and no
word in it names a real execution. Blocks at most once per turn (stop_hook_active guards the loop).
"""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import json
import os
import re
import sys

DONE = re.compile(r"\b(all green|everything (?:is )?(?:works|working|passes|passing)|done\b|complete[d]?\b|"
                  r"ready to (?:merge|ship)|verified\b|fixed\b|implemented\b)", re.I)
# Widened 2026-09-09. Of 11 blocks that day, 6 hit reports that DID state their verification, using words
# this pattern did not know: "Verification:", "I read", "none of it is implemented". Each cost a full turn.
EVIDENCE = re.compile(r"\b(ran|running|live|real (?:api|data|run|device|provider)|against (?:dev|prod|the real)|"
                      r"tested|test run|screenshot|output|logs? show|curl|http \d{3}|passed \d|\d+ tests?|"
                      r"not (?:tested|verified|run)|mock(?:ed)?|unit test|did not run|couldn't run|unverified|"
                      r"verification|verified (?:by|against|with)|i verified|was verified|"
                      r"i read|read (?:from|in) |inspected|measured|confirmed (?:by|in|on|with)|"
                      r"code-only|text-only|never executed|not implemented|none of (?:it|this) is|"
                      r"nothing (?:was )?(?:changed|implemented|run))\b", re.I)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from hooklog import Run  # noqa: E402

try:
    payload = json.load(sys.stdin)
except Exception:
    sys.exit(0)
run = Run("stop_check", payload)
if payload.get("stop_hook_active"):
    run.done(decision="skipped_already_blocked_once")
    sys.exit(0)
path = payload.get("transcript_path") or ""
if not path or not os.path.exists(path):
    run.done(decision="skipped_no_transcript")
    sys.exit(0)

last_text, mutated = "", False
for line in open(path, errors="ignore"):
    try:
        m = json.loads(line)
    except Exception:
        continue
    if m.get("type") != "assistant":
        continue
    c = (m.get("message") or {}).get("content")
    if not isinstance(c, list):
        continue
    for b in c:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "tool_use" and b.get("name") in ("Edit", "Write", "NotebookEdit", "Bash"):
            mutated = True
        if b.get("type") == "text" and b.get("text", "").strip():
            last_text = b["text"]

# The reply that ends this turn comes in the payload. Read from the transcript it can be missing: the hook runs ~100ms
# after the reply is written, before it lands in the file, and on 2026-09-10 two blocks judged the PREVIOUS report.
last_text = payload.get("last_assistant_message") or last_text
done_m, evid_m = DONE.search(last_text), EVIDENCE.search(last_text)
block = bool(mutated and done_m and not evid_m)
# The pattern that matched is what a future widening or narrowing of these regexes needs to see: on
# 2026-09-09, 6 of 11 blocks hit reports that already stated their verification in words EVIDENCE lacked.
run.done(decision="blocked" if block else "passed", mutated=mutated,
         done_match=done_m.group(0)[:40] if done_m else None,
         evidence_match=evid_m.group(0)[:40] if evid_m else None,
         report_chars=len(last_text), report_tail=" ".join(last_text.split())[-200:] if block else None)
if block:
    print(json.dumps({
        "decision": "block",
        "reason": ("Before finishing: your report claims the work is done but does not say what actually ran. "
                   "State which parts you exercised for real (command, live API, device) and which are only "
                   "unit-tested or unverified, then finish. If everything was already verified, say so "
                   "explicitly in one line."),
    }))
