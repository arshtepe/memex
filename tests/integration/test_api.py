"""API integration tests: the real server image, on the test port, with its own collection and data, the fake LLM
standing in for the LAN box, and the real hooks pointed at it. Nothing here touches the live store or the live logs.

    tests/run.sh integration        (starts the test server if needed, resets it, runs this)
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

TESTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(TESTS)
sys.path.insert(0, TESTS)
from support import api, fake_llm  # noqa: E402

HOOK_ENV = dict(os.environ, LESSONS_SERVER=api.BASE, LESSONS_HOOK_LOG_DIR=os.path.join(ROOT, "logs-test"),
                LESSONS_HOOK_STATE_DIR=tempfile.mkdtemp(prefix="lessons-hookstate-"))


def setUpModule():
    fake_llm.start()
    api.reset_store()


def record(trigger, rule, kind="lesson", scope="repo:test"):
    out = api.mcp("lesson_record", {"trigger": trigger, "rule": rule, "evidence": "integration test", "kind": kind,
                                    "scope": scope, "force": True})
    assert "Recorded " in out, out
    return out.split("Recorded ", 1)[1].split(" ", 1)[0]


def index_has(mid, timeout=20.0):
    """Whether the selector's index (the system prompt the fake receives) lists `mid`, waiting for a rebuild.

    It waits on /health first, which makes no selector call. Probing with a prompt every half second starved the very
    rebuild it waited for: a write rebuild is a yielding call that only starts when nothing else is in flight, so the
    probes kept it deferred (900 `context_full` deferrals in logs-test/events.jsonl) and the test failed at random,
    blocking two deploys in the week of 2026-09-20."""
    end = time.time() + timeout
    started = time.time()
    while timeout and time.time() < end:          # the index was rebuilt after this wait began
        try:
            with urllib.request.urlopen(api.BASE + "/health", timeout=3) as r:
                age = (json.loads(r.read().decode()).get("selector") or {}).get("age_s")
        except Exception:
            age = None
        if age is not None and age <= time.time() - started + 5:   # or just before: the write that led here
            break
        time.sleep(0.3)
    while True:
        fake_llm.control(mode="none")
        api.post("/prompt", {"text": f"index probe {time.time()}", "scope": "repo:test", "trigger": "all", "session_id": api.sid()})
        reqs = [r for r in fake_llm.requests() if "index probe" in r["messages"][1]["content"]]
        found = bool(reqs) and f"[{mid[:8]}]" in reqs[-1]["messages"][0]["content"]
        if found or time.time() > end:
            return found
        time.sleep(1.5)                            # leave the selector idle so a deferred rebuild can start


def breaker_closed(timeout=25.0):
    """Put the fake back to normal, then wait until the server will really call it again: breaker shut and the box
    probed back up.

    2026-09-16: this slept 2.5s and assumed both. A test that had broken the selector left the fake in its broken mode
    and the box marked down until the server's next probe, so the next test's first /prompt took the outage path, no
    request reached the fake, and the failure landed on a test that has nothing to do with outages (index_has False, a
    shortlist where a delivered memory was expected). One failure per suite run, a different one each time, each
    passing when run alone. Resetting without waiting is just as wrong in the other direction: the wait is only
    meaningful once the fake answers normally again.
    """
    fake_llm.start()
    fake_llm.control(reset=True)
    end = time.time() + timeout
    while True:
        _, h = api.get("/health")
        s = (h or {}).get("selector") or {}
        if not s.get("breaker_open_for_s") and s.get("box_up", True):
            return
        if time.time() > end:
            raise AssertionError(f"the selector never came back: box {s.get('box_reason')!r}, "
                                 f"breaker open {s.get('breaker_open_for_s')}s")
        time.sleep(0.25)


def hook(name, payload, timeout=40):
    p = subprocess.run(["/usr/bin/python3", os.path.join(ROOT, "hooks", name)], input=json.dumps(payload),
                       capture_output=True, text=True, timeout=timeout, env=HOOK_ENV)
    return p.returncode, p.stdout, p.stderr


class Health(unittest.TestCase):
    def test_health_reports_the_test_collection_and_fake_selector(self):
        code, body = api.get("/health")
        self.assertEqual(code, 200)
        self.assertEqual(body["user"], "test")
        self.assertEqual(body["selector"]["model"], "fake-selector")


class MemoryHygiene(unittest.TestCase):
    def test_the_worklist_lists_unclassified_titles_and_long_rules(self):
        title = record(f"Hygiene route demo pipeline {time.time()}", "x" * 3000, kind="lesson")
        code, d = api.get("/lessons/hygiene?limit=500")
        self.assertEqual(code, 200)
        self.assertEqual(set(d), {"unclassified", "when_titles", "long_rules", "odd_scopes", "buried_lead", "global_named", "recent_changes", "counts"})
        self.assertIn(title[:8], [x["id"] for x in d["when_titles"]])
        self.assertIn(title[:8], [x["id"] for x in d["long_rules"]])
        self.assertIn(title[:8], [x["id"] for x in d["recent_changes"]])
        out = api.mcp("lesson_classify", {"id": title, "when_ok": True})
        self.assertIn("WHEN accepted", out)
        _, d = api.get("/lessons/hygiene?limit=500")
        self.assertNotIn(title[:8], [x["id"] for x in d["when_titles"]], "an accepted WHEN is not listed again")


class Memory(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pref = record("Pushing a branch in the test repo", "Run the test suite first", kind="preference")
        cls.finding = record("The test widget returns 500 on empty input", "It needs a non-empty list", kind="finding")
        cls.pinned = record("Before presenting any claim", "Verify it first", kind="preference", scope="global")
        api.mcp("lesson_pin", {"id": cls.pinned})

    def setUp(self):
        fake_llm.control(reset=True)

    def test_session_start_block(self):
        code, text = api.get("/context?scope=repo:test&session=" + api.sid())
        self.assertEqual(code, 200)
        self.assertLess(text.index("## Always, before anything else"), text.index("## preferences"), "pinned rules come first")
        self.assertIn(self.pref[:8], text)
        self.assertNotIn(self.finding[:8], text, "findings are recall-only")
        self.assertIn("findings for these scopes are stored but deliberately NOT loaded", text)

    def test_prompt_delivers_what_the_selector_picks(self):
        fake_llm.control(mode="ids", ids=[self.finding[:8]])
        code, text = api.post("/prompt", {"text": "the widget throws a 500", "scope": "repo:test", "trigger": "all",
                                          "session_id": api.sid()})
        self.assertEqual(code, 200)
        self.assertIn("## From memory, before you act", text)
        self.assertIn(self.finding[:8], text)

    def test_selector_outage_still_delivers_a_clear_match_but_not_noise(self):
        """Until 2026-09-19 an outage meant almost nothing was injected: the prompt path's floor (0.68) let 6% of
        545 real outage prompts through. The floor is now RECALL_MIN_SCORE, so cosine carries the load when the
        selector cannot: a prompt that clearly matches a stored memory gets it, an unrelated prompt still gets
        nothing above the floor."""
        self.addCleanup(breaker_closed)
        fake_llm.control(mode="error", status=500)
        _, text = api.post("/prompt", {"text": "the widget throws a 500", "scope": "repo:test", "trigger": "all",
                                       "session_id": api.sid()})
        self.assertIn("From memory", text, "with the selector down, cosine must still deliver an obvious match")
        self.assertIn(self.finding[:8], text)
        _, other = api.post("/prompt", {"text": "what is a good name for a cat", "scope": "repo:test",
                                        "trigger": "all", "session_id": api.sid()})
        self.assertNotIn("From memory", other, "an unrelated prompt must not be padded with weak matches")

    def test_context_goes_only_with_vague_prompts(self):
        fake_llm.control(mode="none")
        ctx = "working in: test\nlast reply ended: ... talked about evals"
        api.post("/prompt", {"text": "follow feature implementation flow", "scope": "repo:test", "trigger": "all",
                             "session_id": api.sid(), "context": ctx})
        api.post("/prompt", {"text": "push it", "scope": "repo:test", "trigger": "all", "session_id": api.sid(), "context": ctx})
        users = [r["messages"][1]["content"] for r in fake_llm.requests() if not r["messages"][1]["content"].startswith("TASK: warmup")]
        self.assertNotIn("CONTEXT", users[-2])
        self.assertIn("CONTEXT", users[-1])

    def test_recall_tool_uses_the_selector(self):
        fake_llm.control(mode="ids", ids=[self.pref[:8]])
        out = api.mcp("lessons_recall", {"situation": "about to push the test repo branch", "scope": "repo:test"})
        self.assertIn(self.pref[:8], out)

    def test_secrets_are_redacted_before_storage(self):
        code, body = api.post("/note", {"text": "use key sk-lm-Abcdefgh:Xy12Ab34Cd56Ef78 for the box", "scope": "repo:test",
                                        "tags": ["test"]})
        self.assertEqual(code, 200, body)
        listing = api.mcp("lessons_list", {"scope": "repo:test", "kind": "note"})
        self.assertIn("[redacted key]", listing)
        self.assertNotIn("Xy12Ab34Cd56Ef78", listing)

    def test_brief_and_judge_routes(self):
        _, brief = api.get(f"/lessons/brief?ids={self.pref[:8]}")
        self.assertEqual(brief[0]["kind"], "preference")
        before = api.get(f"/lessons/brief?ids={self.pref[:8]}")[1]
        code, r = api.post("/feedback/judge", {"id": self.pref[:8], "verdict": "wrong_memory", "delivery": api.sid() + "|x",
                                               "session": api.sid(), "evidence": "judge"})
        self.assertEqual(code, 200, r)
        self.assertIsNotNone(before)
        self.assertAlmostEqual(r["confidence"], 0.5, msg="wrong_memory never lowers confidence")

    def test_feedback_records_the_account(self):
        s = api.sid("F")
        api.post("/prompt", {"text": "x y z w", "scope": "repo:test", "session_id": s, "presence": {"account": "me@work.com"}})
        mid = record(f"Feedback account test {time.time()}", "rule", kind="finding")
        out = api.mcp("lesson_feedback", {"id": mid[:8], "outcome": "helped", "note": "used it", "session": s})
        self.assertIn("confidence now 0.65", out)

    def test_check_in_answer_without_session_is_attributed(self):
        mid = record(f"Expect test {time.time()}", "rule", kind="finding")
        api.post("/feedback/expect", {"session_id": api.sid("E"), "account": "me@work.com", "ids": [mid[:8]]})
        out = api.mcp("lesson_feedback", {"id": mid[:8], "outcome": "not_used", "note": "did not fit"})
        self.assertIn(mid, out)

    def test_supersede_by_short_id_keeps_confidence(self):
        mid = record(f"Supersede test {time.time()}", "first version", kind="finding")
        api.mcp("lesson_feedback", {"id": mid[:8], "outcome": "helped", "note": "ok"})
        out = api.mcp("lesson_supersede", {"id": mid[:8], "rule": "second version", "reason": "test"})
        self.assertIn("confidence 0.65", out)

    def test_a_new_memory_is_selectable_within_seconds(self):
        # 2026-09-11: the index was rebuilt only every 15 minutes, so new and corrected memories lagged that long
        mid = record(f"Freshness test {time.time()}", "rule", kind="finding")
        self.assertTrue(index_has(mid), "new memory never reached the selector's index")

    def test_low_confidence_leaves_the_selector_index(self):
        mid = record(f"Contradicted test {time.time()}", "wrong rule", kind="finding")
        self.assertTrue(index_has(mid))
        api.mcp("lesson_feedback", {"id": mid[:8], "outcome": "contradicted", "note": "wrong"})
        end = time.time() + 30
        while index_has(mid, timeout=0) and time.time() < end:
            time.sleep(2.0)                        # leave the selector idle so the removal rebuild can start
        self.assertFalse(index_has(mid, timeout=0), "a memory contradicted below 0.30 must leave the index")
        self.assertTrue(index_has(self.pref), "other memories stay")


class PersonalMemories(unittest.TestCase):
    """The test server runs with the shipped default: personal memories off."""

    def test_a_personal_memory_is_not_saved_and_health_says_why(self):
        self.assertIs(api.get("/health")[1]["personal_memories"], False)
        trig = f"Personal category test {time.time()}"
        out = api.mcp("lesson_record", {"trigger": trig, "rule": "my daughter's birthday is in May", "evidence": "test",
                                        "kind": "fact", "scope": "repo:test", "category": "personal", "force": True})
        self.assertIn("Not saved: personal memories are turned off", out)
        self.assertNotIn(trig, api.mcp("lessons_list", {"scope": "repo:test", "limit": 500}))
        self.assertIn("Not saved", api.mcp("note_record", {"scope": "repo:test", "text": "dentist at 5", "category": "personal"}))

    def test_work_and_project_are_saved(self):
        for cat in ("work", "project"):
            out = api.mcp("lesson_record", {"trigger": f"Category {cat} test {time.time()}", "rule": "r", "evidence": "test",
                                            "kind": "finding", "scope": "repo:test", "category": cat, "force": True})
            self.assertIn("Recorded ", out)


def chk(sess, path, op, root, remote, branch="feature"):
    _, r = api.post("/lock/check", {"session_id": sess, "tool": "test", "targets": [
        {"path": path, "op": op, "root": root, "remote": remote, "branch": branch, "why": op}]})
    return r["allowed"], (r["message"].split(":")[0].split(" ")[0] if r["message"] else "")


class Coordination(unittest.TestCase):
    """The cooperation rules end to end (ported from tests/test_coordination.py, now on the test server)."""

    def test_rules(self):
        COOP, PLAT = "acme/coop", "SpeechifyInc/platform"
        C, P, D, E, W = "/t/coop", "/t/platform", "/t/drift", "/t/excl", "C:/Users/T/coop"
        u = api.sid()[6:10]
        s = {k: f"TST{k}{u}"[:12].ljust(12, "0") for k in ("A1", "B2", "C3", "P1", "P2", "P3", "D1", "E1", "E2", "W1", "W2")}
        cases = [
            ("A1 edits web/a.ts", lambda: chk(s["A1"], f"{C}/web/a.ts", "edit", C, COOP), True),
            ("B2 edits services/b.ts (FE + BE)", lambda: chk(s["B2"], f"{C}/services/b.ts", "edit", C, COOP), True),
            ("B2 edits web/a.ts (same FILE)", lambda: chk(s["B2"], f"{C}/web/a.ts", "edit", C, COOP), False),
            ("B2 git checkout (A1 working)", lambda: chk(s["B2"], C, "branch", C, COOP), False),
            ("A1 git add -A (B2 working)", lambda: chk(s["A1"], C, "stage_all", C, COOP), False),
            ("A1 git add web/a.ts (explicit)", lambda: chk(s["A1"], f"{C}/web/a.ts", "index", C, COOP), True),
            ("B2 ends its session", lambda: (api.post("/session/end", {"session_id": s["B2"]}) and (True, "")), True),
            ("A1 git checkout (alone now)", lambda: chk(s["A1"], C, "branch", C, COOP), True),
            ("C3 edits during A1's switch", lambda: chk(s["C3"], f"{C}/web/z.ts", "edit", C, COOP), False),
            ("P1 edits platform on feat/x", lambda: chk(s["P1"], f"{P}/services/llm/a.ts", "edit", P, PLAT, "feat/x"), True),
            ("P2 edits platform, not joined", lambda: chk(s["P2"], f"{P}/services/web/b.ts", "edit", P, PLAT, "feat/x"), False),
            ("P2 joins with path_lock", lambda: ("Claimed" in api.mcp("path_lock", {"session": s["P2"], "path": P, "purpose": "helping"}), ""), True),
            ("P2 edits after joining", lambda: chk(s["P2"], f"{P}/services/web/b.ts", "edit", P, PLAT, "feat/x"), True),
            ("D1 edits on feature", lambda: chk(s["D1"], f"{D}/a.ts", "edit", D, COOP, "feature"), True),
            ("D1 edits, checkout on main (drift)", lambda: chk(s["D1"], f"{D}/a.ts", "edit", D, COOP, "main"), False),
            ("D1 retries (shown once)", lambda: chk(s["D1"], f"{D}/a.ts", "edit", D, COOP, "main"), True),
            ("E1 exclusive claim", lambda: ("Claimed" in api.mcp("path_lock", {"session": s["E1"], "path": f"{E}/services", "purpose": "refactor", "exclusive": True}), ""), True),
            ("E2 edits inside it", lambda: chk(s["E2"], f"{E}/services/x.ts", "edit", E, COOP), False),
            ("E2 edits outside it", lambda: chk(s["E2"], f"{E}/web/y.ts", "edit", E, COOP), True),
            ("W1 edits a Windows path", lambda: chk(s["W1"], "C:\\Users\\T\\coop\\web\\a.ts", "edit", W, COOP), True),
            ("W2 same file, other case/slashes", lambda: chk(s["W2"], "c:/users/t/COOP/web/a.ts", "edit", W, COOP), False),
        ]
        for label, fn, want in cases:
            with self.subTest(label):
                self.assertEqual(fn()[0], want, label)


class Resources(unittest.TestCase):
    def test_http_queue_and_session_end(self):
        a, b = api.sid("A"), api.sid("B")
        _, r1 = api.post("/resource/acquire", {"session_id": a, "resource": "gpu", "purpose": "render"})
        _, r2 = api.post("/resource/acquire", {"session_id": b, "resource": "gpu"})
        self.assertEqual((r1["granted"], r2["granted"], r2["position"]), (True, False, 1))
        self.assertEqual(r2["holders"][0]["purpose"], "render")
        _, board = api.get("/presence?session=" + api.sid())
        self.assertIn("Shared resources in use", board)
        api.post("/session/end", {"session_id": a})
        _, r3 = api.post("/resource/acquire", {"session_id": b, "resource": "gpu"})
        self.assertTrue(r3["granted"], "session end released A's hold")
        api.post("/session/end", {"session_id": b})

    def test_mcp_tools_say_grant_and_wait(self):
        a, b = api.sid("A"), api.sid("B")
        self.assertIn("GRANTED", api.mcp("resource_acquire", {"session": a, "resource": "lan-llm", "purpose": "eval"}))
        self.assertIn("WAIT", api.mcp("resource_acquire", {"session": b, "resource": "lan-llm", "purpose": "judge"}))
        self.assertIn("released lan-llm", api.mcp("resource_release", {"session": a}))
        self.assertIn("GRANTED", api.mcp("resource_acquire", {"session": b, "resource": "lan-llm", "purpose": "judge"}))
        api.mcp("resource_release", {"session": b})

    def cli(self, *args, timeout=30):
        return subprocess.run([sys.executable, os.path.join(ROOT, "tools", "resource.py"), *args], capture_output=True,
                              text=True, timeout=timeout, env=dict(os.environ, LESSONS_SERVER=api.BASE))

    def test_run_wrapper(self):
        a, b = api.sid("A"), api.sid("B")
        holder = subprocess.Popen([sys.executable, os.path.join(ROOT, "tools", "resource.py"), "run", "gpu", "--session", a,
                                   "--purpose", "long render", "--", "sleep", "3"], env=dict(os.environ, LESSONS_SERVER=api.BASE),
                                  stderr=subprocess.PIPE, text=True)
        time.sleep(1.0)
        p = self.cli("run", "gpu", "--session", b, "--wait", "0", "--", "echo", "should-not-run")
        self.assertEqual(p.returncode, 75)
        self.assertNotIn("should-not-run", p.stdout)
        self.assertEqual(holder.wait(20), 0)
        self.assertEqual(self.cli("run", "gpu", "--session", b, "--", "sh", "-c", "exit 7").returncode, 7, "exit code passes through")
        self.assertEqual(self.cli("run", "gpu", "--session", b, "--", "no-such-program-xyz").returncode, 127)
        _, st = api.get("/resource/status?resource=gpu")
        self.assertEqual(st[0]["used"], 0, "every run released its hold, even the failed ones")


class Concurrency(unittest.TestCase):
    def test_lock_checks_stay_fast_while_the_selector_is_slow(self):
        # 2026-09-10: one 10s selector call froze /lock/check and a live session's guard failed open
        breaker_closed()
        mid = record(f"Concurrency test {time.time()}", "rule", kind="finding")     # an empty index skips the call
        self.assertTrue(index_has(mid))
        fake_llm.control(mode="sleep", seconds=4)
        t = threading.Thread(target=lambda: api.post("/prompt", {"text": "slow selection please", "scope": "repo:test",
                                                                  "trigger": "all", "session_id": api.sid()}))
        t.start()
        time.sleep(0.3)
        lat = []
        while t.is_alive():
            t0 = time.time()
            api.post("/lock/check", {"session_id": api.sid(), "tool": "Bash", "targets": [{"path": "/tmp/x", "op": "edit"}]})
            lat.append(time.time() - t0)
            time.sleep(0.2)
        fake_llm.control(reset=True)
        self.assertGreater(len(lat), 5)
        self.assertLess(max(lat), 1.0, lat)


class Hooks(unittest.TestCase):
    """The real hook scripts, under the interpreter they run on, against the test server."""

    def test_session_start_prints_memories_account_and_board(self):
        code, out, _ = hook("session_start.py", {"session_id": api.sid(), "cwd": ROOT, "source": "startup"})
        self.assertEqual(code, 0)
        for part in ("# Memories from past sessions", "**Account:**", "Your session id"):
            self.assertIn(part, out)

    def test_user_prompt_delivers_and_skips_machine_turns(self):
        mid = record(f"Hook delivery test {time.time()}", "rule", kind="finding")
        # a delivery, not an outage shortlist line: the shortlist is not deduped, so a box that comes back up between
        # the two prompts made this flaky (2026-09-14)
        self.assertTrue(box_up(True, timeout=20) and index_has(mid), "selector up with the new memory indexed")
        fake_llm.control(mode="ids", ids=[mid[:8]])          # index_has leaves the fake answering NONE
        s = api.sid("H")
        code, out, _ = hook("user_prompt.py", {"session_id": s, "cwd": ROOT, "prompt": "the hook delivery test case", "transcript_path": ""})
        self.assertEqual(code, 0)
        self.assertIn(f"- [{mid[:8]}", out)
        _, again, _ = hook("user_prompt.py", {"session_id": s, "cwd": ROOT, "prompt": "the hook delivery test case", "transcript_path": ""})
        self.assertNotIn(mid[:8], again, "never delivered twice to one session")
        _, machine, _ = hook("user_prompt.py", {"session_id": s, "cwd": ROOT, "prompt": "<task-notification>done</task-notification>"})
        self.assertEqual(machine.strip(), "")

    def test_background_jobs_are_shown_to_other_sessions_until_they_finish(self):
        # 2026-09-28: shared resources (the PC GPU first) without a rule per resource: what runs is on the board
        a, b = api.sid("JA"), api.sid("JB")
        def bg(sess, tid, what):
            return hook("path_guard.py", {"session_id": sess, "tool_use_id": tid, "cwd": ROOT, "tool_name": "Bash",
                                          "tool_input": {"command": "sleep 30", "description": what, "run_in_background": True}})
        code, out, _ = bg(a, "toolu_ja1", "Render the lena reel")
        self.assertEqual(code, 0, "never blocks")
        code, out, _ = bg(b, "toolu_jb1", "Run the persona sim")
        self.assertEqual(code, 0)
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Render the lena reel", ctx)
        self.assertNotIn("Run the persona sim", ctx, "not told about its own job")
        _, again, _ = bg(b, "toolu_jb2", "Run the persona sim again")
        self.assertEqual(again.strip(), "", "same jobs as last time: nothing printed")
        with urllib.request.urlopen(api.BASE + f"/presence?session={b}", timeout=5) as r:
            board = r.read().decode()
        self.assertIn("Render the lena reel", board)
        notice = ("<task-notification>\n<task-id>b1</task-id>\n<tool-use-id>toolu_ja1</tool-use-id>\n"
                  "<status>completed</status>\n<summary>Background command done</summary>\n</task-notification>")
        code, out, _ = hook("user_prompt.py", {"session_id": a, "cwd": ROOT, "prompt": notice})
        self.assertEqual((code, out.strip()), (0, ""))
        with urllib.request.urlopen(api.BASE + f"/presence?session={b}", timeout=5) as r:
            self.assertNotIn("Render the lena reel", r.read().decode(), "a finished job leaves the board")
        hook("session_end.py", {"session_id": b, "cwd": ROOT, "reason": "other"})

    def test_path_guard_stops_a_second_session_on_the_same_file(self):
        repo = tempfile.mkdtemp(prefix="lessons-guard-test-", dir=os.path.expanduser("~"))   # not /tmp: the guard skips it
        subprocess.run(["git", "init", "-q", repo], check=True)
        f = os.path.join(repo, "shared.txt")
        try:
            a, b = api.sid("A"), api.sid("B")
            ok, _, _ = hook("path_guard.py", {"session_id": a, "cwd": os.path.dirname(f), "tool_name": "Write", "tool_input": {"file_path": f}})
            self.assertEqual(ok, 0)
            code, _, err = hook("path_guard.py", {"session_id": b, "cwd": os.path.dirname(f), "tool_name": "Write", "tool_input": {"file_path": f}})
            self.assertEqual(code, 2, err)
            self.assertIn(a[:8], err)
        finally:
            import shutil
            shutil.rmtree(os.path.dirname(f), ignore_errors=True)

    def test_path_guard_fails_open_when_the_server_is_down(self):
        env = dict(HOOK_ENV, LESSONS_SERVER="http://127.0.0.1:9")
        p = subprocess.run(["/usr/bin/python3", os.path.join(ROOT, "hooks", "path_guard.py")], capture_output=True, text=True,
                           input=json.dumps({"session_id": api.sid(), "cwd": os.path.expanduser("~"), "tool_name": "Write",
                                             "tool_input": {"file_path": os.path.expanduser("~/x-never-written.txt")}}), env=env, timeout=20)
        self.assertEqual(p.returncode, 0)

    def test_stop_check_in_asks_after_finished_work_and_registers_the_ask(self):
        mid = record(f"Check-in test {time.time()}", "rule", kind="finding")
        fake_llm.control(mode="ids", ids=[mid[:8]])
        s = api.sid("S")
        hook("user_prompt.py", {"session_id": s, "cwd": ROOT, "prompt": "run the check-in test flow", "transcript_path": ""})
        tr = os.path.join(tempfile.mkdtemp(), "t.jsonl")
        with open(tr, "w") as fh:
            for text in ("first prompt", "second prompt"):
                fh.write(json.dumps({"type": "user", "message": {"content": text}}) + "\n")
            fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Fixed and committed; all tests pass."}]}}) + "\n")
        code, out, _ = hook("stop_feedback.py", {"session_id": s, "transcript_path": tr, "stop_hook_active": False})
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["decision"], "block")
        self.assertIn(mid[:8], json.loads(out)["reason"])
        answered = api.mcp("lesson_feedback", {"id": mid[:8], "outcome": "helped", "note": "attributed by the check-in"})
        self.assertIn("confidence now", answered)

    def test_session_end_releases_everything(self):
        s = api.sid("X")
        api.post("/resource/acquire", {"session_id": s, "resource": "gpu"})
        api.mcp("path_lock", {"session": s, "path": "/t/end-test", "purpose": "x"})
        code, _, _ = hook("session_end.py", {"session_id": s, "cwd": ROOT})
        self.assertEqual(code, 0)
        _, st = api.get("/resource/status?resource=gpu")
        self.assertEqual([h for h in st[0]["holders"] if h["session"] == s], [])


def box_up(want, timeout=15.0):
    """Wait until the test server's probe (every 1s) sees the fake as up or down."""
    end = time.time() + timeout
    while time.time() < end:
        if api.get("/health")[1]["selector"]["box_up"] == want:
            return True
        time.sleep(0.3)
    return False


