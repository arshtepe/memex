#!/usr/bin/env python3
"""PreToolUse hook: memory at the moment of an action. A skill a delivered memory said to load, the memory picker
while the selector is down, and memories that belong to this action (action_rules.py). Coordination between sessions
(locks, shared resources, background jobs) is loom's (a separate repo), which runs this hook too.

Exit 2 with a message on stderr blocks the tool call and hands the message to the model. Anything that
goes wrong here (server down, a parse this does not understand) allows the call: a guard that can wedge a
session is worse than none.
"""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from hooklog import Run  # noqa: E402
import server_auth  # noqa: E402  adds this device's token to memory-server requests

SERVER = server_auth.SERVER          # LESSONS_SERVER; the token for it is added by server_auth


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0
    tool, inp = payload.get("tool_name") or "", payload.get("tool_input") or {}
    sess = payload.get("session_id") or ""
    if tool in ("Agent", "Task"):          # only the picker check applies to spawning an agent; nothing else here does
        try:
            import picker
            stop = picker.agent_guard(tool, inp)
        except Exception:
            stop = None
        if stop:
            Run("path_guard", payload).done(decision="picker_wrong_type", tool=tool,
                                            subagent_type=str(inp.get("subagent_type") or "")[:40])
            print(stop, file=sys.stderr)
            return 2
        return 0
    try:                                   # a skill a delivered memory told this session to load, still not loaded
        import action_rules
        stop = action_rules.skill_block(sess, tool, payload.get("transcript_path") or "")
    except Exception:
        stop = None
    if stop:
        Run("path_guard", payload).done(decision="skill_not_loaded", tool=tool)
        print(stop, file=sys.stderr)
        return 2
    try:                                   # the selector is down and this task's memories have not been picked
        import picker
        stop, decision = picker.block(sess, payload.get("transcript_path") or "", payload.get("agent_id") or "")
    except Exception:
        stop, decision = None, None
    if stop:
        Run("path_guard", payload).done(decision=decision, tool=tool)
        print(stop, file=sys.stderr)
        return 2
    if decision:
        Run("path_guard", payload).done(decision=decision, tool=tool)
    # Memories that belong to this action (action_rules.py). A "before" rule stops the call once; "after" rules are
    # added as context if the call goes ahead. Any failure here must never block the tool.
    try:
        import action_rules
        due = action_rules.pending(sess, tool, inp, SERVER, payload.get("cwd") or os.getcwd())
    except Exception:
        due = []
    before = [r for r in due if r.get("on_mode") == "before"]
    if before:
        action_rules.mark(sess, before)
        try:
            skills = action_rules.require_skills(sess, before, payload.get("cwd") or os.getcwd())
        except Exception:
            skills = []
        Run("path_guard", payload).done(decision="action_rules_before", ids=[r["id"][:8] for r in before], tool=tool,
                                        skills=skills or None)
        print(action_rules.render(before, before=True, skills=skills), file=sys.stderr)
        return 2
    context = []
    after = [r for r in due if r.get("on_mode") != "before"]
    if after:
        action_rules.mark(sess, after)
        Run("path_guard", payload).done(decision="action_rules_after", ids=[r["id"][:8] for r in after], tool=tool)
        context.append(action_rules.render(after, before=False))
    if context:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                 "additionalContext": "\n\n".join(context)}}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
