"""Unit tests for selector.py against the fake LLM: index contents, the user turn, answer parsing, the breaker."""
from __future__ import annotations

import os
import sys
import json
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
    CTX = "working in: monorepo\nlast reply ended: ... ran the eval suite"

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
        selector._box["woke"] = 0.0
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
        url = selector.current()["url"]
        with models(selector, {"provider": "openai", "url": url, "model": "fake-selector", "extra_body": {}}):
            self.ask()
            req = fake_llm.requests()[-1]
            self.assertNotIn("chat_template_kwargs", req)
            self.assertNotIn("temperature", req)
        with models(selector, {"provider": "openai", "url": url, "model": "fake-selector",
                               "extra_body": {"max_completion_tokens": 48}}):
            self.ask()
            req = fake_llm.requests()[-1]
            self.assertNotIn("max_tokens", req, "OpenAI reasoning models reject max_tokens next to max_completion_tokens")
            self.assertEqual(req["max_completion_tokens"], 48)

    def test_bad_extra_body_is_reported_not_fatal(self):
        body, err = selector._parse_extra_body("[1, 2]")
        self.assertEqual(body, {})
        self.assertIn("ignored", err)


class ViaPeer(unittest.TestCase):
    """selector.VIA: a paired peer on the model box selects for this server, so the two share one cached index
    (2026-09-16: two servers with differently ordered indexes evicted each other's prefix on every switch)."""

    @classmethod
    def setUpClass(cls):
        fake_llm.start()

    def setUp(self):
        fake_llm.control(reset=True)
        selector._breaker.update({"fails": 0, "open_until": 0.0})
        selector._via.update(ok=0, failed=0, last_error="", down_until=0.0, undecided_until=0.0, streak=0, inflight=0)
        selector.invalidate()
        self.sent = []
        self.addCleanup(setattr, selector, "VIA", selector.VIA)
        self.addCleanup(selector.set_remote, selector._remote)
        selector.VIA = "pc"

    def peer(self, answer=None, raises=None):
        def fn(body):
            self.sent.append(body)
            if raises:
                raise raises
            return answer
        selector.set_remote(fn)

    def ask(self, **kw):
        return selector.select("about to push the branch", ["repo:test"], lambda: ROWS, **kw)

    def test_the_peer_selects_and_the_box_is_not_called(self):
        self.peer({"ids": ["aaaa1111", "ffff6666", "eeee5555", "abcdef12"]})
        self.assertEqual(self.ask(limit=2, context="ctx", purpose="prompt", timeout=20), ["aaaa1111", "ffff6666"])
        self.assertEqual(fake_llm.requests(), [], "a delegated selection must not touch the box from here")
        # a prompt waits at most VIA_PROMPT_S for the peer, inside the prompt hook's 24 s (2026-12-09: 25 s waits)
        self.assertEqual(self.sent[-1], {"situation": "about to push the branch", "limit": 2, "context": "ctx",
                                         "timeout": selector.VIA_PROMPT_S, "kind": None, "purpose": "prompt"})
        self.assertLess(selector.VIA_PROMPT_S + 2, 24)

    def test_the_peers_none_and_empty_are_answers(self):
        self.peer({"ids": None})
        self.assertIsNone(self.ask(), "the peer's box could not decide: the same box, so no second try here")
        selector._via["undecided_until"] = 0.0
        self.peer({"ids": []})
        self.assertEqual(self.ask(), [])
        self.assertEqual(fake_llm.requests(), [])

    def test_a_peer_that_could_not_decide_is_not_asked_again_for_a_while(self):
        self.peer({"ids": None})
        self.assertIsNone(self.ask(purpose="prompt"))
        self.assertIsNone(self.ask(purpose="prompt"))
        self.assertEqual(len(self.sent), 1, "its box is down: no round trip per prompt meanwhile")
        self.assertEqual(fake_llm.requests(), [], "and no direct call to that same box either")
        selector._via["undecided_until"] = time.time() - 1
        self.peer({"ids": ["ffff6666"]})
        self.assertEqual(self.ask(purpose="prompt"), ["ffff6666"])

    def test_while_the_peer_fails_only_one_call_waits_on_it(self):
        # 2026-12-09: 17 calls in flight each waited out a dead peer's 10-14 s timeout
        import threading
        gate = threading.Event()
        started = []

        def slow(body):
            started.append(body)
            gate.wait(5)
            raise TimeoutError("timed out")
        selector.set_remote(slow)
        selector._via["streak"] = 1                  # the peer failed before
        fake_llm.control(mode="none")
        t = threading.Thread(target=self.ask)
        t.start()
        for _ in range(50):
            if started:
                break
            time.sleep(0.01)
        t0 = time.time()
        for _ in range(5):
            self.ask()
        self.assertLess(time.time() - t0, 2, "the others do not wait on the peer while one probes it")
        gate.set()
        t.join()
        self.assertEqual(len(started), 1)
        self.assertEqual(selector._via["inflight"], 0)

    def test_an_unreachable_peer_falls_back_to_the_box_and_is_skipped_for_a_while(self):
        self.peer(raises=ConnectionRefusedError("peer down"))
        fake_llm.control(mode="ids", ids=["aaaa1111"])
        self.assertEqual(self.ask(), ["aaaa1111"])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.ask(), ["aaaa1111"])
        self.assertEqual(len(self.sent), 1, "no second attempt at a peer that just failed")
        self.assertIn("peer down", selector.index_status()["via"]["last_error"])

    def test_the_peer_is_tried_again_after_the_retry_window(self):
        self.peer(raises=ConnectionRefusedError("peer down"))
        fake_llm.control(mode="none")
        self.ask()
        selector._via["down_until"] = time.time() - 1
        self.peer({"ids": ["ffff6666"]})
        self.assertEqual(self.ask(), ["ffff6666"])

    def test_the_retry_window_grows_with_each_failure_in_a_row(self):
        self.peer(raises=TimeoutError("timed out"))
        fake_llm.control(mode="none")
        waits = []
        for _ in range(4):
            selector._via["down_until"] = 0.0
            self.ask()
            waits.append(round(selector._via["down_until"] - time.time()))
        self.assertEqual(len(self.sent), 4)
        self.assertEqual(waits, [round(selector.VIA_RETRY_S * f) for f in (1, 2, 4, 8)])
        for _ in range(10):
            selector._via["down_until"] = 0.0
            self.ask()
        self.assertLessEqual(selector._via["down_until"] - time.time(), selector.VIA_RETRY_MAX_S + 1)

    def test_a_peer_the_sync_loop_cannot_reach_is_not_asked(self):
        fake_llm.control(mode="ids", ids=["aaaa1111"])
        up = {"ok": False}
        selector.set_remote(lambda body: self.sent.append(body) or {"ids": ["ffff6666"]}, up=lambda: up["ok"])
        self.assertEqual(self.ask(), ["aaaa1111"])
        self.assertEqual(self.sent, [], "no prompt waits on a peer the sync loop already knows is away")
        up["ok"] = True
        self.assertEqual(self.ask(), ["ffff6666"])

    def test_serving_a_peer_never_passes_the_request_on(self):
        self.peer({"ids": ["ffff6666"]})
        fake_llm.control(mode="ids", ids=["aaaa1111"])
        self.assertEqual(self.ask(delegate=False), ["aaaa1111"])
        self.assertEqual(self.sent, [])

    def test_no_warm_up_from_here_while_the_peer_serves(self):
        self.peer({"ids": []})
        fake_llm.control(mode="none")
        selector.warm(lambda: ROWS)
        self.assertEqual(fake_llm.requests(), [], "a warm-up from here would evict the peer's cached index")

    def test_without_a_peer_nothing_changes(self):
        selector.VIA = ""
        self.peer({"ids": ["ffff6666"]})
        fake_llm.control(mode="ids", ids=["aaaa1111"])
        self.assertEqual(self.ask(), ["aaaa1111"])
        self.assertEqual(self.sent, [])


