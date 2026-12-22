#!/usr/bin/env python3
"""SessionStart hook: inject this scope's memories, then what recent sessions in this org were doing."""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import json
import os
import subprocess
import signal
import sys
import time
import urllib.parse
import urllib.request

try:  # a closed stdout must not turn into a traceback
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
except (AttributeError, ValueError):
    pass

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from scopes import org_for, repo_for  # noqa: E402
from hooklog import Run  # noqa: E402
import budget  # noqa: E402  Claude Code shows only a preview of an oversized hook block

import account  # noqa: E402
import server_auth  # noqa: E402  adds this device's token to memory-server requests

SERVER = server_auth.SERVER          # LESSONS_SERVER; the token for it is added by server_auth
OUT: list = []
OWN = ""                             # the session's own handoff, printed after the trim (budget.split_own)


def emit(text: str) -> None:
    """Collect; the whole block is trimmed to the hook budget once, at the end."""
    OUT.append(text)


HERE = os.path.dirname(os.path.abspath(__file__))
try:
    payload = json.load(sys.stdin)
except Exception:
    payload = {}
cwd = payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
scope = f"{repo_for(cwd)},{org_for(cwd)}"
run = Run("session_start", payload)
run.set(scope=scope)
sess = (payload.get("session_id") or "")

# Compaction throws away the delivered memories along with the rest of the context, but the per-session "seen" file
# remembers them, so every rule already shown becomes undeliverable for the rest of that session. The long sessions
# where that happens are exactly the ones the user has to correct twice (2026-09-18 review of 10 days of corrections).
if (payload.get("source") or "") == "compact":
    try:
        from user_prompt import seen_path          # same state dir, same hashing
        os.remove(seen_path(sess))
        run.set(seen_reset="compact")
    except FileNotFoundError:
        run.set(seen_reset="compact_nothing_seen")
    except Exception as e:  # noqa: BLE001  never fail a session start over bookkeeping
        run.set(seen_reset_error=f"{type(e).__name__}: {e}"[:120])

try:
    url = SERVER + "/context?" + urllib.parse.urlencode(
        {"scope": scope, "session": sess, "hook": "session_start", "account": run.rec.get("account") or ""})
    t = time.perf_counter()
    with urllib.request.urlopen(url, timeout=4) as r:
        body = r.read().decode()
    body, OWN = budget.split_own(body)      # printed after the trim, never cut by it
    emit(body)
    run.set(own_handoff_chars=len(OWN) or None)
    run.set(context_chars=len(body), context_tok_est=len(body) // 4,
            context_ms=round((time.perf_counter() - t) * 1000))
except Exception as e:
    # store down: a session without memories is fine, a session that fails to start is not
    run.set(context_error=f"{type(e).__name__}: {e}"[:200])

# The picker agent carries the index snapshot /context just made sure of, so its spawns share the prompt cache.
try:
    sys.path.insert(0, os.path.join(HERE, "..", "tools"))
    import picker_agent  # noqa: E402
    run.set(picker_agent=picker_agent.install())
except Exception as e:  # noqa: BLE001
    run.set(picker_agent_error=f"{type(e).__name__}: {e}"[:200])

# Once a day, sweep memory that has gone stale. Cheap, and the store has to shrink as well as grow.
try:
    with urllib.request.urlopen(SERVER + "/presence?" + urllib.parse.urlencode({"session": sess}),
                                timeout=3) as r:
        board = r.read().decode()
    try:
        mine = account.render(account.detect(cwd))
    except Exception as e:  # noqa: BLE001
        mine = ""
        run.set(account_error=f"{type(e).__name__}: {e}"[:200])
    if board.strip() or mine:
        emit("\n## Sessions\n\n" + (mine + "\n\n" if mine else "") + board)
    run.set(presence_lines=board.count("\n"))
except Exception as e:
    run.set(presence_error=f"{type(e).__name__}: {e}"[:200])

STAMP = os.path.join(HERE, "..", ".last_gc")
try:
    last = os.path.getmtime(STAMP) if os.path.exists(STAMP) else 0
    if time.time() - last > 20 * 3600:
        req = urllib.request.Request(SERVER + "/gc",
                                     data=json.dumps({"dry_run": False, "session_id": sess,
                                                      "hook": "session_start"}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=20) as r:
            gc = json.loads(r.read().decode())
        open(STAMP, "w").write(json.dumps(gc))
        run.set(gc_ran=True, gc_actions=gc.get("total_actions"))
        if gc.get("total_actions"):
            parts = [f"{len(v)} {k.replace('_', ' ')}" for k, v in gc.items() if isinstance(v, list) and v]
            emit(f"\n_Memory upkeep: {', '.join(parts)}._\n")
except Exception as e:
    run.set(gc_error=f"{type(e).__name__}: {e}"[:200])

try:
    out = subprocess.run([sys.executable, os.path.join(HERE, "..", "tools", "recent_sessions.py"),
                          cwd, "48", org_for(cwd), payload.get("session_id", "")],
                         capture_output=True, text=True, timeout=15)
    if out.stdout.strip():
        emit(out.stdout)
    run.set(recent_sessions_chars=len(out.stdout or ""))
except Exception as e:
    run.set(recent_sessions_error=f"{type(e).__name__}: {e}"[:200])

# A daily review lands in reports/. Announce it once, headline only: the point is that the user sees it
# exists, not that every session pays for the whole thing.
try:
    rep = os.path.join(HERE, "..", "reports", "latest.md")
    seen = os.path.join(HERE, "..", ".last_report_seen")
    if os.path.exists(rep):
        stamp = open(seen).read().strip() if os.path.exists(seen) else ""
        mtime = str(int(os.path.getmtime(rep)))
        if stamp != mtime:
            head = [l for l in open(rep).read().splitlines() if l.startswith("# ")]
            open(seen, "w").write(mtime)
            emit(f"\n_New memory review: {head[0][2:] if head else 'reports/latest.md'} "
                  f"(`cat ~/.memex/memex/reports/latest.md`)._\n")
            run.set(report_announced=True)
except Exception:
    pass
# Everything above went into OUT. Print it once, trimmed to what Claude Code will actually show the model: an
# oversized block is persisted to a file and replaced by a ~2,000-byte preview, which on 2026-09-18 meant four
# sessions started with 2,194 visible bytes of a 62,000-byte block and not one standing rule among them.
block = budget.fit("\n".join(x for x in OUT if x and x.strip()))
if OWN:
    block = (block + "\n\n" + OWN).strip()
run.set(collected_chars=sum(len(x) for x in OUT), printed_chars=len(block), printed_cut="did not fit" in block)
run.done()
sys.stdout.write(block + "\n")
