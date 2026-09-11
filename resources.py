"""Shared machine resources that are not paths: a GPU a video render saturates, the LAN LLM box, a device.

Path claims (locks.py) say "I'm working in this folder". Some things sessions compete for are not folders: two
sessions rendering video on the same GPU both crawl, and a batch job on the LAN LLM box changes what the live
memory selector picks (finding 1ec6401b). A resource has a capacity in units; a hold takes some of them.

  capacity 1                 exclusive: one holder at a time (gpu)
  capacity N                 limited: holders share N units, each taking `units` (a pool of simulators)

Acquire never blocks. It grants, or puts the session in a first-come queue for that resource and says who holds
it and where the session stands; asking again keeps the place and grants once enough units are free and nobody
queued earlier still needs them. So a small job cannot keep jumping ahead of a big one.

Holds expire (ttl) unless renewed by acquiring again, so a session that died holding the GPU frees it on its
own; a queue place lapses if not re-asked for within QUEUE_TTL. Session end releases everything the session had.
Resources are declared in resources.json; an undeclared name works too, as an exclusive resource.
"""
from __future__ import annotations

import json
import os
import threading
import time

STORE = os.environ.get("LESSONS_RESOURCES_FILE", "/data/resources-state.json")
CONFIG = os.environ.get("LESSONS_RESOURCES_CONFIG", os.path.join(os.path.dirname(os.path.abspath(__file__)), "resources.json"))
DEFAULT_TTL = float(os.environ.get("LESSONS_RESOURCE_TTL", str(60 * 60)))
QUEUE_TTL = float(os.environ.get("LESSONS_RESOURCE_QUEUE_TTL", str(15 * 60)))

_mu = threading.Lock()
_st: dict = {"holds": [], "queue": []}
_loaded = False


def same_session(a: str | None, b: str | None) -> bool:
    """Session ids arrive as 8, 12 or 36 characters depending on who reports them; any 8+ char prefix match is one session."""
    if not a or not b:
        return False
    n = min(len(a), len(b))
    return n >= 8 and a[:n] == b[:n]


def config() -> dict:
    try:
        with open(CONFIG) as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return {}


def spec(name: str) -> dict:
    c = config()
    r = (c.get("resources") or {}).get(name) or {}
    return {"capacity": int(r.get("capacity") or c.get("default_capacity") or 1), "about": r.get("about") or "",
            "declared": name in (c.get("resources") or {})}


def _load() -> None:
    global _loaded
    if _loaded:
        return
    _loaded = True
    try:
        with open(STORE) as fh:
            d = json.load(fh)
        _st["holds"], _st["queue"] = d.get("holds", []), d.get("queue", [])
    except Exception:  # noqa: BLE001
        pass


def _save() -> None:
    try:
        tmp = STORE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(_st, fh)
        os.replace(tmp, STORE)
    except Exception:  # noqa: BLE001
        pass


def _gc(now: float) -> None:
    _st["holds"] = [h for h in _st["holds"] if h["expires"] > now]
    _st["queue"] = [q for q in _st["queue"] if now - q["seen"] < QUEUE_TTL]


def _view(name: str, now: float) -> dict:
    sp = spec(name)
    holds = [h for h in _st["holds"] if h["resource"] == name]
    queue = sorted((q for q in _st["queue"] if q["resource"] == name), key=lambda q: q["since"])
    return {"resource": name, "capacity": sp["capacity"], "about": sp["about"], "declared": sp["declared"],
            "used": sum(h["units"] for h in holds), "free": sp["capacity"] - sum(h["units"] for h in holds),
            "holders": [{"session": h["session"], "units": h["units"], "purpose": h.get("purpose"),
                         "held_min": round((now - h["since"]) / 60, 1), "expires_in_min": round((h["expires"] - now) / 60, 1)}
                        for h in holds],
            "queue": [{"session": q["session"], "units": q["units"], "purpose": q.get("purpose"),
                       "waiting_min": round((now - q["since"]) / 60, 1)} for q in queue]}


