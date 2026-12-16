#!/usr/bin/env python3
"""UserPromptSubmit hook, two jobs, both cheap and usually silent.

1. Guardrails: when the prompt is about to do something risky, or names a repo this session did not
   start in, inject the few memories that bear on it. Session-start injection is long gone by prompt 100.
2. Constraint capture: a sentence like "don't run it", "read-only", "answer first", "use the checkout at
   X" is stored verbatim as a short-lived note, because compaction drops exactly these first.
"""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import hashlib
import json
import os
import re
import signal
import sys
import time
import urllib.request

try:  # a closed stdout must not turn into a traceback
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
except (AttributeError, ValueError):
    pass

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from patterns import RISK, constraints_in  # noqa: E402
import budget  # noqa: E402  an oversized block reaches the model as a 2KB preview, so print what fits
from scopes import dirs_in, mentioned_scopes, org_for, repo_for, work_roots  # noqa: E402
import server_auth  # noqa: E402  adds this device's token to memory-server requests

SERVER = server_auth.SERVER          # LESSONS_SERVER; the token for it is added by server_auth

# Machine-generated turns: CI monitors, task notifications, hook and tool text. Measured 2026-09-09:
# 25 of 37 prompt-time injections that day fired on these, and the top match was a stale handoff note
# 21 times and a Gmail push-notification lesson 15 times (matched on the word "notification" alone).
# None of it was addressed to a person and none of it could act on a guardrail.
MACHINE = re.compile(r"^\s*<(task-notification|ci-monitor-event|scheduled-task|system-reminder|local-command|"
                     r"command-name|command-message|bash-input|bash-stdout|user-prompt-submit-hook|agent-message)\b", re.I)
# agent-message added 2026-09-28: a subagent's report (the memory picker's own answer among them) arrives as a prompt,
# and treated as a new task it asked for another picker spawn and stopped the next tool call twice.
# scheduled-task added 2026-09-10: the daily memory review's own prompt tripped the guardrail and got the
# migration-collision and Greptile memories injected into a job that was reviewing the memory store.


def seen_path(session_id: str) -> str:
    """Per-session record of memory ids already injected, so the same one is never paid for twice."""
    d = os.path.join(os.environ.get("LESSONS_HOOK_STATE_DIR") or os.path.expanduser("~/.memex/memex/state"), "seen")
    os.makedirs(d, exist_ok=True)
    cutoff = time.time() - 7 * 86400          # these are per-session and tiny; do not let them pile up
    try:
        for name in os.listdir(d):
            f = os.path.join(d, name)
            if os.path.getmtime(f) < cutoff:
                os.remove(f)
    except OSError:
        pass
    key = hashlib.sha1((session_id or "nosession").encode()).hexdigest()[:16]
    return os.path.join(d, key)


def drop_seen(block: str, path: str) -> str:
    """Remove records this session has already been shown; returns '' if nothing new is left.

    Works section by section (each starts with "## "). It used to split the whole block on items, so a section
    heading travelled with the item before it: deduping that item deleted the next heading too, and on
    2026-09-10 six unrelated memories appeared under "From memory, before you act". A section that never had
    items (guidance text) is kept; one whose items were all seen is dropped whole."""
    try:
        already = set(open(path).read().split()) if os.path.exists(path) else set()
    except OSError:
        already = set()
    sections = re.split(r"\n(?=## )", block.strip())
    kept_sections, new_ids = [], []
    for sec in sections:
        parts = re.split(r"\n(?=- \[)", sec)
        head, items = parts[0], parts[1:]
        if not items:
            kept_sections.append(sec)
            continue
        fresh = []
        for it in items:
            m = re.match(r"- \[([0-9a-f-]{8,})\]", it)
            mid = m.group(1) if m else None
            if mid and mid in already:
                continue
            if mid:
                new_ids.append(mid)
            fresh.append(it)
        if fresh:
            kept_sections.append(head + "\n" + "\n".join(fresh))
    if not new_ids:
        # guidance alone is not worth interrupting for, except the selector-down sections: the server already sends
        # those once per session per outage, and dropping them would leave the session with no memory at all
        keep = [sec for sec in kept_sections
                if sec.startswith(("## Memory selector is", "## The memory selector did not answer"))]
        return "\n\n".join(keep)
    try:
        with open(path, "a") as fh:
            fh.write("\n".join(new_ids) + "\n")
    except OSError:
        pass
    return "\n\n".join(kept_sections)


