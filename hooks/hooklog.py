"""Event log for the hooks, written on the host.

The server can only log what reaches it. Most of what went wrong on 2026-09-09 never did: a prompt hook that
decided not to fire, a handoff skipped as too thin, a Stop hook blocking a report. Those decisions are made
here, so they are logged here. This file is also the only witness when the server itself is down.

One JSON line per hook run in ~/.memex/memex/logs/hooks.jsonl. Never raises.
"""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import datetime as dt
import hashlib
import json
import os
import time

LOG_DIR = os.environ.get("LESSONS_HOOK_LOG_DIR") or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")
LOG_FILE = os.path.join(LOG_DIR, "hooks.jsonl")
MAX_BYTES = 10 * 1024 * 1024


def preview(text: str | None, n: int = 160) -> dict:
    t = text or ""
    return {"text_preview": " ".join(t.split())[:n], "text_len": len(t),
            "text_sha1": hashlib.sha1(t.encode("utf-8", "ignore")).hexdigest()[:12]}


class Run:
    """r = Run("user_prompt", payload); r.set(decision="skipped_machine"); r.done()"""

    def __init__(self, hook: str, payload: dict | None = None):
        p = payload or {}
        self.t0 = time.perf_counter()
        self.rec = {"hook": hook, "session": (p.get("session_id") or "")[:12] or None,
                    "cwd": p.get("cwd"), "source": p.get("source") or p.get("trigger") or p.get("hook_event_name")}
        try:                                  # which Claude account ran this hook (~2ms, see account.py)
            from account import whoami
            self.rec["account"] = whoami(p.get("cwd"))
        except Exception:  # noqa: BLE001
            pass

    def set(self, **kw) -> None:
        self.rec.update({k: v for k, v in kw.items() if v is not None})

    def done(self, **kw) -> None:
        self.set(**kw)
        self.rec["ms"] = round((time.perf_counter() - self.t0) * 1000)
        self.rec["ts"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")
        try:
            os.makedirs(LOG_DIR, exist_ok=True)
            if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > MAX_BYTES:
                os.replace(LOG_FILE, LOG_FILE + ".1")
            rec = {"ts": self.rec.pop("ts"), **self.rec}
            with open(LOG_FILE, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, default=str) + "\n")
        except Exception:
            return
        try:                                  # the shareable copy (diag.py, repo root)
            import sys
            root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            if root not in sys.path:
                sys.path.append(root)
            import diag
            diag.record("hooks", LOG_DIR, rec)
        except Exception:  # noqa: BLE001
            pass
