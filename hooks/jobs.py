"""Background jobs on the session board (presence.job_*): record them, end them, and tell a session what else runs.

2026-09-28, Artem: shared resources should work without a rule per resource ("it is not about gpu, it is for shared
resources, gpu is example"). The GPU lock was used by 2 of 9 PC sessions that ran GPU jobs (37 of 192 jobs, 09-14 to
09-28), because nothing tells a session a resource is busy unless it was declared and matched. So instead of
declaring resources, record what is RUNNING: every Bash call run in the background is a job on the board, and a
session starting its own job sees the others on this machine, once per change, and decides. Nothing is blocked.

Started from the path guard (it sees the tool_use_id), ended by the completion notice Claude Code sends as a prompt
(<task-notification> with the same <tool-use-id> and a final <status>), or by SessionEnd, or after 12 hours.
Every failure here is silent: the board is information, never a reason to stop a tool call.
"""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import json
import os
import re
import urllib.request

import server_auth  # noqa: F401  adds this device's token to memory-server requests

SERVER = server_auth.SERVER
STATE = os.environ.get("LESSONS_HOOK_STATE_DIR") or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state")
FINAL = {"completed", "failed", "killed", "error", "stopped", "cancelled"}


def _post(path: str, body: dict, timeout: float = 2.0) -> dict:
    req = urllib.request.Request(SERVER + path, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode() or "{}")


def describe(inp: dict) -> str:
    cmd = " ".join(str(inp.get("command") or "").split())
    desc = " ".join(str(inp.get("description") or "").split())
    return f"{desc} (`{cmd[:80]}`)" if desc else f"`{cmd[:120]}`"


def _seen_file(session: str) -> str:
    return os.path.join(STATE, "jobs_seen", re.sub(r"[^A-Za-z0-9_-]", "_", session)[:64])


def started(payload: dict, inp: dict) -> str:
    """Record a background Bash call as a job; return a note on what else runs here, or "" (nothing new to say)."""
    if not inp.get("run_in_background"):
        return ""
    sess, jid = payload.get("session_id") or "", payload.get("tool_use_id") or ""
    if not sess or not jid:
        return ""
    try:
        res = _post("/jobs/start", {"session_id": sess, "id": jid, "what": describe(inp), "cwd": payload.get("cwd") or ""})
    except Exception:  # noqa: BLE001
        return ""
    ids, lines = res.get("ids") or [], res.get("others") or []
    path = _seen_file(sess)
    try:
        seen = set(open(path).read().split())
    except OSError:
        seen = set()
    if not lines or set(ids) <= seen:
        return ""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(" ".join(sorted(seen | set(ids))))
    except OSError:
        pass
    more = f"\n  - and {res['more']} more" if res.get("more") else ""
    return (res.get("heading") or "Other background jobs on this machine:") + "\n" + \
        "\n".join(f"  - {l}" for l in lines) + more


NOTICE = re.compile(r"<tool-use-id>\s*([^<\s]+)\s*</tool-use-id>.*?<status>\s*([a-z_]+)\s*</status>", re.S | re.I)


def ended(session: str, text: str) -> bool:
    """End the job a completion notice is about. True when the notice named a finished job."""
    m = NOTICE.search(text or "")
    if not m or m.group(2).lower() not in FINAL:
        return False
    try:
        _post("/jobs/end", {"session_id": session, "id": m.group(1)}, timeout=1.5)
    except Exception:  # noqa: BLE001
        pass
    return True
