#!/usr/bin/env python3
"""Look memory up again when a session's work changes phase (PreToolUse) or a command fails (PostToolUse).

    pre    Edit/Write/Bash: a phase start (phases.detect): first edit in a repo, commit, push, PR, deploy, gcloud...
    fail   Bash, on PostToolUseFailure: the failure line (phases.failure), once per distinct error
    post   the same from PostToolUse, for payloads that carry an exit code (Bash's do not)

The selector reads the user's latest ask plus the moment, and returns up to 3 memories this session has not been
shown (start block, prompt hook, action rules, earlier phases).

LESSONS_PHASE_MODE:
    shadow (default)  log what would be shown; nothing reaches the session. The work runs in a detached child, so
                      the tool call is not delayed by a second.
    on                show the memories as context beside the call (the prompt hook's seen file is updated)
    off               nothing
Fails open: any error allows the call and shows nothing.
"""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import phases  # noqa: E402

MODE = os.environ.get("LESSONS_PHASE_MODE", "shadow")
STATE = os.environ.get("LESSONS_HOOK_STATE_DIR") or os.path.join(os.path.dirname(HERE), "state")
MAX_PHASES = 15          # selector calls per session for phase starts
MAX_FAILURES = 6         # and for failures
TIMEOUT = 2.5            # "on" mode waits this long at most; PreToolUse allows 5s and the path guard needs some


def key(session: str) -> str:
    return hashlib.sha1((session or "nosession").encode()).hexdigest()[:16]


def state_path(session: str) -> str:
    return os.path.join(STATE, "phase", key(session) + ".json")


def load_state(session: str) -> dict:
    try:
        with open(state_path(session)) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"phases": [], "failures": [], "shown": [], "start_ids": None, "calls": 0, "capped": []}


def save_state(session: str, st: dict) -> None:
    try:
        os.makedirs(os.path.dirname(state_path(session)), exist_ok=True)
        tmp = state_path(session) + f".{os.getpid()}"
        with open(tmp, "w") as fh:
            json.dump(st, fh)
        os.replace(tmp, state_path(session))
    except OSError:
        pass


def seen_ids(session: str) -> set[str]:
    """What the prompt hook and action rules already delivered (their shared seen file)."""
    try:
        with open(os.path.join(STATE, "seen", key(session))) as fh:
            return {x[:8] for x in fh.read().split()}
    except OSError:
        return set()


def read_transcript(path: str) -> tuple[str, set[str]]:
    """(the latest human ask, ids of the session-start block). The start block is read from the head, the ask
    from the tail; transcripts reach several MB."""
    ask, start = "", set()
    try:
        with open(path, "rb") as fh:
            head = fh.read(300_000).decode("utf-8", "ignore")
            m = head.find("# Memories from past sessions")
            if m >= 0:
                start = set(re.findall(r"- \[([0-9a-f]{8})-", head[m:m + 120_000]))
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 400_000))
            tail = fh.read().decode("utf-8", "ignore").splitlines()[1:]
        for ln in tail:
            try:
                d = json.loads(ln)
            except ValueError:
                continue
            if d.get("type") != "user" or d.get("isSidechain"):
                continue
            c = (d.get("message") or {}).get("content")
            if isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
                continue
            t = c if isinstance(c, str) else " ".join(b.get("text", "") for b in c or [] if isinstance(b, dict))
            if t.strip() and not t.lstrip().startswith(("<", "Stop hook", "[Request interrupted", "Caveat")):
                ask = t
    except OSError:
        pass
    return ask, start


def where(tool: str, inp: dict, cwd: str) -> str:
    try:
        import action_rules
        return action_rules.where(tool, inp, cwd)
    except Exception:  # noqa: BLE001
        return cwd


def decide(event: str, payload: dict) -> dict | None:
    """What to look up for this call, or None. Updates nothing."""
    tool, inp = payload.get("tool_name") or "", payload.get("tool_input") or {}
    cwd = payload.get("cwd") or os.getcwd()
    from scopes import org_for, repo_for
    place = where(tool, inp, cwd)
    repo = repo_for(place)
    scope = f"{repo},{org_for(place)}"
    if event == "pre":
        hit = phases.detect(tool, inp, repo.replace("repo:", ""))
        if not hit:
            return None
        return {"kind": "phase", "phase": hit[0], "what": hit[1], "detail": inp.get("command") or inp.get("file_path") or "",
                "scope": scope}
    if event in ("post", "fail") and tool == "Bash":
        # PostToolUseFailure ("fail") fires only for failed calls; its payload is undocumented, so read whatever
        # carries the output (tool_response or error). PostToolUse sends no exit code for Bash (2026-09-14).
        resp = payload.get("tool_response") or payload.get("error") or payload.get("tool_error") or ""
        line = phases.failure(resp, event == "fail" or bool(payload.get("is_error")), inp.get("command") or "")
        if not line:
            return None
        return {"kind": "failure", "phase": "failure:" + phases.signature(line), "line": line,
                "detail": inp.get("command") or "", "scope": scope}
    return None