FULL_ID = re.compile(r"\[([0-9a-f]{8})-[0-9a-f]{4}-")
PICKS = re.compile(r"INDEX: \d+ memories((?:\\n\s*[-*]?\s*`?[0-9a-f]{8}`?:)[^\"]*)")
PICK_ID = re.compile(r"\\n\s*[-*]?\s*`?([0-9a-f]{8})`?:")


def known_ids(transcript: str, seen_file: str) -> list[str]:
    """8-char ids of every memory this session already has in full: printed by a hook, returned by lessons_get or
    recall, or picked by the memory picker. Read from the transcript incrementally (an offset file beside the seen
    file), at most the last 8 MB on first read. The server uses them to ask for a picker spawn only when a prompt could
    bring something new (server.picker_news)."""
    ctx, off_file = seen_file + ".ctx", seen_file + ".off"
    try:
        known = set(open(ctx).read().split())
    except OSError:
        known = set()
    try:
        off = int(open(off_file).read().strip() or 0)
    except (OSError, ValueError):
        off = 0
    try:
        size = os.path.getsize(transcript)
        if off > size:
            off = 0
        off = max(off, size - 8_000_000)
        with open(transcript, "rb") as fh:
            fh.seek(off)
            chunk = fh.read(size - off).decode("utf-8", "ignore")
        new = set(FULL_ID.findall(chunk))
        for m in PICKS.finditer(chunk):
            new |= set(PICK_ID.findall(m.group(1)))
        if new - known:
            with open(ctx, "a") as fh:
                fh.write("\n".join(sorted(new - known)) + "\n")
        with open(off_file, "w") as fh:
            fh.write(str(size))
        known |= new
    except OSError:
        pass
    try:
        known |= {i[:8] for i in open(seen_file).read().split()}
    except OSError:
        pass
    return sorted(known)


SELECTOR_HEADS = ("## Memory selector is", "## The memory selector did not answer")


def fit_keeping_selector(block: str) -> str:
    """budget.fit, except the selector-down section is kept whole and the memory items make room for it. It comes
    last, so plain fit() dropped it first: on 2026-10-13 a prompt lost its "spawn the memory picker" section to five
    memory items, leaving the session without its picks for that prompt."""
    secs = re.split(r"\n(?=## )", (block or "").strip()) if (block or "").strip() else []
    keep = "\n\n".join(x for x in secs if x.startswith(SELECTOR_HEADS))
    rest = "\n\n".join(x for x in secs if not x.startswith(SELECTOR_HEADS))
    if not keep:
        return budget.fit(rest)
    head = budget.fit(rest, max(1500, budget.DEFAULT - budget.size(keep) - 2)) if rest else ""
    return "\n\n".join(x for x in (head, keep) if x)


WHERE: dict = {}      # filled by session_context(): the folder and branch the session is really working in


