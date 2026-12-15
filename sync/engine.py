"""The operation log and merge. Every local write becomes an operation in a SQLite log, stamped with a hybrid logical
clock (wall ms, counter, node), so ordering holds across machines whose clocks disagree a little. Applying an
operation twice does nothing, and the order operations arrive in does not change the result.

How concurrent writes merge, per field of a record, as declared in Rules:
  counters / scores   increments: two +1 on two machines count twice (an absolute write resets the base)
  appends             appended chunks, ordered by clock (an absolute write resets the base)
  local               never replicated; each server keeps its own value
  every other field   last writer wins, by clock
  deletion            a tombstone; nothing older resurrects the record
  watch + finish      every distinct value a watched field ever had is kept, and finish(fields, seen) may add fields
                      (how the application flags a conflict it wants a person to look at)
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable

DB = os.environ.get("LESSONS_SYNC_DB", "/data/sync.sqlite")
NODE = os.environ.get("LESSONS_NODE_ID") or os.environ.get("LESSONS_DEVICE_NAME", "this-mac")
MAX_OP_BYTES = 256_000
# A peer's clock may run ahead of ours by this much. A far-future stamp would win every last-writer-wins field it
# touches until real time caught up, and drags this server's clock forward with it.
MAX_FUTURE_MS = 10 * 60 * 1000
OP_TYPES = {"set", "delta", "append", "delete"}


@dataclass(frozen=True)
class Rules:
    counters: frozenset = frozenset()          # whole numbers, summed
    scores: frozenset = frozenset()            # 0..1, summed and clamped
    defaults: dict = field(default_factory=dict)   # base of a counter or score before any absolute write arrives
    appends: frozenset = frozenset()           # text that only grows
    local: frozenset = frozenset()             # per server, never replicated
    watch: frozenset = frozenset()             # fields whose every distinct value is passed to finish
    finish: Callable[[dict, dict], dict] | None = None

    @property
    def deltas(self) -> frozenset:
        return self.counters | self.scores


RULES = Rules()
# Guards the one shared connection: a BEGIN..COMMIT on it from one thread would otherwise take in another thread's
# statements. Every user of db(), in this package's other modules too, holds it (as `engine.lock`).
_mu = threading.RLock()
lock = _mu
_clock = [0, 0]
_conn: sqlite3.Connection | None = None
changed = threading.Event()                    # set on every new operation; the worker waits on it


def configure(rules: Rules) -> None:
    global RULES
    RULES = rules


# ---- clock -------------------------------------------------------------------
def parse_clock(h: str) -> tuple[int, int]:
    ms, ctr, _ = h.split(".", 2)
    return int(ms), int(ctr)


def tick(observed: str | None = None) -> str:
    """Hybrid logical clock: never goes backwards, stays ahead of every clock value seen from a peer."""
    with _mu:
        now = int(time.time() * 1000)
        l, c = _clock
        if observed:
            om, oc = parse_clock(observed)
            new_l = max(l, now, om)
            c = (max(c, oc) + 1) if new_l == l == om else (c + 1 if new_l == l else (oc + 1 if new_l == om else 0))
            l = new_l
        else:
            if now > l:
                l, c = now, 0
            else:
                c += 1
        _clock[:] = [l, c]
        return f"{l:013d}.{c:05d}.{NODE}"


# ---- storage -----------------------------------------------------------------
def db() -> sqlite3.Connection:
    """The one connection. Every table of the package is made here, once: executescript COMMITs any open transaction
    on this shared connection, and running it later from another thread ended a transaction mid-write (2026-09-14)."""
    global _conn
    if _conn is not None:
        return _conn
    with _mu:
        if _conn is not None:
            return _conn
        os.makedirs(os.path.dirname(DB) or ".", exist_ok=True)
        conn = sqlite3.connect(DB, check_same_thread=False, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS ops (seq INTEGER PRIMARY KEY AUTOINCREMENT, op_id TEXT UNIQUE NOT NULL,
                hlc TEXT NOT NULL, origin TEXT NOT NULL, mem TEXT NOT NULL, type TEXT NOT NULL, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS state (mem TEXT PRIMARY KEY, doc TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS peers (name TEXT PRIMARY KEY, cursor_in INTEGER DEFAULT 0, cursor_out INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS peer_links (name TEXT PRIMARY KEY, url TEXT, pubkey TEXT NOT NULL, fingerprint TEXT NOT NULL,
                added_at REAL);
        """)
        # post-quantum keys a peer announced over its signed channel (sync/transport.py); empty for peers on older code
        have = {r[1] for r in conn.execute("PRAGMA table_info(peer_links)")}
        for col in ("pq_pubkey", "pq_fingerprint"):
            if col not in have:
                conn.execute(f"ALTER TABLE peer_links ADD COLUMN {col} TEXT")
        _conn = conn                            # published only once its tables exist
    return _conn