def work(event: str, payload: dict) -> str:
    """Look up and record; returns the text to show ("" for nothing)."""
    from hooklog import Run
    import server_auth
    run = Run("phase_recall", payload)
    sess = payload.get("session_id") or ""
    d = decide(event, payload)
    if not d or not sess:
        return ""
    st = load_state(sess)
    done_key = "phases" if d["kind"] == "phase" else "failures"
    cap = MAX_PHASES if d["kind"] == "phase" else MAX_FAILURES
    if d["phase"] in st[done_key]:
        return ""
    if len(st[done_key]) >= cap:
        # Log the cap once per kind and remember it: main() then drops later calls without spawning a child.
        # Before 2026-09-19 nothing was recorded here, so every Edit/Write/Bash call for the rest of a capped
        # session spawned a detached python process whose only outcome was another skipped_cap line (25 of the
        # 63 phase_recall runs on 2026-09-18).
        first = d["kind"] not in st.get("capped", [])
        if first:
            st.setdefault("capped", []).append(d["kind"])
            save_state(sess, st)
            run.done(decision="skipped_cap", kind=d["kind"], phase=d["phase"], mode=MODE)
        return ""
    st[done_key].append(d["phase"])
    ask, start = read_transcript(payload.get("transcript_path") or "")
    if st.get("start_ids") is None:
        st["start_ids"] = sorted(start)
    exclude = sorted(set(st["start_ids"]) | seen_ids(sess) | set(st["shown"]))
    situation = (phases.situation(ask, d["what"], d["detail"]) if d["kind"] == "phase"
                 else phases.failure_situation(ask, d["detail"], d["line"]))
    save_state(sess, st)                      # claim the phase before the slow call, so a parallel call skips it
    t0 = time.time()
    try:
        req = urllib.request.Request(server_auth.SERVER + "/phase", data=json.dumps({
            "session_id": sess, "hook": "phase_recall", "account": run.rec.get("account"), "scope": d["scope"],
            "situation": situation, "kind": d["kind"], "phase": d["phase"], "exclude": exclude,
            "shadow": MODE != "on"}).encode(), headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=TIMEOUT if MODE == "on" else 25) as r:
            res = json.loads(r.read().decode())
    except Exception as e:  # noqa: BLE001
        run.done(decision="server_error", kind=d["kind"], phase=d["phase"], mode=MODE, error=f"{type(e).__name__}: {e}"[:200])
        return ""
    ids = [i[:8] for i in res.get("ids") or []]
    st = load_state(sess)
    st["shown"] = sorted(set(st["shown"]) | set(ids))
    save_state(sess, st)
    run.done(decision=("would_show" if MODE != "on" else "shown") if ids else "nothing", kind=d["kind"], phase=d["phase"],
             mode=MODE, ids=ids or None, failure_line=d.get("line"), selector_ms=round((time.time() - t0) * 1000),
             ask_chars=len(ask), excluded=len(exclude))
    if MODE == "on" and ids:
        try:
            with open(os.path.join(STATE, "seen", key(sess)), "a") as fh:
                fh.write("".join(i + "\n" for i in res.get("ids") or []))
        except OSError:
            pass
        return res.get("text") or ""
    return ""


def main() -> int:
    if MODE == "off":
        return 0
    event = sys.argv[1] if len(sys.argv) > 1 else "pre"
    if len(sys.argv) > 2 and sys.argv[2] == "--child":
        try:
            work(event, json.load(sys.stdin))
        except Exception:  # noqa: BLE001
            pass
        return 0
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
    except ValueError:
        return 0
    if event in ("post", "fail") and MODE != "on":
        # learn the real PostToolUse shape once per session: failure detection reads an exit code if one is sent
        st0 = load_state(payload.get("session_id") or "")
        if not st0.get("keys_logged_" + event):
            st0["keys_logged_" + event] = True
            save_state(payload.get("session_id") or "", st0)
            tr = payload.get("tool_response")
            from hooklog import Run
            Run("phase_recall", payload).done(decision="payload_shape", keys=sorted(payload.keys()),
                                              response_keys=sorted(tr.keys()) if isinstance(tr, dict) else type(tr).__name__)
    d = decide(event, payload)
    if d is None:                             # cheap: most calls start no phase and fail nothing
        return 0
    st = load_state(payload.get("session_id") or "")
    if d["phase"] in st["phases"] + st["failures"]:
        return 0
    if d["kind"] in st.get("capped", []):     # cap already reached and logged: nothing to spawn a child for
        return 0
    if MODE != "on":
        p = subprocess.Popen([sys.executable, os.path.abspath(__file__), event, "--child"], stdin=subprocess.PIPE,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        p.stdin.write(raw.encode())
        p.stdin.close()
        return 0
    text = work(event, payload)
    if text:
        name = {"pre": "PreToolUse", "post": "PostToolUse", "fail": "PostToolUseFailure"}[event]
        print(json.dumps({"hookSpecificOutput": {"hookEventName": name, "additionalContext": text}}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001  a broken recall must never block a tool call
        sys.exit(0)
