#!/usr/bin/env python3
"""Stop hook: one decision for the end of a turn, instead of two hooks that each may block.

Priority, at most one block per stop:
  1. a required step the turn skipped (completion.check: pushed without a local run, PR not watched, ...)
  2. a done-claim that says nothing about what actually ran (stop_check.decide)
  3. memories delivered this session with no feedback yet, minus what (1) already settles (completion.infer_feedback)

Why (2026-09-14): stop_check blocked 61 stops that day on wording alone, and the feedback check-in added whole
turns of memory bookkeeping. Rules that were in the start block were broken anyway, and nothing at the stop said so.

LESSONS_STOP_GATE_MODE:
    shadow (default)  log the decision; print nothing. stop_check.py and stop_feedback.py keep running as they are.
    on                print the block; replaces those two hooks in settings.json
    off               nothing
LESSONS_STOP_GATE_ENFORCE (default ""): rules that block even in shadow mode, once they have proved themselves.
H7 and H9 were promoted on 2026-09-15 from one incident and never measured. A replay of 16 days on
2026-09-18 judged stop-time blocks wrong in 41 of 48 sampled firings: a rule that INFERS from the transcript that a
session should not be yielding cannot tell "unfinished" from "the user asked something else", "a watch is already
armed" or "it is asking a question". H7 and H9 are that kind of inference, so they go back to shadow until their
precision is measured the way a promotion is supposed to be. Set the variable to enforce them again.
Fails open.
"""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import hashlib
import json
import os
import sys
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import completion  # noqa: E402

MODE = os.environ.get("LESSONS_STOP_GATE_MODE", "shadow")
ENFORCE = {r.strip() for r in os.environ.get("LESSONS_STOP_GATE_ENFORCE", "").split(",") if r.strip()}
STATE = os.environ.get("LESSONS_HOOK_STATE_DIR") or os.path.join(os.path.dirname(HERE), "state")


def key(session: str) -> str:
    return hashlib.sha1((session or "nosession").encode()).hexdigest()[:16]


def turn_usage(path: str, tail_bytes: int = 8 << 20) -> dict:
    """API usage of the turn that just ended, for the diagnostic log: tokens per kind, API calls, and whether the turn
    was a prompt, a memory check-in or another Stop-hook follow-up. Reads only the end of the transcript."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - tail_bytes))
            lines = fh.read().decode("utf-8", "ignore").splitlines()
    except OSError:
        return {}
    start = None
    for i in range(len(lines) - 1, -1, -1):
        if '"type":"user"' not in lines[i].replace(" ", ""):
            continue
        try:
            m = json.loads(lines[i])
        except ValueError:
            continue
        c = (m.get("message") or {}).get("content")
        if m.get("isSidechain") or not isinstance(c, str) and not (isinstance(c, list) and any(
                isinstance(b, dict) and b.get("type") == "text" for b in c)):
            continue                                  # a tool result, not the start of a turn
        text = c if isinstance(c, str) else " ".join(b.get("text", "") for b in c if isinstance(b, dict))
        kind = ("checkin" if text.startswith("Stop hook feedback:\nMemory check-in") else
                "stop_hook" if text.startswith("Stop hook feedback:") else
                None if m.get("isMeta") else
                "notification" if text.lstrip().startswith(("<task-notification", "<system-reminder")) else "prompt")
        if kind:
            start = (i, kind)
            break
    if start is None:
        return {}
    usage: dict = {}                                  # one API call can span several lines; the last has the totals
    for line in lines[start[0] + 1:]:
        try:
            m = json.loads(line)
        except ValueError:
            continue
        msg = m.get("message") or {}
        if m.get("type") == "assistant" and not m.get("isSidechain") and msg.get("usage"):
            usage[msg.get("id") or len(usage)] = msg["usage"]
    out = {"turn_kind": start[1], "turn_calls": len(usage)}
    for name, field in (("turn_input", "input_tokens"), ("turn_cache_read", "cache_read_input_tokens"),
                        ("turn_cache_write", "cache_creation_input_tokens"), ("turn_output", "output_tokens")):
        out[name] = sum(int(u.get(field) or 0) for u in usage.values())
    return out


def parse(path: str) -> dict:
    """This turn's and the session's compact actions, the latest ask and how many human prompts led to it, feedback
    already given, the last text."""
    from stop_check import is_human
    turn, session, ask, last, reported, uses, asks, humans = [], [], "", "", set(), [], [], 0
    for line in open(path, errors="ignore"):
        try:
            m = json.loads(line)
        except ValueError:
            continue
        if m.get("isSidechain"):
            continue
        if is_human(m):
            c = m["message"]["content"]
            ask = c if isinstance(c, str) else " ".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text")
            asks.append(ask)
            turn, uses = [], []
            humans += 1
            continue
        c = (m.get("message") or {}).get("content")
        if m.get("type") == "assistant" and isinstance(c, list):
            for b in c:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_use":
                    a = completion.compact(b)
                    turn.append(a)
                    session.append(a)
                    uses.append(b)
                    if str(b.get("name", "")).endswith("lesson_feedback"):
                        reported.add(str((b.get("input") or {}).get("id") or "")[:8])
                elif b.get("type") == "text" and b.get("text", "").strip():
                    last = b["text"]
    return {"turn": turn, "session": session, "ask": ask, "last": last, "reported": reported, "uses": uses,
            "asks": asks, "humans": humans}


def live_ids(brief: list[dict]) -> dict:
    """cited id -> the active memory that now carries it (itself, or the end of its supersede chain), else None.
    A server without `current` only knows the id's own status."""
    return {b["id"]: (b.get("current") or b["id"]) if b.get("current_status", b.get("status")) == "active" else None
            for b in brief}


