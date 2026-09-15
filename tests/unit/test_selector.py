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
                   "LESSONS_SELECTOR_BREAKER_OPEN_S": "1", "LESSONS_LOG_DIR": tempfile.mkdtemp(prefix="lessons-sel-"),
                   "LESSONS_SELECTOR_ORDER_FILE": os.path.join(tempfile.mkdtemp(prefix="lessons-order-"), "order.json")})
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

    def test_sorted_by_id_whatever_the_age(self):
        rows = [dict(mem("bbbb2222"), created_at="2026-09-02"), dict(mem("aaaa1111"), created_at="2026-09-03"),
                dict(mem("cccc3333"), created_at="2026-09-01")]
        idx = selector.build_index(rows)
        self.assertLess(idx.index("aaaa1111"), idx.index("bbbb2222"))
        self.assertLess(idx.index("bbbb2222"), idx.index("cccc3333"))


def aged(i, day, **kw):
    return dict(mem(i, **kw), created_at=f"2026-09-{day:02d}")


class AppendOnlyIndex(unittest.TestCase):
    """A write must not move lines the serving model already has cached: only the end of the index may change."""

    def setUp(self):
        selector._order.update(entries=None, sorted=0, eligible=set(), full={})
        if os.path.exists(selector.ORDER_FILE):
            os.remove(selector.ORDER_FILE)
        self.rows = [aged(f"{c * 4}{d:04d}", d) for c, d in (("a", 5), ("f", 1), ("c", 3), ("e", 2), ("b", 4))]
        self.many = self.rows + [aged(f"d{n:03d}dddd", 6) for n in range(40)]      # one new line is ~2%, under the bar

    def test_a_new_memory_is_appended_and_the_old_text_is_an_exact_prefix(self):
        before = selector.ordered_index(self.many)
        after = selector.ordered_index(self.many + [aged("0000aaaa", 9)])      # sorts first by id, yet goes last
        self.assertTrue(after.startswith(before + "\n"))
        self.assertTrue(after.endswith(selector._line(aged("0000aaaa", 9))))
        self.assertEqual(selector._order["appended"], 1)

    def test_a_newer_memory_with_an_older_date_still_goes_at_the_end(self):
        before = selector.ordered_index(self.many)
        after = selector.ordered_index(self.many + [aged("9999zzzz", 1)])
        self.assertTrue(after.startswith(before + "\n"))

    def test_a_replaced_memory_keeps_its_line_until_compaction_and_resolves_to_its_successor(self):
        many = self.rows + [aged(f"d{n:03d}dddd", 6) for n in range(40)]
        before = selector.ordered_index(many)
        old = self.rows[2]                                                     # cccc0003
        succ = aged("1234abcd", 8)
        rows = [r for r in many if r is not old] + [succ]
        after = selector.ordered_index(rows)
        self.assertTrue(after.startswith(before + "\n"), "one stale line of 45 is under the compaction bar")
        self.assertEqual(selector._order["stale"], 1)
        chain = {old["id"]: succ["id"]}
        self.assertEqual(selector.resolve_picks(["cccc0003", "a" * 4 + "0005"], lambda f: chain.get(f, f)),
                         ["1234abcd", "aaaa0005"])
        self.assertEqual(selector.resolve_picks(["cccc0003"], lambda f: f), [], "removed with no successor: dropped")
        self.assertEqual(selector.resolve_picks(["cccc0003", "1234abcd"], lambda f: chain.get(f, f)), ["1234abcd"])

    def test_a_contradicted_memory_leaves_the_index_at_once(self):
        selector.ordered_index(self.many)
        low = [dict(r, confidence=0.1) if r["id"].startswith("cccc") else r for r in self.many]
        idx = selector.ordered_index(low)
        self.assertTrue(selector._order["compacted"], "one demoted line is enough to compact")
        self.assertNotIn("[cccc0003]", idx)

    def test_an_id_the_index_never_had_is_left_to_the_caller(self):
        selector.ordered_index(self.many)
        self.assertEqual(selector.resolve_picks(["abcdef12"], lambda f: f), ["abcdef12"])

    def test_compacts_when_too_much_is_stale(self):
        selector.ordered_index(self.rows)
        rows = [r for r in self.rows if not r["id"].startswith(("aaaa", "cccc"))]   # 2 of 5 lines gone: 40% stale
        idx = selector.ordered_index(rows)
        self.assertTrue(selector._order["compacted"])
        self.assertNotIn("aaaa0005", idx)
        self.assertEqual(idx, selector.build_index(rows))

    def test_a_long_unsorted_tail_is_compacted_back_into_id_order(self):
        many = self.rows + [aged(f"d{n:03d}dddd", 6) for n in range(40)]
        selector.ordered_index(many)
        added = [aged(f"{n:04d}zzzz", 9) for n in range(3)]
        idx = selector.ordered_index(many + added)
        self.assertFalse(selector._order["compacted"], "3 new of 48 is under the bar: appended")
        more = added + [aged(f"{n:04d}yyyy", 9) for n in range(3)]
        idx = selector.ordered_index(many + more)
        self.assertTrue(selector._order["compacted"], "6 unsorted of 51 passes 10%")
        self.assertEqual(idx, selector.build_index(many + more))

    def test_order_survives_a_restart(self):
        selector.ordered_index(self.many)
        grown = selector.ordered_index(self.many + [aged("0000aaaa", 9)])
        self.assertFalse(selector._order["compacted"])
        selector._order.update(entries=None, sorted=0)                         # a new process: only the file is left
        self.assertEqual(selector.ordered_index(self.many + [aged("0000aaaa", 9)]), grown)

    def test_changed_line_limits_compact_instead_of_mixing_formats(self):
        selector.ordered_index(self.rows)
        old = selector.TRIGGER_CHARS
        try:
            selector.TRIGGER_CHARS = 10
            selector._order.update(entries=None, sorted=0)
            idx = selector.ordered_index(self.rows)
            self.assertEqual(idx, selector.build_index(self.rows))
        finally:
            selector.TRIGGER_CHARS = old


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

    def test_local_extras_are_the_default_and_hosted_apis_can_drop_them(self):
        fake_llm.control(mode="none")
        self.ask()
        req = fake_llm.requests()[-1]
        self.assertEqual(req["chat_template_kwargs"], {"enable_thinking": False}, "unset: the tuned local settings")
        self.assertEqual((req["temperature"], req["max_tokens"]), (0.0, 48))
        old = selector.EXTRA_BODY
        try:
            selector.EXTRA_BODY, _ = selector._parse_extra_body("{}")
            self.ask()
            req = fake_llm.requests()[-1]
            self.assertNotIn("chat_template_kwargs", req)
            self.assertNotIn("temperature", req)
            selector.EXTRA_BODY, _ = selector._parse_extra_body('{"max_completion_tokens": 48}')
            self.ask()
            req = fake_llm.requests()[-1]
            self.assertNotIn("max_tokens", req, "OpenAI reasoning models reject max_tokens next to max_completion_tokens")
            self.assertEqual(req["max_completion_tokens"], 48)
        finally:
            selector.EXTRA_BODY = old

    def test_bad_extra_body_is_reported_not_fatal(self):
        body, err = selector._parse_extra_body("[1, 2]")
        self.assertEqual(body, {})
        self.assertIn("ignored", err)


