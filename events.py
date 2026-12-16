"""Structured event log for the lessons server.

Why this exists: on 2026-09-10 the question "do sessions actually use the selector" could only be answered
by reverse-engineering transcripts, because cosine results happen to print `match 0.xx` and selector
results do not. That is not observability, it is archaeology. Every route, every MCP tool, and the
retrieval internals now write one JSON line per event.

    {"ts": "...", "event": "tool.lessons_recall", "ms": 512, "ok": true, "path": "selector", "ids": [...]}

A `span` times a unit of work and emits one line when it ends, merging whatever inner code attached with
`note(...)`. That is how a recall that went selector -> outage -> cosine records all three facts on one
line instead of three lines nobody can join.

Text fields are redacted and truncated before they are written; a sha1 of the full text is kept so the
same prompt can be matched across events without storing it.

Logs go to $LESSONS_LOG_DIR/events.jsonl (bind-mounted to ~/.memex/memex/logs on the host), rotated
by size. Never raises: a logging failure must not become a tool failure.
"""
from __future__ import annotations

import contextvars
import datetime as dt
import hashlib
import json
import logging
import os
import threading
import time

LOG_DIR = os.environ.get("LESSONS_LOG_DIR", "/logs")
LOG_FILE = os.path.join(LOG_DIR, "events.jsonl")
MAX_BYTES = int(os.environ.get("LESSONS_LOG_MAX_BYTES", str(20 * 1024 * 1024)))
KEEP = int(os.environ.get("LESSONS_LOG_KEEP", "5"))
PREVIEW = 240

_log = logging.getLogger("lessons.events")
_lock = threading.Lock()
_ctx: contextvars.ContextVar[dict | None] = contextvars.ContextVar("lessons_event_ctx", default=None)
_redact = lambda s: s  # noqa: E731  replaced by set_redactor() once server.py has its patterns loaded


def set_redactor(fn) -> None:
    global _redact
    _redact = fn


def text_fields(name: str, text: str | None) -> dict:
    """preview + length + hash, never the whole thing."""
    t = text or ""
    return {f"{name}_preview": _redact(" ".join(t.split()))[:PREVIEW], f"{name}_len": len(t),
            f"{name}_sha1": hashlib.sha1(t.encode("utf-8", "ignore")).hexdigest()[:12]}


def _rotate() -> None:
    try:
        if os.path.getsize(LOG_FILE) < MAX_BYTES:
            return
    except OSError:
        return
    for i in range(KEEP - 1, 0, -1):
        src, dst = f"{LOG_FILE}.{i}", f"{LOG_FILE}.{i + 1}"
        if os.path.exists(src):
            os.replace(src, dst)
    os.replace(LOG_FILE, f"{LOG_FILE}.1")


def emit(event: str, **fields) -> None:
    rec = {"ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds"), "event": event}
    rec.update({k: v for k, v in fields.items() if v is not None})
    try:
        line = json.dumps(rec, default=str, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        line = json.dumps({"ts": rec["ts"], "event": event, "log_error": "unserializable fields"})
    try:
        with _lock:
            os.makedirs(LOG_DIR, exist_ok=True)
            _rotate()
            with open(LOG_FILE, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except Exception as e:  # noqa: BLE001
        _log.warning("event log write failed: %s", e)
    try:                                    # the shareable copy: counts, labels, ids and hashed names only
        import diag
        diag.record("server", LOG_DIR, rec)
    except Exception:  # noqa: BLE001
        pass
    # a compact echo so `docker logs` tells the same story
    short = {k: rec[k] for k in ("ms", "ok", "path", "reason", "error", "n", "ids") if k in rec}
    _log.info("%s %s", event, json.dumps(short, default=str) if short else "")


def note(**fields) -> None:
    """Attach facts to the enclosing span. Outside a span this is a no-op."""
    c = _ctx.get()
    if c is not None:
        c.update({k: v for k, v in fields.items() if v is not None})


def current() -> dict:
    return dict(_ctx.get() or {})


class span:
    """with span("tool.lessons_recall", scope=...): ...  -> one line with ms, ok, error and every note()."""

    def __init__(self, event: str, **fields):
        self.event, self.fields = event, fields

    def __enter__(self):
        self.t0 = time.perf_counter()
        self.parent = _ctx.get()
        self.data = dict(self.fields)
        self.token = _ctx.set(self.data)
        return self

    def __exit__(self, exc_type, exc, tb):
        _ctx.reset(self.token)
        self.data["ms"] = round((time.perf_counter() - self.t0) * 1000)
        self.data["ok"] = exc is None and not self.data.get("error")
        if exc is not None:
            self.data["error"] = f"{exc_type.__name__}: {exc}"[:500]
        emit(self.event, **self.data)
        return False
