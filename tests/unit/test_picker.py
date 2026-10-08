"""hooks/picker.py: while the selector is down the path guard holds the next acting tool call until the session has
spawned the memory-picker agent, and it always fails open."""
import datetime
import json
import os
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["LESSONS_HOOK_STATE_DIR"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.join(ROOT, "hooks"))
import picker  # noqa: E402

BLOCK = ("## From memory, before you act\n\n- [x]\n\n" + picker.HEADING + " before you act\n\n"
         "    INDEX: /tmp/logs/memory-index.md\n    SITUATION: <...>")


def transcript(*entries) -> str:
    path = os.path.join(tempfile.mkdtemp(), "t.jsonl")
    with open(path, "w") as fh:
        for e in entries:
            fh.write(json.dumps(e) + "\n")
    return path


def agent_call(prompt: str, name: str = "Agent", ago: float = 0.0) -> dict:
    ts = datetime.datetime.fromtimestamp(time.time() - ago, datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    return {"type": "assistant", "timestamp": ts,
            "message": {"content": [{"type": "tool_use", "name": name, "input": {"prompt": prompt}}]}}


class Picker(unittest.TestCase):
    def test_nothing_is_held_when_no_spawn_was_asked_for(self):
        self.assertFalse(picker.require("s-none", "## From memory, before you act\n\n- [x]"))
        self.assertEqual(picker.block("s-none", transcript()), (None, None))

    def test_the_next_call_is_stopped_until_the_agent_was_spawned(self):
        self.assertTrue(picker.require("s-hold", BLOCK))
        msg, decision = picker.block("s-hold", transcript())
        self.assertEqual(decision, "picker_stop")
        self.assertIn("memory-picker", msg)
        self.assertIn("If you are a subagent", msg)
        t = transcript(agent_call("INDEX: /x/logs/memory-index.md\nSITUATION: pushing the platform branch"))
        self.assertEqual(picker.block("s-hold", t), (None, "picker_spawned"))
        self.assertEqual(picker.block("s-hold", t), (None, None), "once satisfied it stays quiet")

    def test_a_spawn_from_before_the_request_does_not_count(self):
        picker.require("s-old", BLOCK)
        t = transcript(agent_call("INDEX: /x/logs/memory-index.md\nSITUATION: an earlier task", ago=3600))
        self.assertEqual(picker.block("s-old", t)[1], "picker_stop")

    def test_an_unrelated_agent_call_does_not_count(self):
        picker.require("s-other", BLOCK)
        t = transcript(agent_call("find where the router is defined"))
        self.assertEqual(picker.block("s-other", t)[1], "picker_stop")

    def test_a_subagents_call_is_never_held(self):
        picker.require("s-sub", BLOCK)
        self.assertEqual(picker.block("s-sub", transcript(), agent_id="a1b2c3"), (None, None))
        self.assertEqual(picker.block("s-sub", transcript())[1], "picker_stop", "the main thread is still held")
        self.assertEqual(picker._load("s-sub").get("stops"), 1, "the subagent's call used no stop")

    def test_it_fails_open_after_two_stops(self):
        picker.require("s-open", BLOCK)
        t = transcript()
        self.assertEqual(picker.block("s-open", t)[1], "picker_stop")
        self.assertEqual(picker.block("s-open", t)[1], "picker_stop")
        self.assertEqual(picker.block("s-open", t), (None, "picker_gave_up"))
        self.assertEqual(picker.block("s-open", t), (None, None))

    def test_a_request_nobody_acted_on_goes_stale(self):
        picker.require("s-stale", BLOCK)
        st = picker._load("s-stale")
        st["since"] = time.time() - picker.STALE_S - 1
        picker._save("s-stale", st)
        self.assertEqual(picker.block("s-stale", transcript()), (None, "picker_stale"))

    def test_the_agent_definition_is_read_only_plus_the_fetch(self):
        with open(os.path.join(ROOT, "agents", "memory-picker.md")) as fh:
            head = fh.read().split("---")[1]
        self.assertIn("name: memory-picker", head)
        self.assertIn("tools: Read, mcp__lessons__lessons_get", head)
        # pinned, not the alias: on 2026-09-29 `sonnet` still ran claude-sonnet-5 a day after Sonnet 5.5 shipped.
        # Haiku 5.5 since 2026-10-08: 37/40 vs Sonnet 5.5's 38/40 on eval/cases.json at 1/15 the cost.
        self.assertIn("model: claude-haiku-5-5", head)
        with open(os.path.join(ROOT, "agents", "memory-picker.md")) as fh:
            body = fh.read()
        self.assertIn("Do NOT copy memory text", body, "the reply is ids and reasons, never re-typed memories")


if __name__ == "__main__":
    unittest.main()
