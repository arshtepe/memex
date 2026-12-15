#!/usr/bin/env python3
"""Replace a raw handoff note with a summarised one, in the background.

The PreCompact and SessionEnd hooks must never wait for a model: they write the raw note immediately and
then detach this. If the model is missing, slow, or wrong, the raw note simply stands.

usage: upgrade_note.py <note_id> <scope> <transcript_path>
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hooks"))
import server_auth  # noqa: E402  adds this machine's token to memory-server requests
SERVER = server_auth.SERVER          # LESSONS_SERVER; the token for it is added by server_auth

HERE = os.path.dirname(os.path.abspath(__file__))
NOISE = re.compile(r"<system-reminder>.*?</system-reminder>|<local-command-[^>]*>.*?</local-command-[^>]*>|"
                   r"<command-(?:name|message|args)>.*?</command-(?:name|message|args)>", re.S)
MAX_CHARS = 120_000   # a long session, still far inside the model's context


def transcript_text(path: str) -> str:
    parts = []
    for line in open(path, errors="ignore"):
        try:
            m = json.loads(line)
        except Exception:
            continue
        if m.get("isMeta") or m.get("isCompactSummary") or m.get("type") not in ("user", "assistant"):
            continue
        c = (m.get("message") or {}).get("content")
        if isinstance(c, list):
            if m["type"] == "user" and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
                continue
            t = "\n".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text")
        else:
            t = c if isinstance(c, str) else ""
        t = NOISE.sub("", t or "").strip()
        if not t or t.startswith("This session is being continued"):
            continue
        parts.append(("USER: " if m["type"] == "user" else "CLAUDE: ") + t[:1500])
    return "\n\n".join(parts)[-MAX_CHARS:]


def main() -> int:
    if len(sys.argv) < 4:
        return 2
    note_id, scope, path = sys.argv[1], sys.argv[2], sys.argv[3]
    if not os.path.exists(path):
        return 0
    text = transcript_text(path)
    if len(text) < 500:
        return 0

    # the transcript is private: a file of our own (mkstemp: 0600, unpredictable name), removed when done
    fd, src = tempfile.mkstemp(prefix="lessons-note-", suffix=".txt")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        p = subprocess.run([sys.executable, os.path.join(HERE, "local_llm.py"),
                            "--prompt-file", os.path.join(HERE, "..", "prompts", "note.txt"),
                            "--input-file", src, "--effort", "low"],
                           capture_output=True, text=True, timeout=1800)
    finally:
        os.remove(src)
    if p.returncode:
        return 0
    m = re.search(r"\{.*\}", p.stdout, re.S)
    if not m:
        return 0
    try:
        note = json.loads(m.group(0))
    except Exception:  # noqa: BLE001
        return 0
    if not any(note.get(k) for k in ("constraints", "decisions", "artifacts", "next_step")):
        return 0

    body = {"scope": scope, "ttl_days": 2, "tags": ["auto", "handoff", "summarised"],
            "constraints": note.get("constraints") or [], "decisions": note.get("decisions") or [],
            "artifacts": note.get("artifacts") or [], "next_step": note.get("next_step") or "",
            "replaces": note_id}
    req = urllib.request.Request(SERVER + "/note", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    urllib.request.urlopen(req, timeout=30).read()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001  -- a background upgrade must never make noise
        sys.exit(0)