class Outage(unittest.TestCase):
    """Memory keeps working when LM Studio is down (Artem, 2026-09-11: critical). The session picks from a shortlist."""

    @classmethod
    def setUpClass(cls):
        fake_llm.start()
        cls.finding = record(f"Deploying the outage test widget to staging {time.time()}", "Drain the queue first", kind="finding")
        cls.twin = record("rotate the outage test signing certificate before it expires", "Use the rotate script", kind="finding")
        cls.pref = record(f"Outage test preference {time.time()}", "loaded at start already", kind="preference")

    def setUp(self):
        fake_llm.start()
        fake_llm.control(mode="unloaded")
        self.assertTrue(box_up(False), "server never noticed the box going down")
        self.addCleanup(self.recover)

    def recover(self):
        fake_llm.start()
        fake_llm.control(reset=True)
        box_up(True)

    def prompt(self, sess, text="what should I check before deploying the widget"):
        t = time.time()
        code, out = api.post("/prompt", {"text": text, "scope": "repo:test", "trigger": "all", "session_id": sess})
        return out, time.time() - t

    def test_the_session_gets_a_shortlist_then_only_new_candidates(self):
        s = api.sid("O")
        out, took = self.prompt(s)
        self.assertLess(took, 3.0, "a known-down box must not be waited on")
        self.assertIn("## Memory selector is down: spawn the memory picker", out)
        self.assertIn("this memory server is answering", out, "a session must not read a selector outage as a server outage")
        # A Sonnet subagent of the session is the selector now (2026-09-21: told to read the index itself, 0 of 4
        # real sessions did; a picker agent scored 37/49 on the eval against 35/49 for the embedding fallback, with
        # half the stray picks). The first outage prompt of a task asks for the spawn and gives the agent's prompt;
        # the server writes the index under /logs and leaves a marker for the hook to turn into a host path.
        self.assertIn("INDEX: {{MEMORY_INDEX_FILE}}", out, "the block gives the exact prompt line for the agent")
        self.assertIn('subagent_type: "memory-picker"', out)
        self.assertIn("SITUATION:", out)
        # Never general-purpose: those pickers ran commands or edited files in 204 of 976 runs (be3eba90, 2026-11-21)
        self.assertNotIn("general-purpose", out)
        self.assertIn('"memory-picker-index"', out, "the fallback type is the index-reading picker")
        self.assertIn("Take no other action", out, "the prompt itself forbids acting")
        self.assertNotIn("what comes next", out, "the SITUATION is a description, not a plan")
        index = os.path.join(ROOT, "logs-test", "memory-index.md")
        self.assertTrue(os.path.exists(index), "the compact index is written where the host can read it")
        with open(index) as fh:
            body = fh.read()
        self.assertIn(self.finding[:8], body)
        self.assertIn(self.twin[:8], body)
        self.assertNotIn(self.pref[:8].join(["- [", "]"]), body, "index lines are not `- [id]` items")
        self.assertIn("WHEN:", body)
        # Since 2026-10-15 a prompt that asks for the picker carries no embedding matches and no candidate list: judged
        # blind, 2 of 116 such matches applied to their prompt (34e47d87). The picker reads the index instead.
        self.assertNotIn("## From memory, before you act", out, "no embedding matches beside a picker ask")
        self.assertNotIn(f"`{self.finding[:8]}`", out, "no candidate list beside a picker ask")
        self.assertIn("lessons_recall(situation)", out, "what to do if the picker fails")
        again, _ = self.prompt(s)
        self.assertIn("`lesson_record`", again, "later blocks repeat that recording still works")
        # Since 2026-09-22 the spawn is asked for on every substantive prompt (PICKER_EVERY_S=0); since 2026-10-13 only
        # when the prompt could bring something new, judged from the ids the hook sends. This request sends none.
        self.assertIn("INDEX: {{MEMORY_INDEX_FILE}}", again, "every outage prompt asks for the picker")
        self.assertIn("for every prompt while the selector is down", again)
        other, _ = self.prompt(api.sid("P"))
        self.assertIn("spawn the memory picker", other, "every session gets its own first block")

    def test_the_prompt_hook_turns_the_index_marker_into_this_machines_path(self):
        """The server only knows its /logs mount; the hook that runs on the host swaps the marker for the real path,
        so the session can Read the file. Run the real hook against the test server while the box is down."""
        code, printed, err = hook("user_prompt.py", {"prompt": "what should I check before deploying the widget",
                                                     "cwd": ROOT, "session_id": api.sid("H")})
        self.assertEqual(code, 0, err[-300:])
        self.assertIn("spawn the memory picker", printed)
        self.assertNotIn("{{MEMORY_INDEX_FILE}}", printed, "the marker must never reach a session")
        self.assertNotIn("{{MEMORY_PICKER_FILE}}", printed)
        self.assertIn(os.path.join(ROOT, "agents", "memory-picker.md"), printed,
                      "the RULES line names the instructions file in case an agent got none")
        self.assertIn(os.path.join(ROOT, "logs", "memory-index.md"), printed,
                      "the path is this checkout's logs dir: the hook computes it from its own location")

    def test_an_obvious_match_is_left_to_the_picker(self):
        # since 2026-10-15 even a strong embedding match is not delivered beside a picker ask; the picker reads the index
        out, _ = self.prompt(api.sid("Q"), text="rotate the outage test signing certificate before it expires")
        self.assertIn("spawn the memory picker", out)
        self.assertNotIn("## From memory, before you act", out)

    def test_lessons_get_fetches_what_the_session_picked(self):
        got = api.mcp("lessons_get", {"ids": [self.finding[:8]]})
        self.assertIn("Drain the queue first", got)

    def test_a_stopped_server_is_noticed_and_skipped(self):
        fake_llm.stop()
        self.assertTrue(box_up(False))
        out, took = self.prompt(api.sid("R"))
        self.assertLess(took, 3.0)
        self.assertIn("Memory selector is down", out)

    def test_recovery_goes_back_to_the_selector(self):
        self.recover()
        # recover() waits for the box, not the breaker: the outage tests before this one leave it open for up to
        # BREAKER_OPEN_S, and a prompt inside that window takes the outage path (failed once on a slow run,
        # 2026-09-19, after passing three times the same day). breaker_closed() is the wait written for this.
        breaker_closed()
        fake_llm.control(mode="ids", ids=[self.finding[:8]])
        out, _ = self.prompt(api.sid("S"))
        self.assertNotIn("Memory selector is", out)
        self.assertIn(self.finding[:8], out)

    def test_the_hook_passes_the_index_through_its_dedupe(self):
        s = api.sid("T")
        code, out, _ = hook("user_prompt.py", {"session_id": s, "cwd": ROOT, "prompt": "what should I check before deploying the widget",
                                               "transcript_path": ""})
        self.assertEqual(code, 0)
        self.assertIn("spawn the memory picker", out)
        _, again, _ = hook("user_prompt.py", {"session_id": s, "cwd": ROOT, "prompt": "and the staging widget deploy?", "transcript_path": ""})
        self.assertIn("Memory selector is", again)
        self.assertIn("this memory server is answering", again)


