"""Phase recall (/phase, hooks/phase_recall.py) and the stop gate (hooks/stop_gate.py) against the test server."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

TESTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(TESTS)
sys.path.insert(0, TESTS)
from support import api, fake_llm  # noqa: E402

LOGS = os.path.join(ROOT, "logs-test")
STATE = tempfile.mkdtemp(prefix="lessons-phase-state-")
ENV = dict(os.environ, LESSONS_SERVER=api.BASE, LESSONS_HOOK_LOG_DIR=LOGS, LESSONS_HOOK_STATE_DIR=STATE)
PLATFORM = "/Users/artem/Projects/speechify/agents/platform/1/platform"


def setUpModule():
    fake_llm.start()
    fake_llm.control(reset=True)


def selectable(ids, timeout=30.0):
    """Wait until the selector is up and its index holds these ids (it follows writes within seconds)."""
    fake_llm.control(mode="ids", ids=[i[:8] for i in ids])
    end = time.time() + timeout
    started = time.time()
    while time.time() < end:                   # first let the write's index rebuild land, without selector traffic:
        sel = api.get("/health")[1]["selector"]   # a rebuild only starts when no other call is in flight, and
        age = sel.get("age_s")                     # probing every 0.4 s kept it deferred under load (2026-09-24)
        if sel.get("box_up") and age is not None and age <= time.time() - started + 5:
            break
        time.sleep(0.3)
    while time.time() < end:
        if api.get("/health")[1]["selector"]["box_up"]:
            _, res = api.post("/phase", {"session_id": api.sid("W"), "scope": "repo:test", "situation": f"warm {time.time()}"})
            if {i[:8] for i in res.get("ids") or []} >= {i[:8] for i in ids}:
                return True
        time.sleep(1.5)
    return False


def record(trigger):
    out = api.mcp("lesson_record", {"trigger": trigger, "rule": "rule for " + trigger, "evidence": "phase test",
                                    "kind": "finding", "scope": "repo:test", "force": True})
    assert "Recorded " in out, out
    return out.split("Recorded ", 1)[1].split(" ", 1)[0]


def run_hook(name, args, payload, env=None, timeout=40):
    p = subprocess.run(["/usr/bin/python3", os.path.join(ROOT, "hooks", name), *args], input=json.dumps(payload),
                       capture_output=True, text=True, timeout=timeout, env=env or ENV)
    return p.returncode, p.stdout


def transcript(ask, blocks=(), report=""):
    path = os.path.join(tempfile.mkdtemp(), "t.jsonl")
    with open(path, "w") as fh:
        fh.write(json.dumps({"type": "user", "message": {"content": ask}}) + "\n")
        content = [{"type": "tool_use", "name": n, "input": i} for n, i in blocks] + ([{"type": "text", "text": report}] if report else [])
        fh.write(json.dumps({"type": "assistant", "message": {"content": content}}) + "\n")
    return path


def log_line(hook, session, timeout=20.0):
    end = time.time() + timeout
    while time.time() < end:
        try:
            for line in reversed(open(os.path.join(LOGS, "hooks.jsonl")).read().splitlines()[-400:]):
                d = json.loads(line)
                if d.get("hook") == hook and d.get("session") == session[:12] and d.get("decision"):
                    return d
        except (OSError, ValueError):
            pass
        time.sleep(0.3)
    return None


class PhaseRoute(unittest.TestCase):
    def test_selects_and_leaves_out_what_the_session_has(self):
        a, b = record(f"Phase route A {time.time()}"), record(f"Phase route B {time.time()}")
        self.assertTrue(selectable([a, b]))
        code, res = api.post("/phase", {"session_id": api.sid("P"), "scope": "repo:test", "kind": "phase", "phase": "push:test",
                                        "situation": "While working on: fix x\nNow the session is about to push commits: git push",
                                        "exclude": [a[:8]]})
        self.assertEqual(code, 200)
        self.assertEqual([i[:8] for i in res["ids"]], [b[:8]])
        self.assertIn("## From memory, for this step", res["text"])

    def test_a_slow_box_does_not_open_the_breaker_for_live_prompts(self):
        fake_llm.control(mode="sleep", seconds=10)
        try:
            for _ in range(3):
                api.post("/phase", {"session_id": api.sid("Z"), "scope": "repo:test", "situation": f"about to push {time.time()}"}, timeout=30)
            sel = api.get("/health")[1]["selector"]
            self.assertEqual((sel["breaker_open_for_s"], sel["consecutive_failures"]), (0, 0), sel)
        finally:
            fake_llm.control(reset=True)

    def test_skipped_while_a_batch_job_holds_the_lan_box(self):
        s = api.sid("Y")
        api.post("/resource/acquire", {"session_id": s, "resource": "lan-llm", "purpose": "eval"})
        try:
            _, res = api.post("/phase", {"session_id": api.sid("X"), "scope": "repo:test", "situation": "about to push"})
            self.assertEqual(res.get("skipped"), "lan_llm_busy")
        finally:
            api.post("/resource/release", {"session_id": s})

    def test_nothing_when_the_selector_is_down(self):
        record(f"Phase outage {time.time()}")
        fake_llm.control(mode="unloaded")
        try:
            code, res = api.post("/phase", {"session_id": api.sid("Q"), "scope": "repo:test", "situation": "about to push commits"}, timeout=30)
            self.assertEqual((code, res["ids"]), (200, []), "no cosine noise in place of the selector")
        finally:
            fake_llm.control(reset=True)


class PhaseHook(unittest.TestCase):
    def payload(self, s, cmd, tr):
        return {"session_id": s, "cwd": ROOT, "tool_name": "Bash", "tool_input": {"command": cmd}, "transcript_path": tr}

    def test_shadow_logs_and_prints_nothing_without_delaying_the_call(self):
        mid = record(f"Phase shadow {time.time()}")
        self.assertTrue(selectable([mid]))
        s = api.sid("R")
        t0 = time.time()
        code, out = run_hook("phase_recall.py", ["pre"], self.payload(s, "git -C . push origin HEAD", transcript("ship the fix")))
        self.assertEqual((code, out), (0, ""))
        self.assertLess(time.time() - t0, 2.0, "shadow work runs in a detached child")
        line = log_line("phase_recall", s)
        self.assertIsNotNone(line)
        self.assertEqual((line["decision"], line["mode"], line["ids"]), ("would_show", "shadow", [mid[:8]]))
        _, again = run_hook("phase_recall.py", ["pre"], self.payload(s, "git push", transcript("ship the fix")))
        self.assertEqual(again, "")

    def test_the_failure_event_needs_no_exit_code(self):
        mid = record(f"Phase fail event {time.time()}")
        self.assertTrue(selectable([mid]))
        s = api.sid("U")
        env = dict(ENV, LESSONS_PHASE_MODE="on")
        _, out = run_hook("phase_recall.py", ["fail"], {**self.payload(s, "psql -h localhost", transcript("query the db")),
                                                        "error": "Exit code 127\n(eval):1: command not found: psql"}, env=env)
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["hookEventName"], "PostToolUseFailure")

    def test_on_mode_shows_the_memory_once_and_marks_it_seen(self):
        mid = record(f"Phase on {time.time()}")
        self.assertTrue(selectable([mid]))
        s = api.sid("T")
        env = dict(ENV, LESSONS_PHASE_MODE="on")
        code, out = run_hook("phase_recall.py", ["post"], {**self.payload(s, "git clone https://github.com/x/y", transcript("clone it")),
                                                            "tool_response": {"stdout": "", "stderr": "fatal: repository not found", "exit_code": 128}}, env=env)
        self.assertEqual(code, 0)
        ctx = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(ctx["hookEventName"], "PostToolUse")
        self.assertIn(mid[:8], ctx["additionalContext"])
        _, again = run_hook("phase_recall.py", ["post"], {**self.payload(s, "git clone https://github.com/x/y", transcript("clone it")),
                                                          "tool_response": {"stderr": "fatal: repository not found", "exit_code": 128}}, env=env)
        self.assertEqual(again, "", "one lookup per distinct failure")


class StopGate(unittest.TestCase):
    def test_shadow_logs_the_missing_step_and_prints_nothing(self):
        s = api.sid("G")
        tr = transcript("implement the ticket", [("Edit", {"file_path": PLATFORM + "/services/llm/app/src/a.ts"}),
                                                 ("Bash", {"command": "pnpm test"}), ("Bash", {"command": f"git -C {PLATFORM} commit -m fix"}),
                                                 ("Bash", {"command": f"git -C {PLATFORM} push"})],
                        report="Pushed the fix.")
        env = dict(ENV, LESSONS_COMPLETION_ACTIVE="all")
        code, out = run_hook("stop_gate.py", [], {"session_id": s, "transcript_path": tr, "cwd": PLATFORM}, env=env)
        self.assertEqual((code, out), (0, ""))
        line = log_line("stop_gate", s, timeout=5)
        self.assertEqual((line["decision"], line["kind"]), ("would_block", "missing_step"))
        self.assertIn("H1", line["rules"])

    def test_on_mode_blocks_once_with_the_step(self):
        s = api.sid("H")
        tr = transcript("open the pr", [("Bash", {"command": "gh pr create --fill"})], report="Opened the PR.")
        env = dict(ENV, LESSONS_COMPLETION_ACTIVE="all", LESSONS_STOP_GATE_MODE="on")
        _, out = run_hook("stop_gate.py", [], {"session_id": s, "transcript_path": tr, "cwd": PLATFORM}, env=env)
        self.assertEqual(json.loads(out)["decision"], "block")
        self.assertIn("watching its checks", json.loads(out)["reason"])
        _, again = run_hook("stop_gate.py", [], {"session_id": s, "transcript_path": tr, "cwd": PLATFORM, "stop_hook_active": True}, env=env)
        self.assertEqual(again, "")

    def test_enforced_rules_block_even_in_shadow_mode(self):
        """Enforcement is opt-in per rule, and the variable has to name it. H7/H9 were enforced by default from one
        incident until 2026-09-18, when a 16-day replay judged stop-time blocks wrong in 41 of 48 sampled firings."""
        s = api.sid("K")
        tr = transcript("fix it", [("Edit", {"file_path": PLATFORM + "/services/llm/app/src/a.ts"}),
                                   ("Bash", {"command": "pnpm test"})],
                        report="Full suite green. No PR yet: say the word and I'll open it.")
        env = dict(ENV, LESSONS_COMPLETION_ACTIVE="all", LESSONS_STOP_GATE_ENFORCE="H7,H9")
        _, out = run_hook("stop_gate.py", [], {"session_id": s, "transcript_path": tr, "cwd": PLATFORM}, env=env)
        reason = json.loads(out)["reason"]
        self.assertIn("ship-platform-feature", reason)
        self.assertNotIn("local API run", reason, "shadow mode shows only the enforced rules")
        line = log_line("stop_gate", s, timeout=5)
        self.assertEqual(line["decision"], "blocked")
        self.assertIn("H9", line["enforced"])

    def test_nothing_blocks_at_a_stop_by_default(self):
        """The shipped default is shadow for every rule: the gate logs what it would have done and prints nothing."""
        s = api.sid("KS")
        tr = transcript("fix it", [("Edit", {"file_path": PLATFORM + "/services/llm/app/src/a.ts"}),
                                   ("Bash", {"command": "pnpm test"})],
                        report="Full suite green. No PR yet: say the word and I'll open it.")
        code, out = run_hook("stop_gate.py", [], {"session_id": s, "transcript_path": tr, "cwd": PLATFORM},
                             env=dict(ENV, LESSONS_COMPLETION_ACTIVE="all"))
        self.assertEqual((code, out.strip()), (0, ""), "shadow mode says nothing to the session")
        line = log_line("stop_gate", s, timeout=5)
        self.assertEqual(line["decision"], "would_block")
        self.assertIn("H9", line["rules"])
        self.assertFalse(line.get("enforced"), "no rule is enforced unless the variable names it")

    def test_a_rule_citing_a_reworded_memory_still_fires(self):
        # 2026-09-15: superseding 4b899107 and 84135e5f left rule H1 with no active source memory
        old = record(f"Stop gate chain {time.time()}")
        out = api.mcp("lesson_supersede", {"id": old, "rule": "reworded rule", "reason": "chain test"})
        new = out.split(" with ", 1)[1].split(".", 1)[0]
        _, brief = api.get(f"/lessons/brief?ids={old[:8]}")
        self.assertEqual((brief[0]["status"], brief[0]["current"], brief[0]["current_status"]), ("superseded", new[:8], "active"))

    def test_the_same_missing_step_is_logged_once_per_human_turn(self):
        s = api.sid("KD")
        tr = transcript("open the pr", [("Bash", {"command": "gh pr create --fill"})], report="Opened the PR.")
        env = dict(ENV, LESSONS_COMPLETION_ACTIVE="all")
        run_hook("stop_gate.py", [], {"session_id": s, "transcript_path": tr, "cwd": PLATFORM}, env=env)
        self.assertIn("H3", log_line("stop_gate", s, timeout=5)["rules"])
        with open(tr, "a") as fh:     # a monitor notification ends in its own stop, same human turn
            fh.write(json.dumps({"type": "user", "message": {"content": "<task-notification>checks green</task-notification>"}}) + "\n")
            fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Checks are green."}]}}) + "\n")
        _, out = run_hook("stop_gate.py", [], {"session_id": s, "transcript_path": tr, "cwd": PLATFORM},
                          env=dict(env, LESSONS_STOP_GATE_MODE="on"))
        self.assertEqual(out, "", "H3 was already raised in this human turn")

    def test_a_clean_turn_passes(self):
        s = api.sid("J")
        tr = transcript("what is x?", [("Bash", {"command": "grep -rn x src"})], report="x is defined in a.ts.")
        _, out = run_hook("stop_gate.py", [], {"session_id": s, "transcript_path": tr, "cwd": ROOT},
                          env=dict(ENV, LESSONS_STOP_GATE_MODE="on"))
        self.assertEqual(out, "")


class ProjectFactsAtStart(unittest.TestCase):
    def test_a_one_line_fact_of_this_project_is_shown_in_full_and_elsewhere_stays_one_line(self):
        out = api.mcp("lesson_record", {"trigger": f"Facts at start test {time.time()}", "rule": "the test repo builds with make",
                                        "evidence": "phase test", "kind": "fact", "scope": "repo:test", "load": "index", "force": True})
        mid = out.split("Recorded ", 1)[1].split(" ", 1)[0]
        _, here = api.get("/context?scope=repo:test")
        self.assertIn(f"[{mid}]", here, "a fact about the session's own repo arrives in full")
        _, there = api.get("/context?scope=repo:elsewhere")
        self.assertNotIn(f"[{mid}]", there)


if __name__ == "__main__":
    unittest.main()