def acquire(session: str, resource: str, units: int = 1, purpose: str = "", ttl_s: float | None = None,
            queue: bool = True) -> dict:
    """Grant `units` of `resource`, renew this session's hold, or queue. Never blocks."""
    session, resource, units = (session or "")[:12], (resource or "").strip().lower(), max(1, int(units or 1))
    if not session or not resource:
        raise ValueError("session and resource are required")
    now = time.time()
    with _mu:
        _load()
        _gc(now)
        cap = spec(resource)["capacity"]
        if units > cap:
            return {"granted": False, "error": f"{resource} has capacity {cap}; {units} units can never be granted",
                    **_view(resource, now)}
        mine = next((h for h in _st["holds"] if h["resource"] == resource and same_session(h["session"], session)), None)
        others = sum(h["units"] for h in _st["holds"] if h["resource"] == resource and h is not mine)
        free = cap - others
        ahead = [q for q in sorted(_st["queue"], key=lambda q: q["since"])
                 if q["resource"] == resource and not same_session(q["session"], session)]
        me_q = next((q for q in _st["queue"] if q["resource"] == resource and same_session(q["session"], session)), None)
        if me_q:
            ahead = [q for q in ahead if q["since"] < me_q["since"]]
        # renewing or resizing an existing hold never waits behind the queue; a new hold waits for earlier askers
        need_ahead = 0 if mine else sum(q["units"] for q in ahead)
        if units <= free and units + need_ahead <= free:
            if mine:
                mine.update(units=units, expires=now + (ttl_s or DEFAULT_TTL), purpose=purpose or mine.get("purpose"))
            else:
                _st["holds"].append({"resource": resource, "session": session, "units": units, "purpose": purpose or None,
                                     "since": now, "expires": now + (ttl_s or DEFAULT_TTL)})
            _st["queue"] = [q for q in _st["queue"] if not (q["resource"] == resource and same_session(q["session"], session))]
            _save()
            return {"granted": True, "renewed": bool(mine), "expires_in_min": round((ttl_s or DEFAULT_TTL) / 60), **_view(resource, now)}
        position = None
        if queue:
            if me_q:
                me_q.update(seen=now, units=units, purpose=purpose or me_q.get("purpose"))
            else:
                _st["queue"].append({"resource": resource, "session": session, "units": units, "purpose": purpose or None,
                                     "since": now, "seen": now})
            position = len(ahead) + 1
            _save()
        return {"granted": False, "position": position, **_view(resource, now)}


def release(session: str, resource: str | None = None) -> dict:
    """Drop this session's holds and queue places: on one resource, or all of them."""
    now = time.time()
    with _mu:
        _load()
        _gc(now)
        match = lambda e: same_session(e["session"], session) and (not resource or e["resource"] == resource.strip().lower())  # noqa: E731
        gone = [h["resource"] for h in _st["holds"] if match(h)]
        left_queue = [q["resource"] for q in _st["queue"] if match(q)]
        _st["holds"] = [h for h in _st["holds"] if not match(h)]
        _st["queue"] = [q for q in _st["queue"] if not match(q)]
        _save()
        return {"released": gone, "left_queue": left_queue}


def status(resource: str | None = None) -> list[dict]:
    """Every declared resource plus any in use, or just one."""
    now = time.time()
    with _mu:
        _load()
        _gc(now)
        names = [resource.strip().lower()] if resource else sorted(
            set((config().get("resources") or {}).keys()) | {h["resource"] for h in _st["holds"]} | {q["resource"] for q in _st["queue"]})
        return [_view(n, now) for n in names]


def held_by(session: str) -> list[dict]:
    now = time.time()
    with _mu:
        _load()
        _gc(now)
        return [{"resource": h["resource"], "units": h["units"], "purpose": h.get("purpose"),
                 "held_min": round((now - h["since"]) / 60)} for h in _st["holds"] if same_session(h["session"], session)]