class ContextAdmission(unittest.TestCase):
    """One loaded context is shared by LM Studio's slots and every call carries the whole index: calls are admitted only
    while they fit (2026-09-16: a prompt, a phase lookup and a warm-up overlapped past 60,160 tokens and all failed)."""

    @classmethod
    def setUpClass(cls):
        fake_llm.start()

    def setUp(self):
        fake_llm.control(reset=True)
        selector._breaker.update({"fails": 0, "open_until": 0.0})
        selector.invalidate()
        self.addCleanup(selector._ctx.update, dict(selector._ctx))
        self.addCleanup(setattr, selector, "VIA", selector.VIA)
        selector.VIA = ""
        selector._ctx.update(loaded=0, in_flight=0, calls=0, urgent=0, waiting=0, refused=0)

    def ask(self, **kw):
        return selector.select("about to push the branch", ["repo:test"], lambda: ROWS, **kw)

    def test_the_probe_reads_the_loaded_context(self):
        fake_llm.control(mode="none", context=32768)
        self.assertEqual(selector.check_model(selector.current())[0], True)
        self.assertEqual(selector.context_budget(), 32768)

    def test_a_background_lookup_steps_aside_when_the_context_is_full(self):
        selector._ctx.update(loaded=1000, in_flight=900, calls=1)
        fake_llm.control(mode="ids", ids=["aaaa1111"])
        self.assertIsNone(self.ask(purpose="phase"))
        self.assertEqual(fake_llm.requests(), [], "it must not even reach the box")
        self.assertEqual(selector._breaker["fails"], 0, "congestion is not a failing box")

    def test_a_prompt_waits_for_room_and_then_runs(self):
        fake_llm.control(mode="ids", ids=["aaaa1111"])
        selector._ctx.update(loaded=1000, in_flight=900, calls=1, urgent=1)
        import threading
        threading.Timer(0.4, selector._release, args=(900, "prompt")).start()
        t0 = time.time()
        self.assertEqual(self.ask(purpose="prompt", timeout=10), ["aaaa1111"])
        self.assertGreaterEqual(time.time() - t0, 0.35)
        self.assertEqual(selector._ctx["in_flight"], 0, "its own reservation is released afterwards")

    def test_a_prompt_that_never_gets_room_gives_up_without_opening_the_breaker(self):
        selector._ctx.update(loaded=1000, in_flight=900, calls=1, urgent=1)
        self.addCleanup(setattr, selector, "CTX_WAIT", selector.CTX_WAIT)
        selector.CTX_WAIT = 0.3
        self.assertIsNone(self.ask(purpose="prompt", timeout=10))
        self.assertIsNone(self.ask(purpose="prompt", timeout=10))
        self.assertEqual(selector._breaker["open_until"], 0.0)

    def test_one_prompt_at_a_time_even_when_two_would_fit(self):
        selector._ctx.update(loaded=10 ** 6, in_flight=100, calls=1, urgent=1)
        self.assertFalse(selector._admit(100, "phase", 0), "a background lookup never starts beside a live call")
        self.assertFalse(selector._admit(100, "prompt", 0.1), "only one slot holds the warm index")
        selector._release(100, "prompt")
        self.assertTrue(selector._admit(100, "prompt", 0))
        selector._release(100, "prompt")

    def test_a_warm_up_in_flight_never_blocks_a_prompt(self):
        # 2026-09-16: a warm-up hung against a stopped model held the only lane and a prompt went to the fallback
        selector._ctx.update(loaded=10 ** 6)
        self.assertTrue(selector._admit(500, "rebuild", 0))
        self.assertTrue(selector._admit(500, "prompt", 0))
        self.assertFalse(selector._admit(500, "phase", 0))
        selector._release(500, "prompt")
        selector._release(500, "rebuild")
        self.assertEqual((selector._ctx["calls"], selector._ctx["urgent"], selector._ctx["in_flight"]), (0, 0, 0))

    def test_a_prompt_still_waits_when_a_warm_up_leaves_no_context_room(self):
        selector._ctx.update(loaded=1000)
        self.assertTrue(selector._admit(900, "rebuild", 0))
        self.assertFalse(selector._admit(900, "prompt", 0.1), "overflowing the context would fail both calls")
        selector._release(900, "rebuild")

    def test_a_lone_call_is_admitted_even_when_it_is_bigger_than_the_budget(self):
        selector._ctx.update(loaded=10)
        fake_llm.control(mode="none")
        self.assertEqual(self.ask(purpose="prompt"), [])

    def test_a_failed_call_releases_its_room(self):
        selector._ctx.update(loaded=10 ** 6)
        fake_llm.control(mode="error", status=500)
        self.assertIsNone(self.ask(purpose="prompt"))
        self.assertEqual(selector._ctx["in_flight"], 0)

    def test_a_write_warm_up_yields_to_live_calls_and_is_retried(self):
        selector._ctx.update(loaded=1000, in_flight=900, calls=1)
        selector._stale.clear()
        selector._rebuild_since.clear()
        self.addCleanup(selector._rebuild_since.clear)
        fake_llm.control(mode="none")
        selector._rebuild_now(lambda: ROWS)
        self.assertEqual(fake_llm.requests(), [], "no warm-up while a live call holds the context")
        self.assertTrue(selector._stale.is_set(), "the keeper is asked to try again")
        self.assertIsNone(selector._cache["text"], "the old index stays live until the new one is warmed")
        selector._release(900, "phase")
        selector._stale.clear()
        selector._rebuild_now(lambda: ROWS)
        self.assertEqual(len(fake_llm.requests()), 1)
        self.assertIsNotNone(selector._cache["text"])


