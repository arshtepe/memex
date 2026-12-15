"""Sync on the host, no keys or network (those are tests/server_unit/test_sync_tls.py).

Engine*: sync/engine.py with rules made up for the test, so the engine is shown to know nothing about memories.
Memory*: memory_sync.RULES, the merge behaviour memories actually get.
"""
from __future__ import annotations

import importlib
import os
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)


def fresh(node="mac"):
    """A new engine with its own database, configured with the memory rules."""
    d = tempfile.mkdtemp(prefix="lessons-sync-")
    os.environ.update({"LESSONS_SYNC_DB": os.path.join(d, "sync.sqlite"), "LESSONS_NODE_ID": node})
    import sync.engine
    engine = importlib.reload(sync.engine)
    import memory_sync
    importlib.reload(memory_sync)                      # binds the reloaded engine and configures it
    return engine


def op(h, t, body, rid="m1", origin="pc", oid=None):
    return {"op_id": oid or f"{origin}-{h}-{t}", "hlc": h, "origin": origin, "mem": rid, "type": t, "body": body}


H1, H2, H3, H4 = "0000000001000.00000.mac", "0000000002000.00000.pc", "0000000003000.00000.mac", "0000000004000.00000.pc"


def merged(engine, ops):
    d = engine.empty_doc()
    for o in ops:
        d = engine.fold(d, o)
    return engine.view(d)


class EngineMerge(unittest.TestCase):
    """Generic rules: a stock count, a rating score, a growing log, a per-server field and a watched field."""

    def setUp(self):
        def finish(fields, seen):
            if len(seen.get("owner") or []) > 1:
                fields["conflict"] = sorted(seen["owner"])
            return fields
        self.e = fresh()
        self.e.configure(self.e.Rules(counters=frozenset({"stock"}), scores=frozenset({"rating"}), defaults={"rating": 0.2},
                                      appends=frozenset({"log"}), local=frozenset({"host"}), watch=frozenset({"owner"}),
                                      finish=finish))

    def test_order_of_arrival_does_not_matter(self):
        ops = [op(H1, "set", {"fields": {"name": "old"}}), op(H3, "set", {"fields": {"name": "new"}}),
               op(H2, "delta", {"field": "stock", "delta": 1}), op(H4, "append", {"field": "log", "text": "B"})]
        self.assertEqual(merged(self.e, ops), merged(self.e, list(reversed(ops))))

    def test_last_writer_wins_per_field(self):
        v = merged(self.e, [op(H3, "set", {"fields": {"name": "mac says"}}), op(H2, "set", {"fields": {"name": "pc", "size": 1}})])
        self.assertEqual((v["name"], v["size"]), ("mac says", 1))

    def test_counters_add_and_scores_clamp_from_their_defaults(self):
        v = merged(self.e, [op(H2, "delta", {"field": "stock", "delta": 2}), op(H3, "delta", {"field": "stock", "delta": 3}, origin="mac"),
                            op(H2, "delta", {"field": "rating", "delta": 0.5}, oid="r1"),
                            op(H3, "delta", {"field": "rating", "delta": 0.5}, origin="mac", oid="r2")])
        self.assertEqual((v["stock"], v["rating"]), (5, 1.0))
        self.assertEqual(merged(self.e, [op(H2, "delta", {"field": "rating", "delta": 0.1})])["rating"], 0.3)

    def test_an_absolute_write_resets_the_base(self):
        v = merged(self.e, [op(H1, "delta", {"field": "stock", "delta": 5}), op(H2, "set", {"fields": {"stock": 1}}),
                            op(H3, "delta", {"field": "stock", "delta": 1})])
        self.assertEqual(v["stock"], 2)

    def test_appends_merge_in_clock_order(self):
        v = merged(self.e, [op(H1, "set", {"fields": {"log": "base"}}), op(H4, "append", {"field": "log", "text": "|pc"}),
                            op(H3, "append", {"field": "log", "text": "|mac"})])
        self.assertEqual(v["log"], "base|mac|pc")

    def test_local_fields_never_replicate_and_watched_values_reach_finish(self):
        v = merged(self.e, [op(H2, "set", {"fields": {"host": "pc-box", "owner": "ann"}}), op(H3, "set", {"fields": {"owner": "bob"}})])
        self.assertNotIn("host", v)
        self.assertEqual((v["owner"], v["conflict"]), ("bob", ["ann", "bob"]))

    def test_same_op_twice_changes_nothing(self):
        o = op(H2, "delta", {"field": "stock", "delta": 1})
        self.assertEqual(merged(self.e, [o, o])["stock"], 1)

    def test_the_sync_package_has_no_memory_knowledge(self):
        import ast

        def code(path):                              # the code without docstrings and comments, which may explain the split
            tree = ast.parse(open(path).read())
            for node in ast.walk(tree):
                body = getattr(node, "body", None)
                if isinstance(body, list) and body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant):
                    body.pop(0)
            return ast.unparse(tree)
        src = "".join(code(os.path.join(ROOT, "sync", f)) for f in os.listdir(os.path.join(ROOT, "sync")) if f.endswith(".py"))
        for word in ("times_helped", "confidence", "evidence", "superseded", "mem0", "qdrant", "Qdrant", "import server",
                     "memory_sync", "import auth", "import events", "import selector"):
            self.assertNotIn(word, src, word)