def empty_doc() -> dict:
    return {"lww": {}, "delta": {}, "chunks": {}, "deleted": None, "seen": {}}


def _doc(rid: str) -> dict:
    row = db().execute("SELECT doc FROM state WHERE mem=?", (rid,)).fetchone()
    return json.loads(row[0]) if row else empty_doc()


def _save(rid: str, doc: dict) -> None:
    db().execute("INSERT INTO state(mem, doc) VALUES(?, ?) ON CONFLICT(mem) DO UPDATE SET doc=excluded.doc",
                 (rid, json.dumps(doc)))


# ---- merge (pure) --------------------------------------------------------------
def fold(doc: dict, op: dict) -> dict:
    """Apply one operation to a record's replica state. Pure given (doc, op, RULES)."""
    h, t, body = op["hlc"], op["type"], op["body"]
    if t == "delete":
        doc["deleted"] = max(doc["deleted"] or "", h)
        return doc
    if t == "set":
        for f, v in body["fields"].items():
            if f in RULES.local:
                continue
            cur = doc["lww"].get(f)
            if cur is None or h > cur[0]:
                doc["lww"][f] = [h, v]
            if f in RULES.watch and v and v not in doc["seen"].setdefault(f, []):
                doc["seen"][f].append(v)
    elif t == "delta":
        doc["delta"].setdefault(body["field"], {})[op["op_id"]] = [h, body["delta"]]
    elif t == "append":
        doc["chunks"].setdefault(body["field"], {})[op["op_id"]] = [h, body["text"]]
    return doc


def view(doc: dict) -> dict:
    """The record's fields as they should be stored, from its replica state."""
    out = {f: v for f, (_, v) in doc["lww"].items()}
    for f, ds in doc["delta"].items():
        base_h, base = doc["lww"].get(f, ["", None])
        if base is None:
            base = RULES.defaults.get(f, 0)
        total = float(base) + sum(d for h, d in ds.values() if h > base_h)
        out[f] = round(min(1.0, max(0.0, total)), 4) if f in RULES.scores else int(round(total))
    for f, chunks in doc["chunks"].items():
        base_h, base = doc["lww"].get(f, ["", ""])
        out[f] = (base or "") + "".join(t for h, t in sorted(chunks.values()) if h > base_h)
    if RULES.finish:
        out = RULES.finish(out, doc["seen"])
    return out


# ---- local writes --------------------------------------------------------------
def _record(rid: str, type_: str, body: dict) -> dict:
    with _mu:
        op = {"op_id": uuid.uuid4().hex, "hlc": tick(), "origin": NODE, "mem": rid, "type": type_, "body": body}
        c = db()
        c.execute("BEGIN")
        c.execute("INSERT INTO ops(op_id, hlc, origin, mem, type, body) VALUES(?,?,?,?,?,?)",
                  (op["op_id"], op["hlc"], NODE, rid, type_, json.dumps(body)))
        _save(rid, fold(_doc(rid), op))
        c.execute("COMMIT")
    changed.set()
    return op


def record_put(rid: str, fields: dict) -> None:
    """A whole record as it now is (a create, or the baseline of an existing one)."""
    _record(rid, "set", {"fields": {k: v for k, v in fields.items() if k not in RULES.local}})


