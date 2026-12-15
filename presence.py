"""Which Claude account and device each live session's prompts come from, so lesson_feedback can record the account a
report came from (tools and config differ between accounts, and a contradiction may hold only in one).

Set from every human prompt (/prompt), removed at SessionEnd, forgotten after STALE_S. Who else is working where is
loom's session board, not memory's.
"""
from __future__ import annotations

import json
import os
import threading
import time

STORE = os.environ.get("LESSONS_PRESENCE_FILE", "/data/presence.json")
STALE_S = float(os.environ.get("LESSONS_PRESENCE_STALE", str(30 * 60)))

_mu = threading.Lock()
_s: dict = {}
_loaded = False


def same_session(a: str | None, b: str | None) -> bool:
    """Ids arrive at different lengths (a hook sends 12 chars, a model passes 8, 12 or a full UUID): the same session
    when one is a prefix of the other over at least 8 characters."""
    if not a or not b:
        return False
    a, b = a.strip().lower(), b.strip().lower()
    n = min(len(a), len(b))
    return n >= 8 and a[:n] == b[:n]


def _load() -> None:
    global _loaded, _s
    if not _loaded:
        _loaded = True
        try:
            with open(STORE) as fh:
                _s = json.load(fh)
        except (OSError, ValueError):
            _s = {}


def _save() -> None:
    try:
        tmp = STORE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(_s, fh)
        os.replace(tmp, STORE)
    except OSError:
        pass


def _find(session: str) -> str | None:
    if session in _s:
        return session
    return next((k for k in _s if same_session(k, session)), None)


def update(session: str, *, account: str | None = None, device: str | None = None, **_ignored) -> dict:
    """Record the session's account and device. Older hooks also send root, branch, cwd and the prompt; those were the
    session board's and are ignored here."""
    now = time.time()
    with _mu:
        _load()
        e = _s.setdefault(_find(session) or session, {"session": session})
        e["updated"] = now
        if account:
            e["account"] = account
        if device:
            e["device"] = device
        for k in [k for k, v in _s.items() if now - v.get("updated", 0) > STALE_S]:
            _s.pop(k)
        _save()
        return dict(e)


def get(session: str) -> dict | None:
    with _mu:
        _load()
        k = _find(session)
        return dict(_s[k]) if k else None


def end(session: str) -> bool:
    with _mu:
        _load()
        k = _find(session)
        gone = _s.pop(k, None) is not None if k else False
        _save()
        return gone
