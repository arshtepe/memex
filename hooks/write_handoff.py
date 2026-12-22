#!/usr/bin/env python3
"""PreCompact and SessionEnd hook: save what a summary or a closed window would otherwise drop.

No model involved: the last human prompts, the last thing said, and any constraint-shaped sentences
from the session, stored as a short-lived note. Secrets are redacted server-side.
"""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import json
import os
import re
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from patterns import PASTED, constraints_in, no_save_requested, own_words  # noqa: E402
from scopes import dirs_in, org_for, repo_for, work_roots  # noqa: E402

NOISE = re.compile(r"<system-reminder>.*?</system-reminder>|<local-command-[^>]*>.*?</local-command-[^>]*>|"
                   r"<command-(?:name|message|args)>.*?</command-(?:name|message|args)>|"
                   r"\[Request interrupted[^\]]*\]", re.S)


def clean(t: str, n: int) -> str:
    t = NOISE.sub("", t or "")
    t = re.sub(r"\s+", " ", t).strip()
    return t[:n] + ("…" if len(t) > n else "")


from hooklog import Run  # noqa: E402
import server_auth  # noqa: E402  adds this device's token to memory-server requests

SERVER = server_auth.SERVER          # LESSONS_SERVER; the token for it is added by server_auth

try:
    payload = json.load(sys.stdin)
except Exception:
    sys.exit(0)
run = Run("write_handoff", payload)
reason = payload.get("trigger") or payload.get("reason") or "session end"
run.set(reason=reason)
if reason in ("clear",):
    run.done(decision="skipped_clear")
    sys.exit(0)
cwd = payload.get("cwd") or os.getcwd()
path = payload.get("transcript_path") or ""
if not path or not os.path.exists(path):
    run.done(decision="skipped_no_transcript")
    sys.exit(0)

import collections  # noqa: E402
prompts, last_assistant, found, replies, no_save = [], "", [], [], False
touched = collections.Counter()
for line in open(path, errors="ignore"):
    try:
        m = json.loads(line)
    except Exception:
        continue
    if m.get("isMeta") or m.get("isCompactSummary"):
        continue
    c = (m.get("message") or {}).get("content")
    if m.get("type") == "assistant":
        touched.update(dirs_in(c))
    if isinstance(c, list):
        text = "\n".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text")
    else:
        text = c if isinstance(c, str) else ""
    if m.get("type") == "user":
        text = PASTED.sub(" [pasted text] ", text)          # someone else's words, or the assistant's own
        t = clean(text, 220)
        if not t or t.startswith("<") or t.startswith("This session is being continued"):
            continue
        prompts.append(t)
        no_save = no_save or no_save_requested(text[:4000])
        for s in constraints_in(text[:4000], limit=5):
            if s not in [x for x, _ in found]:
                found.append((s, len(replies)))
    elif m.get("type") == "assistant" and text.strip():
        last_assistant = clean(text, 700)
        replies.append(text)
constraints = own_words(found, replies)

# The user said not to keep this chat ("don't save this chat to memory"): no note, whatever else it holds.
if no_save:
    run.done(decision="skipped_no_save", prompts=len(prompts))
    sys.exit(0)

# A handoff is worth its tokens only if the session actually went somewhere, or if it left a standing
# instruction behind. Length alone is a weak proxy; a captured constraint is direct evidence of value,
# so a one-prompt session that said "don't change the original code" is kept and a four-prompt Q&A is
# not. Filtering here means the cost of a worthless note is never paid: not stored, not embedded, not
# ranked ahead of a lesson for an injection slot.
MIN_PROMPTS = 5
run.set(prompts=len(prompts), constraints=len(constraints))
if not prompts or (len(prompts) < MIN_PROMPTS and not constraints):
    run.done(decision="skipped_thin", min_prompts=MIN_PROMPTS)
    sys.exit(0)
# Filed under the project the session worked in (the files it touched), not the folder the terminal opened in:
# a session opened in mobile-app that spent the day in memex wrote its handoffs to repo:mobile-app (2026-10-08).
roots = work_roots(touched)
where = roots[0] if roots else cwd
primary = repo_for(where)
also = list(dict.fromkeys(repo_for(r) for r in roots[1:] if repo_for(r) != primary))[:2]   # by project, not checkout
run.set(scope_from="touched" if roots else "cwd", also=also or None)
body = {
    "scope": f"{primary},{org_for(where)}",
    "ttl_days": 2,
    "tags": ["auto", "handoff"],
    "text": f"Handoff written at {reason} ({len(prompts)} prompts)."
            + (f" Also worked in: {', '.join(also)}." if also else "") + "\nRECENT ASKS:\n"
            + "\n".join(f"  - {p}" for p in prompts[-8:])
            + (f"\nLAST REPORT: {last_assistant}" if last_assistant else ""),
    "constraints": constraints[-6:],
    "session_id": payload.get("session_id") or "",
    "hook": "write_handoff",
}
note_id = ""
try:
    req = urllib.request.Request(SERVER + "/note", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    note_id = json.loads(urllib.request.urlopen(req, timeout=8).read().decode()).get("id", "")
    run.set(decision="written", note_id=note_id[:8] or None, note_chars=len(body["text"]))
except Exception as e:
    run.set(decision="write_failed", error=f"{type(e).__name__}: {e}"[:200])

# Hand the raw note to the local model to be rewritten into constraints/decisions/artifacts/next, in a
# detached process. The hook has a timeout and the model does not; if it never finishes, the raw note
# stands and nothing is lost.
# Off by default: the local model is a background nicety, and the raw note is already useful. Set
# LESSONS_LOCAL_LLM=1 to have session notes rewritten into constraints/decisions/artifacts/next.
if note_id and os.environ.get("LESSONS_LOCAL_LLM") == "1":
    try:
        import subprocess
        subprocess.Popen(
            [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools",
                                          "upgrade_note.py"), note_id, body["scope"], path],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
            start_new_session=True)
    except Exception:
        pass

run.done(local_llm_upgrade=bool(note_id and os.environ.get("LESSONS_LOCAL_LLM") == "1"))