def active_filter(server: str, session: str):
    if os.environ.get("LESSONS_COMPLETION_ACTIVE") == "all":     # tests: the test store has none of the real memories
        return lambda ids: list(ids)
    cache: dict[str, str | None] = {}

    def active(ids: list[str]) -> list[str]:
        want = [i for i in ids if i not in cache]
        if want:
            try:
                url = server + "/lessons/brief?" + urllib.parse.urlencode({"ids": ",".join(want), "session": session, "hook": "stop_gate"})
                with urllib.request.urlopen(url, timeout=2) as r:
                    got = live_ids(json.loads(r.read().decode()))
            except Exception:  # noqa: BLE001
                got = {}
            for i in want:
                cache[i] = got.get(i)
        return list(dict.fromkeys(cache[i] for i in ids if cache.get(i)))
    return active


def unreported(hits: list[dict], session: str, human_turn: str) -> tuple[list[dict], list[str]]:
    """(hits not yet reported in this human turn, rules held back as repeats). Every monitor or task notification ends
    in its own stop within one human turn: on 2026-09-14 one session fired H1+H7 nine times over one PR in 25 minutes."""
    path = os.path.join(STATE, "stop_gate", key(session))
    try:
        with open(path) as fh:
            prior = json.load(fh)
    except (OSError, ValueError):
        prior = {}
    done = set(prior.get("rules") or []) if prior.get("turn") == human_turn else set()
    fresh = [h for h in hits if h["rule"] not in done]
    if fresh:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                json.dump({"turn": human_turn, "rules": sorted(done | {h["rule"] for h in fresh})}, fh)
        except OSError:
            pass
    return fresh, sorted(h["rule"] for h in hits if h["rule"] in done)


def main() -> int:
    if MODE == "off":
        return 0
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return 0
    from hooklog import Run
    import server_auth
    from stop_check import decide as claim_decide
    run = Run("stop_gate", payload)
    if payload.get("stop_hook_active"):
        run.done(decision="skipped_already_blocked_once", mode=MODE)
        return 0
    path = payload.get("transcript_path") or ""
    if not path or not os.path.exists(path):
        run.done(decision="skipped_no_transcript", mode=MODE)
        return 0
    sess = payload.get("session_id") or ""
    t = parse(path)
    report = payload.get("last_assistant_message") or t["last"]
    cwd = payload.get("cwd") or os.getcwd()
    active = active_filter(server_auth.SERVER, sess)
    found = completion.check(t["turn"], t["session"], report, t["ask"], cwd, active, asks=t["asks"])
    hits, repeated = unreported(found, sess, hashlib.sha1(f"{t['humans']}|{t['ask']}".encode()).hexdigest()[:12])
    claim = claim_decide(report, t["uses"], cwd)
    try:
        delivered = list(dict.fromkeys(x[:8] for x in open(os.path.join(STATE, "seen", key(sess))).read().split() if x))
    except OSError:
        delivered = []
    pending = [i for i in delivered if i not in t["reported"]]
    fb = completion.infer_feedback(pending, found, t["turn"], active)   # a held-back repeat is still a miss
    if hits:
        kind = "missing_step"
        reason = ("Before finishing, a required step is missing:\n" +
                  "\n".join(f"- [{', '.join(h['memories'])}] {h['message']}" for h in hits) +
                  "\nDo it now, or state in one line why it does not apply, then finish.")
    elif claim["block"]:
        kind = "claim_without_evidence"
        reason = ("Before finishing: your report says the change is done but not what actually ran. State which parts "
                  "you exercised for real and which are only unit-tested or unverified, in one or two lines, then finish.")
    else:
        kind, reason = "pass", ""
    enforced = [h for h in hits if h["rule"] in ENFORCE]
    blocks = MODE == "on" and bool(reason) or bool(enforced)
    if blocks and MODE != "on":                   # shadow: only the enforced rules reach the session
        reason = ("Before finishing, a required step is missing:\n" +
                  "\n".join(f"- [{', '.join(h['memories'])}] {h['message']}" for h in enforced) +
                  "\nDo it now, or state in one line why it does not apply, then finish.")
    run.done(decision=("blocked" if blocks else "would_block") if reason else "pass", mode=MODE, kind=kind,
             enforced=[h["rule"] for h in enforced] or None,
             rules=[h["rule"] for h in hits] or None, repeated_rules=repeated or None,
             rule_memories=sorted({m for h in hits for m in h["memories"]}) or None,
             claim_block=claim["block"] or None, feedback_missed=fb["missed"] or None, feedback_followed=fb["followed"] or None,
             feedback_unknown=len(fb["unknown"]) or None, feedback_unknown_ids=fb["unknown"] or None,
             turn_actions=len(t["turn"]), **turn_usage(path),
             report_tail=" ".join(report.split())[-200:] if reason else None)
    if blocks:
        print(json.dumps({"decision": "block", "reason": reason}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001  a broken gate must never trap a session
        sys.exit(0)
