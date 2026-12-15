#!/usr/bin/env python3
"""Stop hook: one nag when a turn reports its own changes as done without saying what actually ran.

Blocks only when all three hold:
  - this turn changed something: an Edit/Write/NotebookEdit, or a Bash command that writes, stages or switches
    (judged by the path guard's own parser, so `gcloud logging read` or `grep` is not a change);
  - the final message claims completion in so many words ("I fixed", "it's done", "all green", "ready to merge");
  - and nothing in it names a real execution (ran, tested, curl, logs show, not verified, ...).
Blocks at most once per turn (stop_hook_active guards the loop). Fails open.

History: the first version counted any Bash anywhere in the session as a change and any bare "done", "fixed",
"complete" or "verified" as a claim. It was wrong 24 of 24 times over 2026-09-09/10 (a ticket's "(Done)" status,
"isn't verified", reports that did say what ran), and on 2026-09-11 it added three meta turns to an investigation.
"""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

CLAIM = re.compile(
    r"(\bI(?:'ve| have)? (?:now )?(?:fixed|finished|implemented|completed|deployed|shipped|merged|resolved|built)\b"
    r"|\b(?:it|this|that|everything|the fix|the change|the feature)(?:'s| is| are) (?:now )?(?:done|fixed|working|live|deployed|complete)\b"
    r"|\ball (?:green|done|set)\b|\bready to (?:merge|ship)\b|\bworks now\b|\bis now (?:fixed|working|live)\b"
    r"|^\s*(?:\*\*)?(?:done|fixed)\b)", re.I | re.M)
EVIDENCE = re.compile(r"\b(ran|running|run it|live|real (?:api|data|run|device|provider)|against (?:dev|prod|the real)|"
                      r"tested|tests? (?:pass|passed|fail)|test run|screenshot|output|logs? show|curl|http \d{3}|passed \d|\d+ tests?|"
                      r"not (?:tested|verified|run)|mock(?:ed)?|unit test|did not run|couldn't run|unverified|"
                      r"verification|verified (?:by|against|with)|i verified|was verified|checked|"
                      r"i read|read (?:from|in) |inspected|measured|confirmed (?:by|in|on|with)|"
                      r"code-only|text-only|never executed|not implemented|none of (?:it|this) is|"
                      r"nothing (?:was )?(?:changed|implemented|run))\b", re.I)
FILE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}


def is_human(m: dict) -> bool:
    c = (m.get("message") or {}).get("content")
    t = c if isinstance(c, str) else " ".join(b.get("text", "") for b in c or [] if isinstance(b, dict) and b.get("type") == "text")
    return m.get("type") == "user" and bool(t.strip()) and not t.lstrip().startswith(("<", "Stop hook", "[Request interrupted"))


def turn(transcript: str) -> tuple[list[dict], str]:
    """(this turn's tool_use blocks, the last assistant text in the file); this turn = since the last human prompt."""
    uses, last = [], ""
    for line in open(transcript, errors="ignore"):
        try:
            m = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        if is_human(m):
            uses = []
            continue
        c = (m.get("message") or {}).get("content")
        if m.get("type") == "assistant" and isinstance(c, list):
            for b in c:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    uses.append(b)
                if isinstance(b, dict) and b.get("type") == "text" and b.get("text", "").strip():
                    last = b["text"]
    return uses, last


def changed(uses: list[dict], cwd: str) -> str | None:
    """The first tool call this turn that changed something, or None."""
    try:
        from shell_writes import bash_targets
    except Exception:  # noqa: BLE001
        bash_targets = None
    for b in uses:
        name, inp = b.get("name"), b.get("input") or {}
        if name in FILE_TOOLS:
            return f"{name} {inp.get('file_path') or ''}"[:120]
        if name == "Bash" and bash_targets:
            try:
                if bash_targets(inp.get("command") or "", cwd):
                    return ("Bash " + " ".join((inp.get("command") or "").split()))[:120]
            except Exception:  # noqa: BLE001
                continue
    return None


def decide(last_text: str, uses: list[dict], cwd: str) -> dict:
    change = changed(uses, cwd)
    claim, evid = CLAIM.search(last_text), EVIDENCE.search(last_text)
    return {"block": bool(change and claim and not evid), "change": change,
            "claim": claim.group(0).strip()[:40] if claim else None, "evidence": evid.group(0)[:40] if evid else None}


def main() -> int:
    from hooklog import Run
    try:
        payload = json.load(sys.stdin)
    except Exception:  # noqa: BLE001
        return 0
    run = Run("stop_check", payload)
    if payload.get("stop_hook_active"):
        run.done(decision="skipped_already_blocked_once")
        return 0
    path = payload.get("transcript_path") or ""
    if not path or not os.path.exists(path):
        run.done(decision="skipped_no_transcript")
        return 0
    uses, last_text = turn(path)
    # The reply that ends this turn comes in the payload; the transcript lags it by ~100ms (2026-09-10: two blocks
    # judged the PREVIOUS report).
    last_text = payload.get("last_assistant_message") or last_text
    d = decide(last_text, uses, payload.get("cwd") or os.getcwd())
    run.done(decision="blocked" if d["block"] else "passed", change=d["change"], done_match=d["claim"],
             evidence_match=d["evidence"], report_chars=len(last_text),
             report_tail=" ".join(last_text.split())[-200:] if d["block"] else None)
    if d["block"]:
        print(json.dumps({
            "decision": "block",
            "reason": ("Before finishing: your report says the change is done but not what actually ran. State which "
                       "parts you exercised for real (command, live API, device) and which are only unit-tested or "
                       "unverified, in one or two lines, then finish."),
        }))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001  a broken check must never trap a session
        sys.exit(0)