def session_context(cwd: str, transcript: str, current: str) -> str:
    """What a short prompt refers to. "push it" alone matches any push-shaped memory; "push it" from the
    monorepo on a feature branch, right after "fix the lint error in the api service", matches one.

    Repo and branch are read live (never from memory). The transcript is read from its tail only: these files
    reach several MB and this runs before every prompt."""
    import collections
    import subprocess

    def git(d: str, *args: str) -> str:
        try:
            return subprocess.run(["git", "-C", d, *args], capture_output=True, text=True, timeout=1).stdout.strip()
        except Exception:
            return ""

    parts = []
    asks, reply, touched = [], "", collections.Counter()
    try:
        with open(transcript, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 400_000))
            tail = fh.read().decode("utf-8", "ignore").splitlines()[1:]
        for ln in tail:
            try:
                d = json.loads(ln)
            except Exception:
                continue
            m = d.get("message")
            if not isinstance(m, dict):
                continue
            c = m.get("content")
            if isinstance(c, list):
                # Where the work actually is: the files this session reads and edits. The terminal directory
                # is weak evidence; on 2026-09-10 a session opened in one repo spent its day in another.
                touched.update(dirs_in(c))
            t = c if isinstance(c, str) else " ".join(b.get("text", "") for b in c
                                                       if isinstance(b, dict) and b.get("type") == "text")
            t = " ".join((t or "").split())
            if not t:
                continue
            if d.get("type") == "user" and not MACHINE.match(t) and "From memory, before you act" not in t \
                    and not t.startswith("Stop hook") and t != " ".join(current.split()):
                asks.append(t[:180])
            elif d.get("type") == "assistant":
                reply = t
    except Exception:
        pass
    term = git(cwd, "rev-parse", "--show-toplevel")
    roots = work_roots(touched)
    work = roots[0] if roots else ""
    WHERE.update({"root": work or term or "", "cwd": cwd})
    if WHERE["root"]:
        WHERE["branch"] = git(WHERE["root"], "rev-parse", "--abbrev-ref", "HEAD")
    if work and work != term:
        br = git(work, "rev-parse", "--abbrev-ref", "HEAD")
        parts.append(f"working in (from files this session touched): {os.path.basename(work)}"
                     + (f", branch {br}" if br else ""))
        parts.append(f"terminal opened in: {os.path.basename(term or cwd)} (not the project being worked on)")
    else:
        root = work or term
        br = git(root, "rev-parse", "--abbrev-ref", "HEAD") if root else ""
        label = "working in" if work else "terminal opened in (no files touched yet)"
        parts.append(f"{label}: {os.path.basename(root or cwd)}" + (f", branch {br}" if br else ""))
    if asks:
        parts.append("recent asks: " + " | ".join(asks[-3:]))
    if reply:
        parts.append("last reply ended: ..." + reply[-280:])
    return "\n".join(parts)


def post(path: str, body: dict, timeout: float = 5.0) -> str:
    req = urllib.request.Request(SERVER + path,
                                 data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode()


def capture_enabled() -> bool:
    """Constraint capture is on unless this machine's config/hooks.json says {"constraint_capture": false} or the
    environment sets MEMEX_CONSTRAINT_CAPTURE=0. Off is a trial on one user's machines (2026-12-16): compaction
    summaries were found to keep 94% of typed constraints, and captured notes reach other sessions."""
    env = os.environ.get("MEMEX_CONSTRAINT_CAPTURE")
    if env is not None:
        return env.strip().lower() not in ("0", "false", "off", "no")
    try:
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "hooks.json")
        with open(path, encoding="utf-8") as fh:
            return json.load(fh).get("constraint_capture", True) is not False
    except (OSError, ValueError, AttributeError):
        return True


def prompt_source(text: str) -> str:
    """Where a prompt came from, as a label for the diagnostic log (diag.py): never the text itself."""
    t = (text or "").lstrip()
    m = MACHINE.match(t)
    if m:
        return m.group(1).lower()
    if t.startswith("<cross-session-message"):
        return "cross_session"
    if t.startswith("/"):
        return "slash_command"
    if "<pasted_content" in t:
        return "typed_with_paste"
    if t.startswith("<"):
        return "other_tagged"
    return "typed"


