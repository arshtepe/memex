"""The memory store's side of replication: everything sync/ needs to know about memories, and nothing else.

  RULES          how each memory field merges when two servers change it concurrently
  SyncedMemory   the mem0 store with every write also recorded as a sync operation
  Store          writes a peer's merged memory into Qdrant, and records the baseline of existing memories
  setup()        wires it into the server: rules, routes, the worker and the baseline

Imports nothing heavy at module level, so the rules can be unit-tested on the host without mem0.
"""
from __future__ import annotations

import hashlib
import logging
import threading

from sync import engine

log = logging.getLogger("lessons")

COUNTERS = frozenset({"times_recalled", "times_helped", "times_contradicted", "times_unused",
                      "judge_helped", "judge_misfit", "judge_checked", "judge_contradicted"})


def _flag_double_supersede(fields: dict, seen: dict) -> dict:
    """Both servers superseded the same memory before syncing: both successors exist, the later one wins
    superseded_by, and the old memory is flagged for the daily review to keep one."""
    succ = seen.get("superseded_by") or []
    if len(succ) > 1:
        note = f"concurrent supersede on two servers: successors {', '.join(sorted(succ))}; keep one, supersede the other"
        prev = fields.get("needs_review") or ""
        fields["needs_review"] = note if not prev or note in prev else f"{prev}; {note}"
    return fields


RULES = engine.Rules(
    counters=COUNTERS,
    scores=frozenset({"confidence"}),
    defaults={"confidence": 0.5},
    appends=frozenset({"evidence"}),
    local=frozenset({"user_id"}),            # rewritten to the receiving server's own owner id
    watch=frozenset({"superseded_by"}),
    finish=_flag_double_supersede,
)
engine.configure(RULES)


class SyncedMemory:
    """The store, with every write also recorded as a sync operation. Reads and everything else pass through.
    A failure to record never fails the write itself; it is logged, and that change stays on this server until the
    memory is written again."""

    def __init__(self, real, on_write=None):
        self._real = real
        self._on_write = on_write or (lambda **kw: None)   # the server drops its cached memory lists (server.store_changed)

    def __getattr__(self, name):
        return getattr(self._real, name)

    @staticmethod
    def _record(fn, *args):
        try:
            fn(*args)
        except Exception as e:  # noqa: BLE001
            log.warning("sync record failed: %s", e)

    def add(self, *a, **kw):
        res = self._real.add(*a, **kw)
        self._on_write()
        for r in (res or {}).get("results", []) or []:
            if r.get("id"):
                p = self._real.vector_store.get(vector_id=r["id"])
                if p:
                    self._record(engine.record_put, r["id"], dict(p.payload or {}))
        return res

    def update(self, memory_id, *a, **kw):
        res = self._real.update(memory_id, *a, **kw)
        self._on_write(fields=set((kw.get("metadata") or {}).keys()))
        if kw.get("metadata"):
            self._record(engine.record_update, memory_id, dict(kw["metadata"]))
        return res

    def delete(self, memory_id, *a, **kw):
        res = self._real.delete(memory_id, *a, **kw)
        self._on_write()
        self._record(engine.record_delete, memory_id)
        return res


class Store:
    """Writes into the real mem0 store directly, so what arrives from a peer is not recorded again."""

    def __init__(self, real, user: str, collection: str, on_change, accept=None):
        self.real, self.user, self.collection, self.on_change = real, user, collection, on_change
        self.accept = accept or (lambda fields: True)

    def materialize(self, mem: str, fields: dict | None) -> None:
        vs = self.real.vector_store
        existing = vs.get(vector_id=mem)
        if fields is None:
            if existing:
                vs.delete(vector_id=mem)
            self.on_change()
            return
        fields = {**fields, "user_id": self.user}
        if not self.accept(fields):
            # e.g. a personal memory from a peer while this server keeps personal memories off: never stored here
            return
        from mem0.memory.main import lemmatize_for_bm25
        if existing is None:
            data = fields.get("data")
            if not data:
                return                                   # the creating operation has not arrived yet
            fields.setdefault("hash", hashlib.md5(data.encode()).hexdigest())
            fields["text_lemmatized"] = lemmatize_for_bm25(data)
            vs.insert(vectors=[self.real.embedding_model.embed(data, "add")], ids=[mem], payloads=[fields])
        else:
            payload = dict(existing.payload or {})
            changed = {k: v for k, v in fields.items() if payload.get(k) != v}
            if not changed:
                return
            payload.update(changed)
            if "data" in changed:
                payload["text_lemmatized"] = lemmatize_for_bm25(payload["data"])
                vs.update(vector_id=mem, vector=self.real.embedding_model.embed(payload["data"], "update"), payload=payload)
            else:
                vs.client.set_payload(collection_name=self.collection, payload=changed, points=[mem])
        self.on_change()

    def baseline(self, emit) -> None:
        """First start with sync: record every existing memory as an operation, so a new peer receives the whole store."""
        if not engine.needs_baseline():
            return
        client, rows, off = self.real.vector_store.client, [], None
        while True:
            pts, off = client.scroll(self.collection, limit=256, offset=off, with_payload=True, with_vectors=False)
            rows += pts
            if off is None:
                break
        for p in rows:
            engine.record_put(str(p.id), dict(p.payload or {}))
        engine.mark_baseline(len(rows))
        emit("sync.baseline", memories=len(rows))


_store: Store | None = None


def setup(mcp, real, *, user: str, collection: str, on_change, trusted, failed, emit, accept=None, select=None) -> None:
    """Register the /sync/* routes. The worker and baseline start with start(), once the server is about to serve.
    accept(fields) -> bool decides whether a peer's memory may be stored here at all."""
    global _store
    from sync import routes
    _store = Store(real, user, collection, on_change, accept)
    routes.register(mcp, _store.materialize, trusted=trusted, failed=failed, emit=emit, select=select)


def start(emit) -> dict:
    """Identity, the worker and the baseline. Returns the identity (its cert and key serve the sync port)."""
    from sync import transport, worker
    ident = transport.ensure_identity()
    worker.start(_store.materialize, emit)
    threading.Thread(target=_store.baseline, args=(emit,), name="sync-baseline", daemon=True).start()
    return ident
