"""Unit tests for selector.py against the fake LLM: index contents, the user turn, answer parsing, the breaker."""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
from support import fake_llm  # noqa: E402

os.environ.update({"LESSONS_SELECTOR": "1", "LESSONS_SELECTOR_URL": f"http://127.0.0.1:{fake_llm.PORT}/v1",
                   "LESSONS_SELECTOR_KEY_FILE": os.path.join(ROOT, "tests", "fixtures", "fake_llm_key"),
                   "LESSONS_SELECTOR_BREAKER_OPEN_S": "1", "LESSONS_LOG_DIR": tempfile.mkdtemp(prefix="lessons-sel-")})
import selector  # noqa: E402


def mem(i, kind="lesson", status="active", conf=0.5, pinned=False, trigger="when x", rule="do y"):
    return {"id": i + "-0000-0000", "kind": kind, "status": status, "confidence": conf, "pinned": pinned,
            "scope": "repo:test", "trigger": trigger, "rule": rule}


ROWS = [mem("aaaa1111"), mem("bbbb2222", kind="note"), mem("cccc3333", status="superseded"),
        mem("dddd4444", conf=0.2), mem("eeee5555", conf=0.1, pinned=True), mem("ffff6666", kind="finding")]


class Index(unittest.TestCase):
    def test_index_keeps_only_what_may_be_delivered(self):
        idx = selector.build_index(ROWS)
        self.assertIn("[aaaa1111]", idx)
        self.assertIn("[ffff6666]", idx, "findings are selectable at prompt time")
        self.assertNotIn("bbbb2222", idx, "notes are never in the index")
        self.assertNotIn("cccc3333", idx, "superseded memories are never in the index")
        self.assertNotIn("dddd4444", idx, "contradicted below 0.30 must stop reaching prompts too")
        self.assertIn("[eeee5555]", idx, "pinned memories stay whatever their confidence")

    def test_long_fields_are_cut(self):
        idx = selector.build_index([mem("aaaa1111", trigger="t" * 999, rule="r" * 999)])
        self.assertLess(len(idx), 999)


class UserMessage(unittest.TestCase):
    CTX = "working in: platform\nlast reply ended: ... ran the eval suite"

    def test_vague_tasks(self):
        for t in ("push it", "continue", "why does it do that?", "you should check yourself", "deploy to dev again"):
            self.assertTrue(selector.vague(t), t)
        for t in ("follow feature implementation flow", "about to push the branch and open a PR"):
            self.assertFalse(selector.vague(t), t)

    def test_context_only_with_vague_tasks(self):
        # 2026-09-11: the last reply's topic (evals) hijacked "follow feature implementation flow"
        old = selector.CTX_MODE
        try:
            selector.CTX_MODE = "vague"
            self.assertNotIn("CONTEXT", selector.user_message("follow feature implementation flow", self.CTX))
            self.assertIn("CONTEXT", selector.user_message("push it", self.CTX))
            selector.CTX_MODE = "always"
            self.assertIn("CONTEXT", selector.user_message("follow feature implementation flow", self.CTX))
        finally:
            selector.CTX_MODE = old

    def test_kind_line(self):
        self.assertTrue(selector.user_message("x y z w", None, "finding").endswith("ONLY memories of kind: finding"))


class Select(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fake_llm.start()

    def setUp(self):
        fake_llm.control(reset=True)
        selector._breaker.update({"fails": 0, "open_until": 0.0})
        selector.invalidate()

    def ask(self, **kw):
        return selector.select("about to push the branch", ["repo:test"], lambda: ROWS, **kw)

    def test_ids_are_parsed_deduped_and_capped(self):
        fake_llm.control(mode="ids", ids=["aaaa1111", "ffff6666", "aaaa1111", "eeee5555", "abcdef12"])
        self.assertEqual(self.ask(limit=3), ["aaaa1111", "ffff6666", "eeee5555"])

    def test_none_is_an_answer_not_an_outage(self):
        fake_llm.control(mode="none")
        self.assertEqual(self.ask(), [])

    def test_the_request_carries_the_index_and_the_key(self):
        fake_llm.control(mode="none")
        self.ask()
        req = fake_llm.requests()[-1]
        self.assertIn("[aaaa1111]", req["messages"][0]["content"])
        self.assertTrue(req["messages"][1]["content"].startswith("TASK: about to push the branch"))

    def test_errors_return_none_and_open_the_breaker(self):
        fake_llm.control(mode="error", status=400)
        self.assertIsNone(self.ask())
        self.assertIsNone(self.ask())
        n = len(fake_llm.requests())
        self.assertIsNone(self.ask(), "breaker open: no call made")
        self.assertEqual(len(fake_llm.requests()), n)
        time.sleep(1.1)
        fake_llm.control(mode="ids", ids=["aaaa1111"])
        self.assertEqual(self.ask(), ["aaaa1111"], "breaker closes after its window")

    def test_timeout_is_an_outage(self):
        fake_llm.control(mode="sleep", seconds=2)
        t = time.time()
        self.assertIsNone(self.ask(timeout=0.5))
        self.assertLess(time.time() - t, 1.9)

    def test_blank_task_is_not_sent(self):
        self.assertIsNone(selector.select("   ", [], lambda: ROWS))



class Box(unittest.TestCase):
    """Knowing the box is down before a prompt waits on it (2026-09-11: a prompt sat 20s against an unreachable box)."""

    def setUp(self):
        fake_llm.start()
        fake_llm.control(reset=True)
        selector._breaker.update({"fails": 0, "open_until": 0.0})
        selector._set_box(True)
        self.addCleanup(lambda: (fake_llm.start(), fake_llm.control(reset=True), selector._set_box(True)))

    def test_probe_sees_a_loaded_model(self):
        self.assertTrue(selector.probe())
        self.assertTrue(selector.box_state()["up"])

    def test_probe_sees_no_model_loaded(self):
        fake_llm.control(mode="unloaded")
        self.assertFalse(selector.probe())
        st = selector.box_state()
        self.assertEqual((st["up"], st["reason"]), (False, "no model loaded"))
        self.assertGreater(st["outage"], 0)

    def test_probe_sees_a_stopped_server(self):
        fake_llm.stop()
        self.assertFalse(selector.probe())
        self.assertEqual(selector.box_state()["reason"], "unreachable")

    def test_a_down_box_is_skipped_without_a_request(self):
        fake_llm.control(mode="unloaded")
        selector.probe()
        n = len(fake_llm.requests())
        t = time.time()
        self.assertIsNone(selector.select("about to push", ["repo:test"], lambda: ROWS, purpose="prompt"))
        self.assertLess(time.time() - t, 0.2)
        self.assertEqual(len(fake_llm.requests()), n)

    def test_a_prompt_checks_reachability_first_and_fails_in_seconds(self):
        fake_llm.stop()
        selector._box["checked"] = 0.0          # last check long ago, box still believed up
        t = time.time()
        self.assertIsNone(selector.select("about to push", ["repo:test"], lambda: ROWS, purpose="prompt", timeout=20))
        self.assertLess(time.time() - t, 2.5)
        self.assertFalse(selector.box_state()["up"])

    def test_recovery_reopens_the_path(self):
        fake_llm.control(mode="unloaded")
        selector.probe()
        fake_llm.control(mode="ids", ids=["aaaa1111"])
        self.assertTrue(selector.probe())
        self.assertEqual(selector.select("about to push", ["repo:test"], lambda: ROWS), ["aaaa1111"])


if __name__ == "__main__":
    unittest.main()