class models:
    """Run a block with a given model list on a selector module, then put the old list back."""

    def __init__(self, sel, *entries):
        self.sel, self.entries = sel, entries

    def __enter__(self):
        self.old = (self.sel.MODELS, dict(self.sel._active))
        self.sel.MODELS = [self.sel.model_entry(e, i) for i, e in enumerate(self.entries)]
        self.sel._active.update(i=0, promote_checked=0.0)
        self.sel._anthropic_clients.clear()
        return self.sel

    def __exit__(self, *exc):
        self.sel.MODELS, active = self.old
        self.sel._active.clear()
        self.sel._active.update(active)


class DomainModels(unittest.TestCase):
    """A model with `domains` (e.g. a work key) answers only that domain's sessions, only when the shared chain cannot,
    from that domain's memories only; it is never in the shared failover chain."""

    def setUp(self):
        fake_llm.start()
        fake_llm.control(reset=True)
        selector._breaker.update({"fails": 0, "open_until": 0.0})
        selector._set_box(True)
        selector.invalidate()
        selector._dom_breaker.clear()
        url = f"http://127.0.0.1:{fake_llm.PORT}/v1"
        self.shared = {"name": "lan", "provider": "openai", "url": url, "model": "fake-selector"}
        self.work = {"name": "work", "provider": "openai", "url": url, "model": "work-model", "extra_body": {},
                     "domains": ["globex"]}
        self.old = (selector.MODELS, selector.DOMAIN_MODELS, dict(selector._active))
        selector.MODELS, selector.DOMAIN_MODELS = selector.split_models(
            [selector.model_entry(e, i) for i, e in enumerate((self.shared, self.work))])
        selector._active.update(i=0)

        def restore():
            selector.MODELS, selector.DOMAIN_MODELS, active = self.old
            selector._active.update(active)
            selector._set_box(True)
            selector.invalidate()
            fake_llm.control(reset=True)
        self.addCleanup(restore)

    def ask(self, **kw):
        work_rows = [ROWS[0]]                       # what domain_filter leaves for the domain: aaaa1111 only
        return selector.select("about to push the branch", ["repo:test"], lambda: ROWS,
                               domain_loader=lambda: work_rows, **kw)

    def test_an_answer_without_ids_or_none_is_not_an_answer(self):
        self.assertEqual(selector._parse_ids("aaaa1111, ffff6666", 3), ["aaaa1111", "ffff6666"])
        self.assertEqual(selector._parse_ids("NONE", 3), [])
        self.assertIsNone(selector._parse_ids("The task is vague, so I need more context", 3))
        self.assertIsNone(selector._parse_ids("3576,3547,3548,3543", 3), "PR numbers are not memory ids")

    def test_effort_is_only_for_anthropic(self):
        self.assertEqual(selector.model_entry({**self.work, "provider": "anthropic", "effort": "low"})["effort"], "low")
        with self.assertRaises(ValueError):
            selector.model_entry({**self.work, "effort": "low"})          # openai
        with self.assertRaises(ValueError):
            selector.model_entry({**self.work, "provider": "anthropic", "effort": "max"})

    def test_the_work_model_is_not_in_the_shared_chain(self):
        self.assertEqual([m["name"] for m in selector.MODELS], ["lan"])
        self.assertEqual({d: [m["name"] for m in ms] for d, ms in selector.DOMAIN_MODELS.items()}, {"globex": ["work"]})

    def test_only_domain_models_listed_keeps_the_single_shared_model(self):
        shared, by_domain = selector.split_models([selector.model_entry(self.work)])
        self.assertEqual(len(shared), 1)
        self.assertFalse(shared[0]["domains"])
        self.assertIn("globex", by_domain)

    def test_bad_domains_value_is_refused(self):
        with self.assertRaises(ValueError):
            selector.model_entry({**self.work, "domains": "globex"})

    def test_shared_down_work_session_gets_the_work_model_with_only_its_memories(self):
        selector._set_box(False, "unreachable")
        fake_llm.control(mode="ids", ids=["aaaa1111"])
        self.assertEqual(self.ask(domain="globex"), ["aaaa1111"])
        reqs = fake_llm.requests()
        self.assertEqual([r.get("model") for r in reqs], ["work-model"])
        system = json.dumps(reqs[0])
        self.assertIn("aaaa1111", system)
        self.assertNotIn("ffff6666", system, "memories outside the domain never reach its model")

    def test_the_work_model_is_told_what_the_session_was_shown(self):
        """2026-12-22: 207 of 508 work prompts printed nothing, every pick being one the hook had already printed."""
        selector._set_box(False, "unreachable")
        fake_llm.control(mode="ids", ids=["aaaa1111"])
        self.assertEqual(self.ask(domain="globex", given=["aaaa1111", "ffff6666"]), [], "a repeat is dropped")
        system, user = (m["content"] for m in fake_llm.requests()[-1]["messages"])
        self.assertIn("ALREADY SHOWN", user)
        self.assertIn("aaaa1111", user)
        self.assertNotIn("ffff6666", user, "an id outside the domain's index is not sent")
        self.assertNotIn("ALREADY SHOWN", system, "the cached index prefix stays the same")
        self.assertEqual(self.ask(domain="globex", given=["ffff6666"]), ["aaaa1111"])
        self.assertNotIn("ALREADY SHOWN", fake_llm.requests()[-1]["messages"][1]["content"])
        old, selector.GIVEN = selector.GIVEN, False
        self.addCleanup(setattr, selector, "GIVEN", old)
        self.assertEqual(self.ask(domain="globex", given=["aaaa1111"]), ["aaaa1111"], "switched off: as before")

    def test_shared_down_other_sessions_get_nothing_from_the_work_model(self):
        selector._set_box(False, "unreachable")
        fake_llm.control(mode="ids", ids=["aaaa1111"])
        self.assertIsNone(self.ask())
        self.assertIsNone(self.ask(domain="other"))
        self.assertIsNone(self.ask(domain="globex", purpose="phase"), "background lookups never spend the key")
        self.assertEqual(fake_llm.requests(), [])

    def test_shared_up_the_work_model_is_not_called(self):
        fake_llm.control(mode="ids", ids=["ffff6666"])
        self.assertEqual(self.ask(domain="globex"), ["ffff6666"])
        self.assertEqual([r.get("model") for r in fake_llm.requests()], ["fake-selector"])

    def test_a_failing_work_model_opens_its_own_breaker(self):
        selector._set_box(False, "unreachable")
        fake_llm.control(mode="error", status=500)
        self.assertIsNone(self.ask(domain="globex"))
        self.assertIsNone(self.ask(domain="globex"))
        self.assertGreater(selector._dom_breaker["work"]["open_until"], time.time())
        n = len(fake_llm.requests())
        self.assertIsNone(self.ask(domain="globex"))
        self.assertEqual(len(fake_llm.requests()), n, "an open breaker sends nothing")
        self.assertEqual(selector._breaker["open_until"], 0.0, "the shared breaker is not touched")

    def test_a_write_rebuilds_the_domain_index_but_not_on_every_write(self):
        selector._set_box(False, "unreachable")
        fake_llm.control(mode="none")
        self.ask(domain="globex")
        built = selector._dom_cache["globex"]["built"]
        selector.mark_stale()
        self.ask(domain="globex")
        self.assertEqual(selector._dom_cache["globex"]["built"], built, "too soon: the cached prefix is kept")
        selector._dom_cache["globex"]["built"] -= selector.DOMAIN_REBUILD_S
        self.ask(domain="globex")
        self.assertGreater(selector._dom_cache["globex"]["built"], built)