def record_update(rid: str, fields: dict) -> None:
    """Fields the application just wrote, turned into increments, appended chunks and last-writer-wins sets by
    comparing with the replica, which matches the store."""
    with _mu:
        cur = view(_doc(rid))
        sets = {}
        for f, v in fields.items():
            if f in RULES.local or cur.get(f) == v:
                continue
            old = cur.get(f)
            if f in RULES.deltas and isinstance(v, (int, float)) and isinstance(old, (int, float)):
                _record(rid, "delta", {"field": f, "delta": v - old})
            elif f in RULES.appends and isinstance(v, str) and isinstance(old, str) and v.startswith(old) and len(v) > len(old):
                _record(rid, "append", {"field": f, "text": v[len(old):]})
            else:
                sets[f] = v
        if sets:
            _record(rid, "set", {"fields": sets})


def record_delete(rid: str) -> None:
    _record(rid, "delete", {})


# ---- remote writes ---------------------------------------------------------------
def valid_op(op: dict) -> str | None:
    """Why a peer's operation is refused, or None. A peer may forward others' operations but never forge ours."""
    if not isinstance(op, dict):
        return "not an object"
    for k, t in (("op_id", str), ("hlc", str), ("origin", str), ("mem", str), ("type", str), ("body", dict)):
        if not isinstance(op.get(k), t):
            return f"missing or bad {k}"
    if op["type"] not in OP_TYPES:
        return "unknown type"
    if op["origin"] == NODE:
        return "claims to be this server's own write"
    try:
        ms, _ = parse_clock(op["hlc"])
    except (ValueError, IndexError):
        return "bad clock"
    if ms > time.time() * 1000 + MAX_FUTURE_MS:
        return "clock more than 10 minutes in the future"
    if len(json.dumps(op["body"])) > MAX_OP_BYTES:
        return "too large"
    b = op["body"]
    if op["type"] == "set" and not isinstance(b.get("fields"), dict):
        return "set without fields"
    if op["type"] == "delta" and not (b.get("field") in RULES.deltas and isinstance(b.get("delta"), (int, float))):
        return "bad delta"
    if op["type"] == "append" and not (b.get("field") in RULES.appends and isinstance(b.get("text"), str)):
        return "bad append"
    return None


def apply(ops: list[dict], materialize) -> dict:
    """Apply a peer's operations. materialize(record_id, fields | None) writes the result to the store (None = deleted)."""
    applied = skipped = 0
    touched = set()
    with _mu:
        c = db()
        for op in ops:
            if c.execute("SELECT 1 FROM ops WHERE op_id=?", (op["op_id"],)).fetchone():
                skipped += 1
                continue
            tick(op["hlc"])
            c.execute("BEGIN")
            c.execute("INSERT INTO ops(op_id, hlc, origin, mem, type, body) VALUES(?,?,?,?,?,?)",
                      (op["op_id"], op["hlc"], op["origin"], op["mem"], op["type"], json.dumps(op["body"])))
            _save(op["mem"], fold(_doc(op["mem"]), op))
            c.execute("COMMIT")
            touched.add(op["mem"])
            applied += 1
        for rid in touched:
            doc = _doc(rid)
            materialize(rid, None if doc["deleted"] and not any(h > doc["deleted"] for h, _ in doc["lww"].values()) else view(doc))
    return {"applied": applied, "skipped": skipped, "records": len(touched)}


def ops_after(seq: int, limit: int = 500, exclude_origin: str | None = None) -> list[dict]:
    q = "SELECT seq, op_id, hlc, origin, mem, type, body FROM ops WHERE seq > ?"
    args: list = [seq]
    if exclude_origin:
        q += " AND origin != ?"
        args.append(exclude_origin)
    with _mu:
        rows = db().execute(q + " ORDER BY seq LIMIT ?", (*args, limit)).fetchall()
    return [{"seq": r[0], "op_id": r[1], "hlc": r[2], "origin": r[3], "mem": r[4], "type": r[5], "body": json.loads(r[6])}
            for r in rows]


def count() -> int:
    with _mu:
        return db().execute("SELECT COUNT(*) FROM ops").fetchone()[0]


def needs_baseline() -> bool:
    with _mu:
        return db().execute("SELECT v FROM meta WHERE k='genesis'").fetchone() is None


def mark_baseline(n: int) -> None:
    with _mu:
        db().execute("INSERT OR REPLACE INTO meta(k, v) VALUES('genesis', ?)", (json.dumps({"at": time.time(), "records": n}),))
