#!/usr/bin/env python3
"""Stop hook: ask the session, once per memory, whether the memories it was given helped.

Why this exists (2026-09-10): real sessions sent lesson_feedback 8 times in three days and 0 times that day.
Every one of those came right after a lessons_recall, whose output ends with "report with lesson_feedback", or
after Artem told the session to fix a memory. Once memories started arriving through the prompt hook, nothing
put that request next to them, and a side duty that serves only future sessions does not get done unprompted.
Only the session that acted on a memory can say it was WRONG, so it is asked, briefly, at the end of a turn.

Rules: only memories the prompt hook delivered to this session (state/seen); never asks about one twice; at
most one ask per EVERY human prompts; never when another Stop hook already blocked this turn; fails open.
"""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import hashlib
import json
import os
import re
import sys
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from hooklog import Run  # noqa: E402
import server_auth  # noqa: E402,F401  adds this device's token to memory-server requests

SERVER = os.environ.get("LESSONS_SERVER", "http://127.0.0.1:8765")   # tests point hooks at the test server

STATE = os.environ.get("LESSONS_HOOK_STATE_DIR") or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state")
EVERY = 2            # human prompts between two asks, so a busy session is not asked every turn
MAX_IDS = 6
# Ask only when the turn ends with the work finished (Artem, 2026-09-10: "it should send feedback only when task
# completed"). Mid-task a session cannot yet say whether a memory helped, and a check-in there interrupts the work.
FINISHED = re.compile(r"\b(committed|pushed|merged|deployed|shipped|released|fixed|done|finished|complete[d]?|"
                      r"(?:all )?tests? pass(?:ed|es)?|all ok|is live|opened (?:a |the )?pr|pr #\d+ (?:is )?(?:open|green|merged))\b", re.I)
UNFINISHED = re.compile(r"(\?\s*$|\b(should i|want me to|do you want|which (?:one|should)|let me know|shall i|"
                        r"in the background|once it (?:finishes|completes)|still running|will report|when it finishes|"
                        r"waiting (?:for|on)|next step|not yet|blocked|haven'?t|could not|couldn'?t|failed|in flight|still need|"
                        r"pending|i'?ll |i will |i'm going to|about to)\b)", re.I)


def finished(last_text: str) -> bool:
    """The session's last message reports an outcome and does not hand a question or unfinished work back."""
    tail = " ".join(last_text.split())[-600:]
    return bool(FINISHED.search(tail)) and not UNFINISHED.search(tail)


def key(session_id: str) -> str:
    # same key as user_prompt.seen_path, so both hooks agree on which file belongs to a session
    return hashlib.sha1((session_id or "nosession").encode()).hexdigest()[:16]


def read_json(path: str, default):
    try:
        with open(path) as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return default