class ModelList(unittest.TestCase):
    """An ordered list: the first model that is up serves; lower ones take over when it goes down, and the server moves
    back up, not often, once a higher one answers again."""

    def setUp(self):
        fake_llm.start()
        fake_llm.control(reset=True)
        selector._breaker.update({"fails": 0, "open_until": 0.0})
        selector._set_box(True)
        selector.invalidate()
        self.url = f"http://127.0.0.1:{fake_llm.PORT}/v1"
        self.addCleanup(lambda: (fake_llm.control(reset=True), selector._set_box(True)))

    def entries(self):
        return ({"name": "big", "provider": "openai", "url": self.url, "model": "big-model"},
                {"name": "small", "provider": "openai", "url": self.url, "model": "fake-selector"})

    def test_the_list_parses_from_the_environment_and_a_bad_one_falls_back_to_the_single_model(self):
        old = os.environ.get("LESSONS_SELECTOR_MODELS")
        try:
            os.environ["LESSONS_SELECTOR_MODELS"] = json.dumps({"models": list(self.entries())})
            ms, err = selector.load_models()
            self.assertEqual(([m["name"] for m in ms], err), (["big", "small"], ""))
            os.environ["LESSONS_SELECTOR_MODELS"] = json.dumps([{"provider": "azure", "model": "x"}])
            ms, err = selector.load_models()
            self.assertEqual(len(ms), 1, "a bad list is never half-used")
            self.assertIn("provider must be one of", err)
        finally:
            if old is None:
                os.environ.pop("LESSONS_SELECTOR_MODELS", None)
            else:
                os.environ["LESSONS_SELECTOR_MODELS"] = old

    def test_a_relative_key_file_lives_in_the_secrets_dir_and_urls_expand(self):
        os.environ["SELECTOR_TEST_URL"] = self.url
        m = selector.model_entry({"provider": "openai", "url": "${SELECTOR_TEST_URL}", "model": "m", "key_file": "x.key"})
        self.assertEqual(m["url"], self.url)
        self.assertEqual(m["key_file"], os.path.join(selector.KEY_DIR, "x.key"))
        self.assertEqual(selector.model_entry({"provider": "anthropic", "model": "claude-haiku-4-5"})["url"],
                         "https://api.anthropic.com")

    def test_first_model_down_the_next_one_serves(self):
        fake_llm.control(mode="ids", ids=["aaaa1111"], loaded=["fake-selector"])      # big-model is not loaded
        with models(selector, *self.entries()):
            self.assertFalse(selector.probe(), "with a list, the model named must be the one loaded")
            self.assertTrue(selector.failover("test"))
            self.assertEqual(selector.current()["name"], "small")
            self.assertTrue(selector.box_state()["up"])
            self.assertEqual(selector.select("about to push", ["repo:test"], lambda: ROWS), ["aaaa1111"])
            self.assertEqual(fake_llm.requests()[-1]["model"], "fake-selector")

    def test_nothing_up_stays_down(self):
        fake_llm.control(mode="unloaded")
        with models(selector, *self.entries()):
            self.assertFalse(selector.probe())
            self.assertFalse(selector.failover("test"))
            self.assertEqual(selector.current()["name"], "big")

    def test_moves_back_up_only_when_the_check_is_due_and_the_model_warms(self):
        fake_llm.control(mode="none", loaded=["fake-selector"])
        with models(selector, *self.entries()):
            selector.failover("test")
            self.assertEqual(selector.current()["name"], "small")
            fake_llm.control(mode="none", loaded=["big-model", "fake-selector"])
            old = selector.PROMOTE_EVERY
            try:
                selector.PROMOTE_EVERY = 3600
                selector._active["promote_checked"] = time.time()
                self.assertFalse(selector.promote_check(), "not due yet: no probe of the models above")
                self.assertEqual(selector.current()["name"], "small")
                selector._active["promote_checked"] = 0.0
                with selector._lock:
                    selector._cache["text"] = "INDEX"
                n = len(fake_llm.requests())
                self.assertTrue(selector.promote_check())
                self.assertEqual(selector.current()["name"], "big")
                warm = fake_llm.requests()[n]
                self.assertEqual((warm["model"], warm["messages"][0]["content"]), ("big-model", "INDEX"),
                                 "the model moved up to is warmed with the index before it serves")
            finally:
                selector.PROMOTE_EVERY = old
                selector.invalidate()

    def test_a_single_model_accepts_whatever_is_loaded(self):
        fake_llm.control(mode="none", loaded=["something-else"])
        with models(selector, {"provider": "openai", "url": self.url, "model": "qwen/qwen3.8-27b"}):
            self.assertTrue(selector.probe(), "one model: LM Studio serves the loaded model under the requested name")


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
        cls.sel.events = None
        cls.key = os.path.join(ROOT, "tests", "fixtures", "fake_llm_key")
        cls.use("claude-opus-5")

    @classmethod
    def use(cls, model, key_file=None):
        cls.sel.MODELS = [cls.sel.model_entry({"provider": "anthropic", "model": model, "url": f"http://127.0.0.1:{fake_llm.PORT}",
                                               "key_file": key_file or cls.key})]
        cls.sel._active.update(i=0)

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

    def test_effort_turns_adaptive_thinking_on(self):
        self.sel.MODELS = [self.sel.model_entry({"provider": "anthropic", "model": "claude-haiku-5-5", "effort": "low",
                                                 "url": f"http://127.0.0.1:{fake_llm.PORT}", "key_file": self.key})]
        try:
            fake_llm.control(mode="ids", ids=["aaaa1111"])
            self.assertEqual(self.ask(), ["aaaa1111"])
            req = fake_llm.requests()[-1]
            self.assertEqual(req["thinking"], {"type": "adaptive"})
            self.assertEqual(req["output_config"], {"effort": "low"})
            self.assertGreaterEqual(req["max_tokens"], 2048, "room to think before the ids")
        finally:
            self.use("claude-opus-5")

    def test_fable_keeps_thinking_on_with_room(self):
        self.use("claude-fable-5-1")
        try:
            fake_llm.control(mode="none")
            self.assertEqual(self.ask(), [])
            req = fake_llm.requests()[-1]
            self.assertNotIn("thinking", req)
            self.assertGreaterEqual(req["max_tokens"], 2048)
        finally:
            self.use("claude-opus-5")

    def test_refusal_and_errors_are_outages_not_empty_answers(self):
        fake_llm.control(mode="refusal")
        self.assertIsNone(self.ask())
        fake_llm.control(mode="error", status=500)
        self.assertIsNone(self.ask())
        self.assertGreater(self.sel._breaker["open_until"], time.time(), "two failures open the breaker")

    def test_probe_needs_a_key_not_a_loaded_model(self):
        self.assertTrue(self.sel.probe())
        self.use("claude-opus-5", key_file="/nonexistent/key")
        try:
            if not os.environ.get("ANTHROPIC_API_KEY"):
                self.assertFalse(self.sel.probe())
                self.assertEqual(self.sel.box_state()["reason"], "no API key")
        finally:
            self.use("claude-opus-5")
            self.sel._set_box(True)