if __name__ == "__main__":
    from hooklog import Run, preview
    try:
        payload = json.load(sys.stdin)
    except Exception:
        raise SystemExit(0)
    run = Run("user_prompt", payload)
    text = (payload.get("prompt") or "").strip()
    cwd = payload.get("cwd") or os.getcwd()
    sess = payload.get("session_id") or ""
    run.set(**preview(text), prompt_source=prompt_source(text))
    if not text or len(text) > 20000:
        run.done(decision="skipped_empty_or_too_long")
        raise SystemExit(0)
    m = MACHINE.match(text)
    if m:                            # not a person asking for anything
        run.done(decision="skipped_machine", machine_tag=m.group(1))
        raise SystemExit(0)
    scope = f"{repo_for(cwd)},{org_for(cwd)}"
    extra = [s for s in mentioned_scopes(text) if s not in scope.split(",")]
    risk = RISK.search(text)
    run.set(scope=scope, risk_match=risk.group(0)[:60] if risk else None, extra_scopes=extra or None)

    # 1. guardrails, now on every human prompt.
    # The keyword gate that used to sit here existed because cosine was noisy. On 2026-09-10 the logs showed it
    # blocking exactly the moments memory was for: "works push it" (a repo's pre-push lesson) and "follow
    # feature implementation flow" (a feature-delivery skill) never reached the server. The selector
    # scored zero false positives on 37 cases, so the gate now only costs recall. `trigger` still records what
    # the gate would have said, because the server uses it to decide whether cosine may stand in during an
    # outage: it may for the old gated prompts, and must not for everything else.
    short = len(text) < 4                 # "ok", "yes", "no": nothing to select against
    if not short:
        try:
            ctx = session_context(cwd, payload.get("transcript_path") or "", text)
            run.set(context_chars=len(ctx))
            raw = post("/prompt", {"text": text, "scope": scope, "extra_scope": ",".join(extra),
                                   "session_id": sess, "hook": "user_prompt", "context": ctx,
                                   # copilot, codex: no memory-picker agent there, so no ask to spawn one
                                   "client": os.environ.get("MEMEX_CLIENT") or "claude-code",
                                   "seen": known_ids(payload.get("transcript_path") or "", seen_path(sess)),
                                   "account": run.rec.get("account"),
                                   "presence": {**{k: WHERE.get(k) for k in ("root", "branch", "cwd")},
                                                "account": run.rec.get("account")},
                                   "trigger": "risk" if risk else ("extra_scope" if extra else "all")},
                       timeout=24.0)      # selector may take ~20s on a cold prefix; settings.json allows 30s
            ids_in = set(re.findall(r"- \[([0-9a-f-]{8,})\]", raw))
            # The server writes the compact memory index (for a session selecting for itself while the selector is
            # down) under its /logs mount and does not know where that is on this machine; this hook does.
            here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            raw = raw.replace("{{MEMORY_INDEX_FILE}}", os.path.join(here, "logs", "memory-index.md"))
            raw = raw.replace("{{MEMORY_PICKER_FILE}}", os.path.join(here, "agents", "memory-picker.md"))
            raw = raw.replace("{{MEMORY_LOGS_DIR}}", os.path.join(here, "logs"))
            out = fit_keeping_selector(drop_seen(raw, seen_path(sess))) if raw.strip() else ""
            try:                          # a spawn of the memory picker is due: the path guard holds the next
                import picker             # acting tool call until the transcript shows it (hooks/picker.py).
                # Judged on what is printed, not on what the server sent: on 2026-10-13 the size budget cut the
                # spawn section, and the guard then stopped two calls for a spawn the session was never asked for.
                # Only in Claude Code: Copilot and Codex (loom's adapters) have no memory-picker
                # agent, so a call held until one is spawned could never go ahead.
                if (os.environ.get("MEMEX_CLIENT") or "claude-code") == "claude-code":
                    run.set(picker_due=picker.require(sess, out) or None)
            except Exception:
                pass
            ids_out = set(re.findall(r"- \[([0-9a-f-]{8,})\]", out))
            if out.strip():
                print(out)
            run.set(decision="called_prompt", server_chars=len(raw), printed_chars=len(out),
                    ids_returned=sorted(i[:8] for i in ids_in) or None,
                    ids_deduped=sorted(i[:8] for i in ids_in - ids_out) or None)
        except Exception as e:
            run.set(decision="called_prompt", prompt_error=f"{type(e).__name__}: {e}"[:200])
    else:
        run.set(decision="skipped_short")

    # 2. constraint capture (silent); a machine can turn it off in config/hooks.json (untracked)
    hits = constraints_in(text) if capture_enabled() else []
    if hits:
        try:
            # filed where the work is, not where the terminal opened (WHERE is set by session_context above)
            root = WHERE.get("root") or ""
            note_scope = f"{repo_for(root)},{org_for(root)}" if root else scope
            post("/note", {"scope": note_scope, "constraints": hits, "ttl_days": 1,
                           "tags": ["constraint", "auto"], "text": "",
                           "session_id": sess, "hook": "user_prompt"})
            run.set(constraints_captured=len(hits), capture_source=prompt_source(text))
        except Exception as e:
            run.set(constraint_error=f"{type(e).__name__}: {e}"[:200])
    run.done()