class ActionDelivery(unittest.TestCase):
    """Rules delivered at their action: stored by the API, served to the guard, dropped from session start."""

    def test_record_with_on_reaches_the_guard_list_and_leaves_the_start_block(self):
        out = api.mcp("lesson_record", {"trigger": f"About to tag a dev deploy in the test repo {time.time()}",
                                        "rule": "Rebase on fresh main first", "evidence": "test", "kind": "lesson",
                                        "scope": "repo:test", "force": True, "on": [r"bash:\bdevelopment_tag\.sh\b"],
                                        "on_mode": "after"})
        mid = out.split("Recorded ", 1)[1][:8]
        _, rules = api.get("/actions/rules")
        mine = [r for r in rules if r["id"].startswith(mid)]
        self.assertEqual(len(mine), 1)
        self.assertIn("Rebase on fresh main first", mine[0]["text"])
        _, ctx = api.get("/context?scope=repo:test&session=" + api.sid())
        self.assertNotIn(mid, ctx)
        self.assertIn("more rules arrive with the action they are about", ctx)
        # and the real guard delivers it beside the command, once
        state = tempfile.mkdtemp(prefix="lessons-guard-act-")
        env = dict(HOOK_ENV, LESSONS_HOOK_STATE_DIR=state)
        s = api.sid("G")
        repo = os.path.join(tempfile.mkdtemp(prefix="lessons-guard-test-", dir=os.path.expanduser("~")), "test")    # scoped repo:test
        os.makedirs(repo)
        subprocess.run(["git", "init", "-q", repo], check=True)
        self.addCleanup(lambda: __import__("shutil").rmtree(os.path.dirname(repo), ignore_errors=True))
        def guard(cmd):
            p = subprocess.run(["/usr/bin/python3", os.path.join(ROOT, "hooks", "path_guard.py")], env=env, capture_output=True, text=True,
                               timeout=30, input=json.dumps({"session_id": s, "cwd": repo, "tool_name": "Bash", "tool_input": {"command": cmd}}))
            return p.returncode, p.stdout
        code, out1 = guard("./scripts/development_tag.sh push integration")
        self.assertEqual(code, 0)
        self.assertIn("Rebase on fresh main first", out1)
        self.assertEqual(guard("./scripts/development_tag.sh push integration")[1].strip(), "")

    def test_lesson_delivery_moves_a_rule_and_index_shows_one_line(self):
        pid = record(f"Test preference to move {time.time()}", "Do the moved thing", kind="preference")
        _, ctx = api.get("/context?scope=repo:test&session=" + api.sid())
        self.assertIn(pid[:8], ctx)
        self.assertIn("shown at", api.mcp("lesson_delivery", {"id": pid[:8], "on": [r"bash:\bgh pr create\b"], "mode": "after"}))
        _, ctx = api.get("/context?scope=repo:test&session=" + api.sid())
        self.assertNotIn(pid[:8], ctx)
        iid = record(f"Test preference for the index {time.time()}", "Only as one line", kind="preference")
        self.assertIn("one line", api.mcp("lesson_delivery", {"id": iid[:8], "load": "index"}))
        _, ctx = api.get("/context?scope=repo:test&session=" + api.sid())
        self.assertIn("## Also in memory, one line each", ctx)
        self.assertIn(f"`{iid[:8]}`", ctx)
        self.assertNotIn("Only as one line", ctx, "the rule text itself is not loaded")

    def test_bad_patterns_are_refused(self):
        pid = record(f"Test bad pattern {time.time()}", "x", kind="preference")
        out = api.mcp("lesson_delivery", {"id": pid[:8], "on": ["git push"]})
        self.assertIn("use cmd:<regex>, bash:<regex>", out)


if __name__ == "__main__":
    unittest.main()