class MemoryRules(unittest.TestCase):
    def setUp(self):
        self.e = fresh()

    def test_concurrent_feedback_adds_up(self):
        v = merged(self.e, [op(H1, "set", {"fields": {"times_helped": 0, "confidence": 0.5}}),
                            op(H2, "delta", {"field": "times_helped", "delta": 1}, origin="pc"),
                            op(H3, "delta", {"field": "times_helped", "delta": 1}, origin="mac"),
                            op(H2, "delta", {"field": "confidence", "delta": 0.15}, origin="pc", oid="c1"),
                            op(H3, "delta", {"field": "confidence", "delta": 0.15}, origin="mac", oid="c2")])
        self.assertEqual((v["times_helped"], v["confidence"]), (2, 0.8))

    def test_confidence_starts_at_half_and_is_clamped(self):
        self.assertEqual(merged(self.e, [op(H2, "delta", {"field": "confidence", "delta": 0.15})])["confidence"], 0.65)
        v = merged(self.e, [op(H1, "set", {"fields": {"confidence": 0.9}}), op(H2, "delta", {"field": "confidence", "delta": 0.3})])
        self.assertEqual(v["confidence"], 1.0)

    def test_evidence_notes_from_both_sides_are_kept(self):
        v = merged(self.e, [op(H1, "set", {"fields": {"evidence": "base"}}), op(H4, "append", {"field": "evidence", "text": "|pc"}),
                            op(H3, "append", {"field": "evidence", "text": "|mac"})])
        self.assertEqual(v["evidence"], "base|mac|pc")

    def test_concurrent_supersede_is_flagged(self):
        v = merged(self.e, [op(H2, "set", {"fields": {"status": "superseded", "superseded_by": "succ-pc"}}),
                            op(H3, "set", {"fields": {"status": "superseded", "superseded_by": "succ-mac"}})])
        self.assertEqual(v["superseded_by"], "succ-mac")
        self.assertIn("succ-mac", v["needs_review"])
        self.assertIn("succ-pc", v["needs_review"])

    def test_a_single_supersede_is_not_flagged(self):
        v = merged(self.e, [op(H2, "set", {"fields": {"status": "superseded", "superseded_by": "succ-pc"}})])
        self.assertNotIn("needs_review", v)


class Store(unittest.TestCase):
    def setUp(self):
        self.e = fresh()
        self.written = {}

    def materialize(self, rid, v):
        self.written[rid] = v

    def test_local_update_becomes_increments_appends_and_sets(self):
        self.e.record_put("m1", {"rule": "r", "times_helped": 0, "confidence": 0.5, "evidence": "e", "user_id": "me"})
        self.e.record_update("m1", {"times_helped": 1, "confidence": 0.65, "evidence": "e\n[helped] ok", "status": "active"})
        ops = self.e.ops_after(0)
        self.assertEqual([o["type"] for o in ops], ["set", "delta", "delta", "append", "set"])
        self.assertNotIn("user_id", ops[0]["body"]["fields"], "the owner id is per server")

    def test_apply_is_idempotent_and_materializes(self):
        ops = [op(H2, "set", {"fields": {"data": "x", "rule": "r"}}), op(H4, "delta", {"field": "times_helped", "delta": 1})]
        self.assertEqual(self.e.apply(ops, self.materialize)["applied"], 2)
        self.assertEqual(self.e.apply(ops, self.materialize)["skipped"], 2)
        self.assertEqual(self.written["m1"]["times_helped"], 1)

    def test_tombstone_wins_over_older_writes_arriving_late(self):
        self.e.apply([op(H3, "delete", {})], self.materialize)
        self.e.apply([op(H2, "set", {"fields": {"data": "x"}})], self.materialize)
        self.assertIsNone(self.written["m1"])

    def test_peer_can_see_everything_after_a_cursor(self):
        for i in range(3):
            self.e.record_put(f"m{i}", {"rule": str(i)})
        self.assertEqual([o["seq"] for o in self.e.ops_after(1)], [2, 3])
        self.assertEqual(self.e.ops_after(0, exclude_origin="mac"), [])


