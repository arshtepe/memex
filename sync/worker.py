"""Trades operations with every paired peer in both directions: pull what the peer has that we have not seen, push
what it has not seen. One-way reachability is enough, and a server that was off catches up on its own."""
from __future__ import annotations

import os
import threading
import time

from . import engine, transport

SYNC_EVERY = float(os.environ.get("LESSONS_SYNC_EVERY", "10"))
BATCH = 500

paused = False
status: dict = {"peers": {}}
_round = threading.Lock()


def cursors(name: str) -> tuple[int, int]:
    row = engine.db().execute("SELECT cursor_in, cursor_out FROM peers WHERE name=?", (name,)).fetchone()
    return (row[0], row[1]) if row else (0, 0)


def _set_cursor(name: str, col: str, v: int) -> None:
    engine.db().execute(f"INSERT INTO peers(name, {col}) VALUES(?, ?) ON CONFLICT(name) DO UPDATE SET {col}=excluded.{col}",
                        (name, v))


def sync_peer(p: dict, materialize) -> dict:
    name, got, sent = p["name"], 0, 0
    cin, cout = cursors(name)
    while True:
        batch = transport.call(p, "GET", f"/sync/ops?after={cin}&limit={BATCH}").get("ops", [])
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


def run_once(materialize, emit=lambda *a, **k: None) -> None:
    with _round:                                                   # the loop and /sync/now never interleave
        for p in transport.peers():
            st = status["peers"].setdefault(p["name"], {})
            try:
                r = sync_peer(p, materialize)
                st.update(ok_at=time.time(), error=None, **r)
                if r["pulled"] or r["pushed"]:
                    emit("sync.peer", peer=p["name"], **r)
            except Exception as e:  # noqa: BLE001  a peer being away is normal; it is retried
                msg = f"{type(e).__name__}: {e}"[:200]
                if st.get("error") != msg:
                    emit("sync.peer", peer=p["name"], ok=False, error=msg)
                st.update(error=msg, error_at=time.time())


def start(materialize, emit=lambda *a, **k: None) -> None:
    def loop():
        while True:
            engine.changed.wait(timeout=SYNC_EVERY)
            engine.changed.clear()
            if not paused:
                run_once(materialize, emit)
    threading.Thread(target=loop, name="sync", daemon=True).start()