class Box(unittest.TestCase):
    """Knowing the box is down before a prompt waits on it (2026-09-11: a prompt sat 20s against an unreachable box)."""

    def setUp(self):
        fake_llm.start()
        fake_llm.control(reset=True)
        selector._breaker.update({"fails": 0, "open_until": 0.0})
        selector._box["woke"] = 0.0
        selector._set_box(True)
        was = selector.WAKE_ENABLED
        selector.WAKE_ENABLED = True     # ships off (a shared GPU); these cover it once turned on
        self.addCleanup(lambda: (fake_llm.start(), fake_llm.control(reset=True), selector._set_box(True),
                                 setattr(selector, "WAKE_ENABLED", was)))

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

    def test_an_unloaded_box_is_asked_to_load_and_comes_back(self):
        """2026-09-17: the box answered but had unloaded its model, the probe only lists models, and it stayed down
        for two days while every prompt fell back to the shortlist."""
        fake_llm.control(mode="unloaded")
        self.assertFalse(selector.probe())
        self.assertEqual(selector.box_state()["reason"], "no model loaded")
        n = len(fake_llm.requests())
        fake_llm.control(mode="ids", ids=["aaaa1111"])      # stands in for LM Studio JIT-loading on the request
        self.assertTrue(selector.wake())
        self.assertEqual(len(fake_llm.requests()), n + 1, "the wake is one request, not a retry loop")
        self.assertTrue(selector.box_state()["up"])

    def test_a_wake_is_rate_limited_and_only_for_an_unloaded_box(self):
        fake_llm.control(mode="unloaded")
        selector.probe()
        n = len(fake_llm.requests())
        self.assertFalse(selector.wake(), "the box is still unloaded after the wake")
        self.assertEqual(len(fake_llm.requests()), n + 1)
        self.assertFalse(selector.wake(), "within WAKE_EVERY: no second request")
        self.assertEqual(len(fake_llm.requests()), n + 1)
        selector._box["woke"] = 0.0
        selector._box["reason"] = "unreachable"             # nothing to wake: a box that is off or asleep
        self.assertFalse(selector.wake())
        self.assertEqual(len(fake_llm.requests()), n + 1)

    def test_a_failed_wake_leaves_the_breaker_alone(self):
        fake_llm.control(mode="unloaded")
        selector.probe()
        fake_llm.control(mode="error", status=400, loaded=[])
        self.assertFalse(selector.wake())
        self.assertEqual(selector._breaker["fails"], 0, "a wake nobody waits on must not open the breaker")

    def test_recovery_reopens_the_path(self):
        fake_llm.control(mode="unloaded")
        selector.probe()
        fake_llm.control(mode="ids", ids=["aaaa1111"])
        self.assertTrue(selector.probe())
        self.assertEqual(selector.select("about to push", ["repo:test"], lambda: ROWS), ["aaaa1111"])

    def test_the_warm_up_may_outlast_a_cold_prefill_so_the_box_can_recover(self):
        """Measured 2026-09-19 on the live box: a cold call with the 27.7k-token index took 81.6s, and the very
        next call sharing that prefix took 3.4s. While every timeout sat below 81.6s (prompt 20s, recall 15s,
        warm 60s) each attempt aborted the prefill that would have made the next one fast, so after a model load
        the selector could not recover and served the fallback for 21 hours. The warm-up is the one call nothing
        waits on, and it bypasses the breaker, so it is the only one that can complete a prefill."""
        self.assertGreater(selector.WARM_TIMEOUT, 120,
                           "a warm-up shorter than a cold prefill can never make the box fast")
        self.assertGreater(selector.WARM_TIMEOUT, selector.PROMPT_TIMEOUT,
                           "the warm-up must outlast a live prompt, or it adds nothing a prompt could not do")
        self.assertGreater(selector.WARM_TIMEOUT, selector.TIMEOUT)


if __name__ == "__main__":
    unittest.main()
