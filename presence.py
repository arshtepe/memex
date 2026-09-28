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


# Background jobs sessions started (2026-09-28, Artem: shared resources without per-resource rules). Any Bash call run
# in the background is recorded here by the path guard and ended by its completion notice (hooks/user_prompt.py), so
# a session about to start its own job sees what else is running on this machine, whatever resource it uses. Nothing
# is enforced: it is information, like the rest of this board. A job whose end was never seen (a crashed session)
# drops off after JOB_MAX_S; SessionEnd removes the session and its jobs.
JOB_MAX_S = float(os.environ.get("LESSONS_JOB_MAX_S", str(12 * 3600)))


def job_start(session: str, jid: str, what: str, cwd: str = "", device: str | None = None, ttl_s: float = 0,
              unless_listed: str = "") -> bool:
    """Put a job on the board, or renew it (same id: keeps its start, pushes its expiry). `ttl_s` > 0: the job drops off
    unless renewed within that time, for a process that can die without saying so. `unless_listed`: skip it when this
    session already lists a job whose text contains that string (a script the session's own background command runs,
    announcing itself from inside). Returns whether the job is on the board."""
    now = time.time()
    with _mu:
        _load()
        # updated=0: a job alone does not make its session look active (tools/jobs.py runs for scheduled tasks)
        e = _s.setdefault(_find(session) or session, {"session": session, "first_seen": now, "updated": 0})
        if device and not e.get("device"):
            e["device"] = device
        js = e.setdefault("jobs", {})
        if unless_listed and jid not in js and any(unless_listed in j["what"] for k, j in js.items() if k != jid):
            return False
        j = js.setdefault(jid, {"started": now})
        j.update(what=" ".join(what.split())[:160], cwd=cwd)
        if ttl_s > 0:
            j["expires"] = now + ttl_s
        _save()
        return True


def job_end(jid: str) -> bool:
    with _mu:
        _load()
        for e in _s.values():
            if jid in e.get("jobs", {}):
                e["jobs"].pop(jid)
                _save()
                return True
        return False


def jobs(exclude: str | None = None, device: str | None = None) -> list[dict]:
    """Running jobs, newest first, from every session but `exclude`, on `device` (default: this server's own)."""
    now = time.time()
    device = device or LOCAL_DEVICE
    out = []
    with _mu:
        _load()
        import locks
        for k, e in _s.items():
            if (exclude and locks.same_session(k, exclude)) or (e.get("device") or LOCAL_DEVICE) != device:
                continue
            for jid, j in e.get("jobs", {}).items():
                if now - j["started"] < JOB_MAX_S and j.get("expires", now + 1) > now:
                    where = pathkey.basename(j["cwd"]) if j.get("cwd") else ""
                    out.append({"id": jid, "session": e["session"], "what": j["what"], "started": j["started"],
                                "line": f"{e['session'][:8]}{' in ' + where if where else ''}: {j['what']} "
                                        f"(running {round((now - j['started']) / 60)}m)"})
    out.sort(key=lambda j: -j["started"])
    return out
