"""The Stop-hook check-in (hooks/stop_feedback.py) end to end against the test server: when it asks, when it must not,
and that it never asks twice. Ported from tests/test_feedback_gate.py, which looked up real memories in the live
store and broke the day those memories were superseded."""
from __future__ import annotations

import hashlib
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
from support import api  # noqa: E402

STATE = tempfile.mkdtemp(prefix="lessons-gate-")
ENV = dict(os.environ, LESSONS_SERVER=api.BASE, LESSONS_HOOK_STATE_DIR=STATE, LESSONS_HOOK_LOG_DIR=os.path.join(ROOT, "logs-test"))
FINISHED = "Fixed it and committed as abc123; all tests pass."


def record(tag):
    out = api.mcp("lesson_record", {"trigger": f"gate test {tag} {time.time()}", "rule": "rule", "evidence": "test",
                                    "kind": "finding", "scope": "repo:test", "force": True})
    return out.split("Recorded ", 1)[1][:8]


class Gate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ids = [record(i) for i in range(8)]
        cls.A, cls.B = cls.ids[0], cls.ids[1]

    def setUp(self):
        self.sess = api.sid("G")
        self.key = hashlib.sha1(self.sess.encode()).hexdigest()[:16]
        self.tr = os.path.join(tempfile.mkdtemp(), "t.jsonl")

    def seen(self, *ids):
        os.makedirs(os.path.join(STATE, "seen"), exist_ok=True)
        with open(os.path.join(STATE, "seen", self.key), "w") as fh:
            fh.write("\n".join(i + "-0000" for i in ids) + "\n")

    def transcript(self, prompts, reported=(), last=FINISHED, extra_user=()):
        with open(self.tr, "w") as fh:
            for i in range(prompts):
                fh.write(json.dumps({"type": "user", "message": {"content": f"human prompt {i}"}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": "<task-notification>x</task-notification>"}}) + "\n")
            for u in extra_user:
                fh.write(json.dumps({"type": "user", "message": {"content": u}}) + "\n")
            fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": last}]}}) + "\n")
            for r in reported:
                fh.write(json.dumps({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "name": "mcp__lessons__lesson_feedback", "input": {"id": r, "outcome": "helped"}}]}}) + "\n")

    def run_hook(self, active=False):
        p = subprocess.run(["/usr/bin/python3", os.path.join(ROOT, "hooks", "stop_feedback.py")], env=ENV, timeout=20,
                           input=json.dumps({"session_id": self.sess, "transcript_path": self.tr, "stop_hook_active": active}),
                           capture_output=True, text=True)
        out = json.loads(p.stdout) if p.stdout.strip() else {}
        return out.get("decision"), out.get("reason", "")

    def test_nothing_delivered_no_ask(self):
        self.transcript(3)
        self.assertIsNone(self.run_hook()[0])

    def test_first_prompt_is_too_early_and_notifications_do_not_count(self):
        self.seen(self.A)
        self.transcript(1)
        self.assertIsNone(self.run_hook()[0])

    def test_asks_names_the_memory_and_never_repeats(self):
        self.seen(self.A)
        self.transcript(2)
        d, reason = self.run_hook()
        self.assertEqual(d, "block")
        self.assertIn(f"[{self.A}]", reason)
        self.assertIn(f'session="{self.sess[:12]}"', reason)
        self.assertIsNone(self.run_hook()[0], "the same memory is never asked about twice")

    def test_rate_limit_then_only_the_new_one(self):
        self.seen(self.A)
        self.transcript(2)
        self.run_hook()
        self.seen(self.A, self.B)
        self.transcript(3)
        self.assertIsNone(self.run_hook()[0], "one prompt after an ask: rate limit")
        self.transcript(4)
        d, reason = self.run_hook()
        self.assertEqual((d, f"[{self.B}]" in reason, f"[{self.A}]" in reason), ("block", True, False))

    def test_already_reported_is_skipped(self):
        self.seen(self.A, self.B)
        self.transcript(4, reported=[self.A])
        d, reason = self.run_hook()
        self.assertEqual((d, f"[{self.A}]" in reason, f"[{self.B}]" in reason), ("block", False, True))

    def test_another_stop_hook_already_blocked(self):
        self.seen(self.A)
        self.transcript(4)
        self.assertIsNone(self.run_hook(active=True)[0])

    def test_backlog_asks_the_newest_six_and_drops_the_rest(self):
        self.seen(*self.ids)
        self.transcript(2)
        d, reason = self.run_hook()
        self.assertEqual((d, f"[{self.ids[-1]}]" in reason, f"[{self.ids[0]}]" in reason), ("block", True, False))
        self.transcript(4)
        self.assertIsNone(self.run_hook()[0], "the older two are left to the automatic signals")

    def test_a_stop_hook_message_is_not_a_prompt(self):
        self.seen(self.A)
        self.transcript(1, extra_user=["Stop hook feedback:\nBefore finishing..."])
        self.assertIsNone(self.run_hook()[0])

    def test_the_final_reply_comes_from_the_payload(self):
        self.seen(self.A)
        self.transcript(3, last="Should I also update the tests?")       # the transcript lags: previous reply
        p = subprocess.run(["/usr/bin/python3", os.path.join(ROOT, "hooks", "stop_feedback.py")], env=ENV, timeout=20,
                           input=json.dumps({"session_id": self.sess, "transcript_path": self.tr, "stop_hook_active": False,
                                             "last_assistant_message": "Deployed to dev; all tests pass."}),
                           capture_output=True, text=True)
        self.assertEqual(json.loads(p.stdout or "{}").get("decision"), "block")

    def test_only_after_finished_work(self):
        self.seen(self.A)
        for last in ("I changed the handler. Should I also update the tests?",
                     "Build is running in the background; I will report when it finishes.",
                     "Here is how the selector works: it reads the whole index."):
            self.transcript(3, last=last)
            self.assertIsNone(self.run_hook()[0], last)
        self.transcript(3, last="Deployed to dev and verified with a live call; PR #8548 is green.")
        self.assertEqual(self.run_hook()[0], "block")


if __name__ == "__main__":
    unittest.main()