class PeerMemoryAccepted(unittest.TestCase):
    """A server with personal memories off never stores one a syncing peer sends."""

    def test_refused_memory_is_not_written(self):
        import memory_sync
        calls = []

        class VS:
            def get(self, vector_id):
                return None

            def insert(self, **kw):
                calls.append(kw)

        class Real:
            vector_store = VS()

        store = memory_sync.Store(Real(), "me", "lessons", lambda: calls.append("changed"),
                                  accept=lambda f: f.get("category") != "personal")
        store.materialize("m1", {"data": "x", "category": "personal"})
        self.assertEqual(calls, [])


class Clock(unittest.TestCase):
    def test_monotonic_and_ahead_of_peers(self):
        e = fresh()
        a = e.tick()
        future = f"{int(time.time() * 1000) + 60000:013d}.00007.pc"
        b = e.tick(future)
        c = e.tick()
        self.assertTrue(a < b < c)
        self.assertGreater(b, future)


class Validation(unittest.TestCase):
    def setUp(self):
        self.e = fresh(node="mac")

    def test_good_op(self):
        self.assertIsNone(self.e.valid_op(op(H2, "set", {"fields": {"rule": "x"}})))

    def test_forged_or_malformed_ops_are_refused(self):
        bad = [op(H2, "set", {"fields": {}}, origin="mac"), op(H2, "drop_table", {}), op("nope", "set", {"fields": {}}),
               op(H2, "delta", {"field": "rule", "delta": 1}), op(H2, "append", {"field": "rule", "text": "x"}),
               op(H2, "set", {"fields": {"rule": "x" * 300_000}}),
               op(f"{int(time.time() * 1000) + 3 * 86400000:013d}.00000.pc", "set", {"fields": {}}), "not a dict"]
        for b in bad:
            self.assertIsNotNone(self.e.valid_op(b), b if isinstance(b, str) else b["type"])

    def test_a_clock_more_than_ten_minutes_ahead_is_refused(self):
        now = int(time.time() * 1000)
        self.assertIsNotNone(self.e.valid_op(op(f"{now + 20 * 60000:013d}.00000.pc", "set", {"fields": {}})))
        self.assertIsNone(self.e.valid_op(op(f"{now + 60000:013d}.00000.pc", "set", {"fields": {}})),
                          "a minute of skew between two machines is normal")


class PulledSeq(unittest.TestCase):
    """The peer's seq becomes our cursor: one that does not move forward would make sync_peer ask again for ever."""

    def setUp(self):
        fresh("puller")
        import sync.worker
        self.worker = importlib.reload(sync.worker)

    def pull(self, batches):
        from unittest import mock
        calls = []

        def call(p, method, path, body=None):
            calls.append(path)
            if method == "GET":
                return {"ops": batches.pop(0) if batches else []}
            return {}
        with mock.patch.object(self.worker.transport, "call", call):
            return self.worker.sync_peer({"name": "pc"}, lambda *a: None), calls

    def test_a_seq_that_does_not_move_forward_stops_the_round(self):
        full = [dict(op(H2, "set", {"fields": {}}, oid=f"o{i}"), seq=7) for i in range(self.worker.BATCH)]
        for bad in ([dict(op(H2, "set", {"fields": {}}), seq=0)], [dict(op(H2, "set", {"fields": {}}), seq="9")],
                    [dict(op(H2, "set", {"fields": {}}), seq=True)], full):
            with self.assertRaises(ValueError):
                self.pull([bad] * 3)
        self.assertEqual(self.worker.cursors("pc"), (0, 0), "a refused batch moves no cursor")

    def test_increasing_seqs_advance_the_cursor(self):
        r, _ = self.pull([[dict(op(H2, "set", {"fields": {}}, oid="a"), seq=3), dict(op(H4, "set", {"fields": {}}, oid="b"), seq=5)]])
        self.assertEqual((r["pulled"], self.worker.cursors("pc")[0]), (2, 5))


