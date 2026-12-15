"""Trades operations with every paired peer in both directions: pull what the peer has that we have not seen, push
what it has not seen. One-way reachability is enough, and a server that was off catches up on its own."""
from __future__ import annotations

import os
import threading
import time

from . import engine, transport

SYNC_EVERY = float(os.environ.get("LESSONS_SYNC_EVERY", "10"))
BATCH = 500
# Circuit breaker per peer. A peer that fails is tried again after SYNC_EVERY, then twice that, and so on up to
# BACKOFF_MAX, instead of on every round and on every local write: in November a peer that was away (the new Mac) took
# 507 failed rounds, each waiting out a connection timeout and holding up the other peer's sync behind it. Success
# closes the breaker at once; /sync/now (pair.py now) tries every peer regardless.
BACKOFF_MAX = float(os.environ.get("LESSONS_SYNC_BACKOFF_MAX", "600"))

paused = False
status: dict = {"peers": {}}
_round = threading.Lock()


def cursors(name: str) -> tuple[int, int]:
    with engine.lock:
        row = engine.db().execute("SELECT cursor_in, cursor_out FROM peers WHERE name=?", (name,)).fetchone()
    return (row[0], row[1]) if row else (0, 0)


def _set_cursor(name: str, col: str, v: int) -> None:
    with engine.lock:
        engine.db().execute(f"INSERT INTO peers(name, {col}) VALUES(?, ?) ON CONFLICT(name) DO UPDATE SET {col}=excluded.{col}",
                            (name, v))


def sync_peer(p: dict, materialize) -> dict:
    name, got, sent = p["name"], 0, 0
    cin, cout = cursors(name)
    while True:
        batch = transport.call(p, "GET", f"/sync/ops?after={cin}&limit={BATCH}").get("ops", [])
        if not isinstance(batch, list):
            raise ValueError("peer sent ops that are not a list")
        # Each op's seq is the peer's log position and becomes our cursor: it must move forward, or a peer (broken or
        # hostile) that repeats or rewinds it keeps this loop asking for the same batch for ever.
        last = cin
        for o in batch:
            seq = o.get("seq") if isinstance(o, dict) else None
            if not isinstance(seq, int) or isinstance(seq, bool) or seq <= last:
                raise ValueError(f"peer sent an op whose seq {seq!r} does not follow {last}")
            last = seq
        ok = [o for o in batch if engine.valid_op(o) is None]
        if ok:
            got += engine.apply(ok, materialize)["applied"]
        if batch:
            cin = batch[-1]["seq"]
            _set_cursor(name, "cursor_in", cin)
        if len(batch) < BATCH:
            break
    while True:
        ops = engine.ops_after(cout, BATCH, exclude_origin=name)
        if not ops:
            break
        transport.call(p, "POST", "/sync/ops", {"ops": ops})
        cout = ops[-1]["seq"]
        _set_cursor(name, "cursor_out", cout)
        sent += len(ops)
    return {"pulled": got, "pushed": sent}


def backoff(fails: int) -> float:
    """Seconds to wait before trying a peer again after `fails` failures in a row."""
    return min(BACKOFF_MAX, SYNC_EVERY * 2 ** max(0, fails - 1)) if fails else 0.0


PQ_RETRY_S = 3600


def _post_quantum(p: dict, st: dict, emit) -> dict:
    """Swap ML-DSA keys with a peer that has not announced one yet (transport.upgrade). A peer on older code is asked
    again after PQ_RETRY_S and meanwhile synced the classic way. Returns the peer as it is now stored."""
    if p.get("pq_pubkey") or time.time() < st.get("pq_retry_at", 0.0):
        return p
    try:
        if transport.upgrade(p):
            emit("sync.pq", peer=p["name"], side="initiator")
            st.pop("pq_note", None)
            return next((q for q in transport.peers() if q["name"] == p["name"]), p)
        st.update(pq_note="peer runs code without post-quantum sync yet", pq_retry_at=time.time() + PQ_RETRY_S)
    except transport.AuthError as e:
        emit("sync.pq_refused", peer=p["name"], reason=str(e)[:120])
        st.update(pq_note=str(e)[:160], pq_retry_at=time.time() + PQ_RETRY_S)
    except Exception as e:  # noqa: BLE001  the swap failing never stops the sync itself; asked again in a few minutes
        st.update(pq_note=f"{type(e).__name__}: {e}"[:160], pq_retry_at=time.time() + 300)
    return p


def run_once(materialize, emit=lambda *a, **k: None, force: bool = False) -> None:
    with _round:                                                   # the loop and /sync/now never interleave
        for p in transport.peers():
            st = status["peers"].setdefault(p["name"], {})
            if not force and time.time() < st.get("retry_at", 0.0):
                continue                                           # breaker open: this peer waits its turn
            try:
                p = _post_quantum(p, st, emit)
                r = sync_peer(p, materialize)
                if st.get("fails"):
                    emit("sync.peer_up", peer=p["name"], after_fails=st["fails"])
                st.update(ok_at=time.time(), error=None, fails=0, retry_at=0.0, **r)
                if r["pulled"] or r["pushed"]:
                    emit("sync.peer", peer=p["name"], **r)
            except Exception as e:  # noqa: BLE001  a peer being away is normal; it is retried with a growing wait
                msg = f"{type(e).__name__}: {e}"[:200]
                fails = st.get("fails", 0) + 1
                if st.get("error") != msg or fails == 1:
                    emit("sync.peer", peer=p["name"], ok=False, error=msg, fails=fails, retry_s=backoff(fails))
                st.update(error=msg, error_at=time.time(), fails=fails, retry_at=time.time() + backoff(fails))


def start(materialize, emit=lambda *a, **k: None) -> None:
    def loop():
        while True:
            engine.changed.wait(timeout=SYNC_EVERY)
            engine.changed.clear()
            if not paused:
                run_once(materialize, emit)
    threading.Thread(target=loop, name="sync", daemon=True).start()
