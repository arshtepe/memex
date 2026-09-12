"""Who is working on what, right now.

Each session has one line of status. It is set two ways: automatically from every human prompt (the folder
and branch the session is actually working in, plus what was just asked), and explicitly by the session
with status_set when its focus changes. The explicit line wins until it goes stale.

Shown to a new session at start, returned by sessions_active, and put into lock conflicts, so a blocked
session learns what the holder is doing rather than an opaque id.

Entries older than STALE_S are not shown; SessionEnd removes them.
"""
from __future__ import annotations

import json
import os
import threading
import time

import pathkey

STORE = os.environ.get("LESSONS_PRESENCE_FILE", "/data/presence.json")
STALE_S = float(os.environ.get("LESSONS_PRESENCE_STALE", str(30 * 60)))
EXPLICIT_WINS_S = float(os.environ.get("LESSONS_PRESENCE_EXPLICIT_WINS", str(20 * 60)))

_mu = threading.Lock()
LOCAL_DEVICE = os.environ.get("LESSONS_DEVICE_NAME", "this-mac")
_s: dict[str, dict] = {}
_loaded = False


def _load() -> None:
    global _loaded, _s
    if not _loaded:
        _loaded = True
        try:
            _s = json.load(open(STORE))
        except Exception:
            _s = {}


def _save() -> None:
    try:
        tmp = STORE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(_s, fh)
        os.replace(tmp, STORE)
    except Exception:
        pass


def update(session: str, *, status: str | None = None, ask: str | None = None, root: str | None = None,
           branch: str | None = None, cwd: str | None = None, account: str | None = None,
           device: str | None = None) -> dict:
    now = time.time()
    with _mu:
        _load()
        e = _s.setdefault(_find(session) or session, {"session": session, "first_seen": now})
        e["updated"] = now
        if status:
            e["status"], e["status_at"] = " ".join(status.split())[:200], now
        if ask:
            e["ask"], e["ask_at"] = " ".join(ask.split())[:160], now
        for k, v in (("root", root), ("branch", branch), ("cwd", cwd), ("account", account), ("device", device)):
            if v:
                e[k] = v
        _save()
        return dict(e)


def describe(e: dict, now: float | None = None) -> str:
    now = now or time.time()
    where = pathkey.basename(e["root"]) if e.get("root") else (pathkey.basename(e["cwd"]) if e.get("cwd") else "?")
    if e.get("root"):
        parent = pathkey.basename(pathkey.canon(e["root"]).rsplit("/", 1)[0])
        where = f"{parent}/{where}" if parent and parent not in ("Projects", "") else where
    br = f"@{e['branch']}" if e.get("branch") else ""
    explicit = e.get("status") and now - e.get("status_at", 0) < EXPLICIT_WINS_S
    what = e["status"] if explicit else (f"asked: {e['ask']}" if e.get("ask") else "no activity reported")
    acct = f" [{e['account']}]" if e.get("account") else ""
    if e.get("device") and e["device"] != LOCAL_DEVICE:
        acct += f" on {e['device']}"
    return f"{e['session'][:8]}{acct} in {where}{br}, {round((now - e['updated']) / 60)}m ago: {what}"


def _find(session: str) -> str | None:
    """Key for this session whatever length of id was passed (8, 12 or a full UUID)."""
    if session in _s:
        return session
    import locks
    return next((k for k in _s if locks.same_session(k, session)), None)


def get(session: str) -> dict | None:
    with _mu:
        _load()
        k = _find(session)
        return dict(_s[k]) if k else None


def active(exclude: str | None = None) -> list[dict]:
    now = time.time()
    with _mu:
        _load()
        import locks
        rows = [dict(e) for k, e in _s.items() if now - e.get("updated", 0) < STALE_S
                and not (exclude and locks.same_session(k, exclude))]
    rows.sort(key=lambda e: -e["updated"])
    for e in rows:
        e["line"] = describe(e, now)
    return rows


def end(session: str) -> bool:
    with _mu:
        _load()
        k = _find(session)
        gone = _s.pop(k, None) is not None if k else False
        _save()
        return gone


def clear_root(session: str, path: str | None = None) -> bool:
    """The session no longer works in `path` (or anywhere, when None): it released it. Without this a released
    checkout still looked occupied for 30 minutes to tools/workspace.py."""
    with _mu:
        _load()
        k = _find(session)
        if not k or not _s[k].get("root"):
            return False
        if path is None or pathkey.contains(path, _s[k]["root"]):
            _s[k].pop("root", None)
            _save()
            return True
        return False