def _anthropic_sdk() -> bool:
    import importlib.util
    return importlib.util.find_spec("anthropic") is not None


@unittest.skipUnless(_anthropic_sdk(), "anthropic SDK not installed here; runs in the test container (server stage)")
class AnthropicProvider(unittest.TestCase):
    """PROVIDER=anthropic through the real SDK against the fake Messages API. A fresh copy of the module, so a server
    already running in this process (the test container) keeps its own settings."""

    @classmethod
    def setUpClass(cls):
        import importlib.util
        fake_llm.start()
        spec = importlib.util.spec_from_file_location("selector_anthropic_under_test", os.path.join(ROOT, "selector.py"))
        cls.sel = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.sel)
        cls.sel.PROVIDER, cls.sel.MODEL = "anthropic", "claude-opus-5"
        cls.sel.ANTHROPIC_URL = f"http://127.0.0.1:{fake_llm.PORT}"
        cls.sel.KEY_FILE = os.path.join(ROOT, "tests", "fixtures", "fake_llm_key")
        cls.sel.events = None

    def setUp(self):
        fake_llm.control(reset=True)
        self.sel._breaker.update({"fails": 0, "open_until": 0.0})
        self.sel._set_box(True)
        self.sel.invalidate()

    def ask(self, **kw):
        return self.sel.select("about to push the branch", ["repo:test"], lambda: ROWS, **kw)

    def test_ids_come_back_and_the_index_is_a_cached_system_block(self):
        fake_llm.control(mode="ids", ids=["aaaa1111", "ffff6666"])
        self.assertEqual(self.ask(), ["aaaa1111", "ffff6666"])
        req = fake_llm.requests()[-1]
        self.assertTrue(req["_auth"], "the key from the key file is sent")
        self.assertEqual(req["system"][0]["cache_control"], {"type": "ephemeral"})
        self.assertIn("[aaaa1111]", req["system"][0]["text"])
        self.assertTrue(req["messages"][0]["content"].startswith("TASK: about to push the branch"))
        self.assertEqual(req["thinking"], {"type": "disabled"})
        self.assertNotIn("temperature", req, "sampling params are a 400 on current models")
        self.assertNotIn("chat_template_kwargs", req, "Chat Completions extras never reach the Messages API")

    def test_fable_keeps_thinking_on_with_room(self):
        old = self.sel.MODEL
        self.sel.MODEL = "claude-fable-5-1"
        try:
            fake_llm.control(mode="none")
            self.assertEqual(self.ask(), [])
            req = fake_llm.requests()[-1]
            self.assertNotIn("thinking", req)
            self.assertGreaterEqual(req["max_tokens"], 2048)
        finally:
            self.sel.MODEL = old

    def test_refusal_and_errors_are_outages_not_empty_answers(self):
        fake_llm.control(mode="refusal")
        self.assertIsNone(self.ask())
        fake_llm.control(mode="error", status=500)
        self.assertIsNone(self.ask())
        self.assertGreater(self.sel._breaker["open_until"], time.time(), "two failures open the breaker")

    def test_probe_needs_a_key_not_a_loaded_model(self):
        self.assertTrue(self.sel.probe())
        old = self.sel.KEY_FILE
        self.sel.KEY_FILE = "/nonexistent/key"
        try:
            if not os.environ.get("ANTHROPIC_API_KEY"):
                self.assertFalse(self.sel.probe())
                self.assertEqual(self.sel.box_state()["reason"], "no API key")
        finally:
            self.sel.KEY_FILE = old
            self.sel._set_box(True)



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