def scan(transcript: str) -> tuple[int, set[str], str]:
    """(human prompts so far, 8-char ids this session already reported on, the last assistant text)"""
    n, reported, last = 0, set(), ""
    for line in open(transcript, errors="ignore"):
        try:
            m = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        c = (m.get("message") or {}).get("content")
        if m.get("type") == "user":
            text = c if isinstance(c, str) else " ".join(b.get("text", "") for b in c or [] if isinstance(b, dict) and b.get("type") == "text")
            # a Stop hook's own "Stop hook feedback:" message comes back as a user entry; counting it as a prompt
            # let the check-in ask again the very next turn (2026-09-10)
            if text.strip() and not text.lstrip().startswith(("<", "[Request interrupted", "Stop hook")):
                n += 1
        elif m.get("type") == "assistant" and isinstance(c, list):
            for b in c:
                if isinstance(b, dict) and b.get("type") == "tool_use" and str(b.get("name", "")).endswith("lesson_feedback"):
                    reported.add(str((b.get("input") or {}).get("id") or "")[:8])
                if isinstance(b, dict) and b.get("type") == "text" and b.get("text", "").strip():
                    last = b["text"]
    return n, reported, last


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:  # noqa: BLE001
        return 0
    run = Run("stop_feedback", payload)
    # which fields Claude Code passes: the daily review of 2026-09-11 found Stop hooks can read the transcript before
    # the final reply lands in it, so the reply may need to come from the payload instead
    run.set(payload_keys=sorted(payload.keys()))
    sess = payload.get("session_id") or ""
    if payload.get("stop_hook_active"):
        run.done(decision="skipped_already_blocked_once")
        return 0
    path = payload.get("transcript_path") or ""
    seen = os.path.join(STATE, "seen", key(sess))
    if not sess or not path or not os.path.exists(path) or not os.path.exists(seen):
        run.done(decision="skipped_nothing_delivered")
        return 0
    delivered = list(dict.fromkeys(x[:8] for x in open(seen).read().split() if x))
    asked_path = os.path.join(STATE, "feedback-asked", key(sess) + ".json")
    st = read_json(asked_path, {"asked": [], "last_ask_at_prompt": 0})
    n_prompts, reported, last_text = scan(path)
    last_text = payload.get("last_assistant_message") or last_text     # the transcript can lag the final reply
    pending = [i for i in delivered if i not in reported and i not in st["asked"]]
    run.set(delivered=len(delivered), reported=len(reported & set(delivered)), n_prompts=n_prompts,
            pending=pending or None)
    if not pending:
        run.done(decision="skipped_nothing_pending")
        return 0
    if st["last_ask_at_prompt"] and n_prompts - st["last_ask_at_prompt"] < EVERY:
        run.done(decision="skipped_rate_limit")
        return 0
    if n_prompts < EVERY and not st["last_ask_at_prompt"]:
        run.done(decision="skipped_too_early")      # give the session a turn to act on what it was given
        return 0
    if not finished(last_text):
        run.done(decision="skipped_unfinished", report_tail=" ".join(last_text.split())[-160:])
        return 0
    ask = pending[-MAX_IDS:]
    try:
        url = SERVER + "/lessons/brief?" + urllib.parse.urlencode(
            {"ids": ",".join(ask), "session": sess, "hook": "stop_feedback"})
        with urllib.request.urlopen(url, timeout=3) as r:
            brief = {b["id"]: b for b in json.loads(r.read().decode())}
    except Exception as e:  # noqa: BLE001
        run.done(decision="allowed_server_error", error=f"{type(e).__name__}: {e}"[:200])
        return 0
    ask = [i for i in ask if (brief.get(i) or {}).get("status") == "active"]
    # record the ask before making it: whatever the session does, it is never asked about these again. Older
    # pending ids beyond MAX_IDS are marked too and left to tools/auto_signals.py: in a 46-prompt session the
    # check-in otherwise worked through a 12-id backlog, six at a time, every other turn.
    st = {"asked": st["asked"] + pending, "last_ask_at_prompt": n_prompts}
    try:
        os.makedirs(os.path.dirname(asked_path), exist_ok=True)
        with open(asked_path, "w") as fh:
            json.dump(st, fh)
    except OSError:
        pass
    if not ask:
        run.done(decision="skipped_none_active")
        return 0
    lines = "\n".join(f"- [{i}] ({brief[i]['kind']}) WHEN: {brief[i]['trigger']}" for i in ask)
    reason = (
        "Memory check-in, asked once per memory. Earlier in this session the prompt hook gave you these memories, "
        f"and you have not reported on them:\n{lines}\n\n"
        f"For each, call lesson_feedback(id, outcome, note, session=\"{sess[:12]}\") with one outcome: helped (you "
        "applied it and it was right), confirmed (you checked it and it still holds), contradicted (it was wrong, or "
        "true only in another account or setup: say which in the note), or not_used (it did not fit the task or you "
        "never acted on it; no penalty). Load the tool first with ToolSearch \"select:mcp__lessons__lesson_feedback\". "
        "One short note each, then end the turn without repeating your earlier reply.")
    try:   # so an answer that omits `session` can still be tied to this session and its account
        req = urllib.request.Request(SERVER + "/feedback/expect", data=json.dumps(
            {"session_id": sess, "account": run.rec.get("account"), "ids": ask}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=2).read()
    except Exception:  # noqa: BLE001
        pass
    run.done(decision="asked", asked=ask)
    print(json.dumps({"decision": "block", "reason": reason}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001  a broken check-in must never trap a session
        sys.exit(0)
