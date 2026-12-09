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

    def test_the_index_reading_type_has_the_same_two_tools(self):
        with open(os.path.join(ROOT, "agents", "memory-picker-index.md")) as fh:
            head = fh.read().split("---")[1]
        self.assertIn("name: memory-picker-index\n", head)
        self.assertIn("tools: Read, mcp__lessons__lessons_get\n", head)

    def test_a_picker_of_any_other_type_is_refused(self):
        # 2026-11-21: every picker that ran commands, edited files, opened a PR or dispatched a workflow was
        # general-purpose (204 of 976 runs); the two picker types never did (be3eba90).
        pick = "RULES: x\n    INDEX: /tmp/logs/memory-index.md\n    SITUATION: fixing the decider"
        stop = picker.agent_guard("Agent", {"subagent_type": "general-purpose", "prompt": pick})
        self.assertIn("STOP", stop)
        self.assertIn("lessons_recall", stop, "what to do when neither picker type exists")
        self.assertIsNotNone(picker.agent_guard("Agent", {"prompt": pick}), "no type means general-purpose")
        self.assertIsNotNone(picker.agent_guard("Task", {"subagent_type": "Explore", "prompt": pick}))
        for ok in picker.PICKER_TYPES:
            self.assertIsNone(picker.agent_guard("Agent", {"subagent_type": ok, "prompt": pick}))

    def test_other_agents_and_tools_are_left_alone(self):
        self.assertIsNone(picker.agent_guard("Agent", {"subagent_type": "general-purpose", "prompt": "review PR 12"}))
        # 2026-12-09: an analysis agent whose brief mentioned picker runs ("first message contains "INDEX:" and
        # "SITUATION:"") was refused; only the block's own lines count
        mention = 'Picker runs are those whose first user message contains "INDEX:" and "SITUATION:". Measure them.'
        self.assertIsNone(picker.agent_guard("Agent", {"subagent_type": "general-purpose", "prompt": mention}))
        self.assertIsNone(picker.agent_guard("Bash", {"command": "echo INDEX: SITUATION:"}))
        self.assertIsNone(picker.agent_guard("Agent", None), "a malformed call never raises")


if __name__ == "__main__":
    unittest.main()
