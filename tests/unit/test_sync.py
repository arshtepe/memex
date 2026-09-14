"""sync.py: merge rules, the local operation log, the clock and operation validation (keys and TLS: tests/server_unit)."""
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
    d = tempfile.mkdtemp(prefix="lessons-sync-")
    os.environ.update({"LESSONS_SYNC_DB": os.path.join(d, "sync.sqlite"), "LESSONS_TLS_DIR": os.path.join(d, "tls"),
                       "LESSONS_NODE_ID": node})
    import sync
    return importlib.reload(sync)


def op(h, t, body, mem="m1", origin="pc", oid=None):
    return {"op_id": oid or f"{origin}-{h}-{t}", "hlc": h, "origin": origin, "mem": mem, "type": t, "body": body}


H1, H2, H3, H4 = "0000000001000.00000.mac", "0000000002000.00000.pc", "0000000003000.00000.mac", "0000000004000.00000.pc"
EMPTY = lambda: {"lww": {}, "delta": {}, "chunks": {}, "deleted": None, "sup": []}  # noqa: E731


class Merge(unittest.TestCase):
    def setUp(self):
        self.s = fresh()

    def run_all(self, ops):
        d = EMPTY()
        for o in ops:
            d = self.s.fold(d, o)
        return self.s.view(d)

    def test_order_of_arrival_does_not_matter(self):
        ops = [op(H1, "set", {"fields": {"rule": "old", "kind": "fact"}}), op(H3, "set", {"fields": {"rule": "new"}}),
               op(H2, "delta", {"field": "times_helped", "delta": 1}), op(H4, "append", {"field": "evidence", "text": "B"})]
        self.assertEqual(self.run_all(ops), self.run_all(list(reversed(ops))))

    def test_last_writer_wins_per_field(self):
        v = self.run_all([op(H3, "set", {"fields": {"rule": "mac says"}}), op(H2, "set", {"fields": {"rule": "pc says", "verify": "x"}})])
        self.assertEqual((v["rule"], v["verify"]), ("mac says", "x"))

    def test_concurrent_feedback_adds_up(self):
        v = self.run_all([op(H1, "set", {"fields": {"times_helped": 0, "confidence": 0.5}}),
                          op(H2, "delta", {"field": "times_helped", "delta": 1}, origin="pc"),
                          op(H3, "delta", {"field": "times_helped", "delta": 1}, origin="mac"),
                          op(H2, "delta", {"field": "confidence", "delta": 0.15}, origin="pc", oid="c1"),
                          op(H3, "delta", {"field": "confidence", "delta": 0.15}, origin="mac", oid="c2")])
        self.assertEqual((v["times_helped"], v["confidence"]), (2, 0.8))

    def test_an_absolute_write_resets_the_base(self):
        v = self.run_all([op(H1, "delta", {"field": "times_helped", "delta": 5}), op(H2, "set", {"fields": {"times_helped": 1}}),
                          op(H3, "delta", {"field": "times_helped", "delta": 1})])
        self.assertEqual(v["times_helped"], 2)

    def test_confidence_is_clamped(self):
        v = self.run_all([op(H1, "set", {"fields": {"confidence": 0.9}}), op(H2, "delta", {"field": "confidence", "delta": 0.3})])
        self.assertEqual(v["confidence"], 1.0)

    def test_evidence_appends_merge_in_clock_order(self):
        v = self.run_all([op(H1, "set", {"fields": {"evidence": "base"}}), op(H4, "append", {"field": "evidence", "text": "|pc"}),
                          op(H3, "append", {"field": "evidence", "text": "|mac"})])
        self.assertEqual(v["evidence"], "base|mac|pc")

    def test_concurrent_supersede_is_flagged(self):
        v = self.run_all([op(H2, "set", {"fields": {"status": "superseded", "superseded_by": "succ-pc"}}),
                          op(H3, "set", {"fields": {"status": "superseded", "superseded_by": "succ-mac"}})])
        self.assertEqual(v["superseded_by"], "succ-mac")
        self.assertIn("succ-mac", v["needs_review"])
        self.assertIn("succ-pc", v["needs_review"])

    def test_same_op_twice_changes_nothing(self):
        o = op(H2, "delta", {"field": "times_helped", "delta": 1})
        self.assertEqual(self.run_all([o, o])["times_helped"], 1)


class Store(unittest.TestCase):
    def setUp(self):
        self.s = fresh()
        self.written = {}

    def materialize(self, mem, v):
        self.written[mem] = v

    def test_local_update_becomes_increments_appends_and_sets(self):
        self.s.record_put("m1", {"rule": "r", "times_helped": 0, "confidence": 0.5, "evidence": "e", "user_id": "artem"})
        self.s.record_update("m1", {"times_helped": 1, "confidence": 0.65, "evidence": "e\n[helped] ok", "status": "active"})
        types = [o["type"] for o in self.s.ops_after(0)]
        self.assertEqual(types, ["set", "delta", "delta", "append", "set"])
        self.assertNotIn("user_id", self.s.ops_after(0)[0]["body"]["fields"], "the owner id is per server")

    def test_apply_is_idempotent_and_materializes(self):
        ops = [op(H2, "set", {"fields": {"data": "x", "rule": "r"}}), op(H4, "delta", {"field": "times_helped", "delta": 1})]
        self.assertEqual(self.s.apply(ops, self.materialize)["applied"], 2)
        self.assertEqual(self.s.apply(ops, self.materialize)["skipped"], 2)
        self.assertEqual(self.written["m1"]["times_helped"], 1)

    def test_tombstone_wins_over_older_writes_arriving_late(self):
        self.s.apply([op(H3, "delete", {})], self.materialize)
        self.s.apply([op(H2, "set", {"fields": {"data": "x"}})], self.materialize)
        self.assertIsNone(self.written["m1"])

    def test_peer_can_see_everything_after_a_cursor(self):
        for i in range(3):
            self.s.record_put(f"m{i}", {"rule": str(i)})
        ops = self.s.ops_after(1)
        self.assertEqual([o["seq"] for o in ops], [2, 3])
        self.assertEqual(self.s.ops_after(0, exclude_origin="mac"), [])


class Clock(unittest.TestCase):
    def test_monotonic_and_ahead_of_peers(self):
        s = fresh()
        a = s.tick()
        future = f"{int(time.time() * 1000) + 60000:013d}.00007.pc"
        b = s.tick(future)
        c = s.tick()
        self.assertTrue(a < b < c)
        self.assertGreater(b, future)


class Validation(unittest.TestCase):
    def setUp(self):
        self.s = fresh(node="mac")

    def test_good_op(self):
        self.assertIsNone(self.s.valid_op(op(H2, "set", {"fields": {"rule": "x"}}), "pc"))

    def test_forged_or_malformed_ops_are_refused(self):
        bad = [op(H2, "set", {"fields": {}}, origin="mac"), op(H2, "drop_table", {}), op("nope", "set", {"fields": {}}),
               op(H2, "delta", {"field": "rule", "delta": 1}), op(H2, "append", {"field": "rule", "text": "x"}),
               op(H2, "set", {"fields": {"rule": "x" * 300_000}}),
               op(f"{int(time.time() * 1000) + 3 * 86400000:013d}.00000.pc", "set", {"fields": {}}), "not a dict"]
        for b in bad:
            self.assertIsNotNone(self.s.valid_op(b, "pc"), b if isinstance(b, str) else b["type"])


if __name__ == "__main__":
    unittest.main()