class PairingShape(unittest.TestCase):
    """A malformed pairing request is refused before it can burn the code someone is about to type."""

    def setUp(self):
        fresh("shower")
        import sync.transport
        self.t = importlib.reload(sync.transport)

    def good(self):
        return {"name": "pc", "url": "https://peer.example:8766", "pubkey": "A" * 43 + "=", "fingerprint": "a" * 64,
                "nonce": "b" * 64, "peer_fingerprint": "c" * 64, "proof": "d" * 64}

    def test_good_shape_passes(self):
        self.assertEqual(self.t._pairing_shape(self.good()), ("pc", "https://peer.example:8766"))

    def test_malformed_requests_leave_the_code_alone(self):
        self.t._code.update(value="ABCDEFG", until=time.time() + 60)
        bad = [[], "x", dict(self.good(), nonce="b" * 31), dict(self.good(), nonce="b" * 129),
               dict(self.good(), pubkey="A" * 43 + "=!"), dict(self.good(), pubkey="QUJD"),
               dict(self.good(), proof="z" * 64), dict(self.good(), peer_fingerprint="\u00e9" * 64),
               {k: v for k, v in self.good().items() if k != "proof"}]
        for b in bad:
            with self.assertRaises(ValueError, msg=repr(b)[:60]):
                self.t.accept_pairing(b)
        self.assertEqual((self.t._code["value"], self.t._fails), ("ABCDEFG", []))


if __name__ == "__main__":
    unittest.main()


class PeerBreaker(unittest.TestCase):
    """A peer that is away is retried with a growing wait, not on every round: in November an absent peer took 507
    failed rounds, each waiting out a connection timeout and holding up the other peer behind it."""

    def setUp(self):
        from unittest import mock
        fresh("breaker")
        import sync.worker
        self.worker = importlib.reload(sync.worker)
        self.calls, self.events = [], []
        self.fail = True

        def sync_peer(p, materialize):
            self.calls.append(p["name"])
            if self.fail:
                raise TimeoutError("timed out")
            return {"pulled": 0, "pushed": 0}
        self.patches = [mock.patch.object(self.worker.transport, "peers", lambda: [{"name": "away"}]),
                        mock.patch.object(self.worker, "sync_peer", sync_peer)]
        for p in self.patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self.patches])

    def emit(self, name, **kw):
        self.events.append((name, kw))

    def test_the_wait_doubles_and_is_capped(self):
        self.assertEqual([self.worker.backoff(n) for n in (0, 1, 2, 3)], [0, 10, 20, 40])
        self.assertEqual(self.worker.backoff(40), self.worker.BACKOFF_MAX)

    def test_a_failing_peer_is_skipped_until_its_turn_and_logged_once(self):
        for _ in range(20):
            self.worker.run_once(None, self.emit)
        self.assertEqual(len(self.calls), 1, "not tried again within the wait")
        self.assertEqual([e for e, _ in self.events], ["sync.peer"], "one log line, not one per round")
        st = self.worker.status["peers"]["away"]
        self.assertEqual(st["fails"], 1)
        st["retry_at"] = time.time() - 1                 # its turn
        self.worker.run_once(None, self.emit)
        self.assertEqual((len(self.calls), st["fails"]), (2, 2))
        self.assertGreater(st["retry_at"] - time.time(), 15, "the second failure waits longer")

    def test_sync_now_tries_at_once_and_success_closes_the_breaker(self):
        self.worker.run_once(None, self.emit)
        self.fail = False
        self.worker.run_once(None, self.emit, True)
        st = self.worker.status["peers"]["away"]
        self.assertEqual((st["fails"], st["retry_at"], st["error"]), (0, 0.0, None))
        self.assertIn("sync.peer_up", [e for e, _ in self.events])
