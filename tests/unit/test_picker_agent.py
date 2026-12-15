"""tools/picker_agent.py: the memory-picker agent file carries the index snapshot (a prompt-cache prefix) and points
at that snapshot's own delta file; with no snapshot it is the plain agent that reads the whole index."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import picker_agent  # noqa: E402

LINES = ["aaaaaaaa [lesson/global] WHEN: pushing | DO: ask", "bbbbbbbb [finding/repo:x] WHEN: x breaks | FOUND: y"]
SNAP = "# snapshot abcd1234, 2 memories, cut 2026-09-27T10:00Z\n" + "\n".join(LINES) + "\n"


class Build(unittest.TestCase):
    def setUp(self):
        self.template = open(picker_agent.TEMPLATE).read()
        self.text = picker_agent.build(self.template, "abcd1234", SNAP, "/logs/picker/delta-abcd1234.md")

    def test_the_real_template_still_has_the_steps_it_rewrites(self):
        self.assertIn(picker_agent.READ_STEP, self.template)
        self.assertIn(picker_agent.COUNT_STEP, self.template)

    def test_the_snapshot_is_inside_and_last(self):
        self.assertTrue(self.text.rstrip().endswith(LINES[-1]))
        for l in LINES:
            self.assertIn(l, self.text)
        self.assertNotIn("# snapshot abcd1234, 2 memories", self.text, "header comment lines are not index lines")

    def test_it_reads_its_own_delta_not_the_whole_index(self):
        self.assertIn("/logs/picker/delta-abcd1234.md", self.text)
        self.assertNotIn(picker_agent.READ_STEP, self.text)
        self.assertIn("Do not Read the INDEX file", self.text)

    def test_frontmatter_survives(self):
        self.assertTrue(self.text.startswith("---\nname: memory-picker\n"))

    def test_same_snapshot_same_bytes(self):
        again = picker_agent.build(self.template, "abcd1234", SNAP, "/logs/picker/delta-abcd1234.md")
        self.assertEqual(self.text, again, "the cache only hits on identical bytes")

    def test_a_changed_template_is_refused(self):
        with self.assertRaises(ValueError):
            picker_agent.build("---\nname: memory-picker\n---\nsomething else", "v", SNAP, "/d")


class Install(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.target = os.path.join(self.dir, "agents", "memory-picker.md")
        self.picker = os.path.join(self.dir, "picker")
        os.makedirs(self.picker)
        self.patches = [mock.patch.object(picker_agent, "targets", lambda: [self.target]),
                        mock.patch.object(picker_agent, "PICKER_DIR", self.picker)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_no_snapshot_installs_the_plain_agent(self):
        self.assertIn("plain", picker_agent.install())
        self.assertEqual(open(self.target, encoding="utf-8").read(), open(picker_agent.TEMPLATE, encoding="utf-8").read())

    def test_a_snapshot_is_installed_once(self):
        json.dump({"ver": "abcd1234"}, open(os.path.join(self.picker, "current.json"), "w"))
        open(os.path.join(self.picker, "snap-abcd1234.md"), "w").write(SNAP)
        index = os.path.join(self.dir, "agents", "memory-picker-index.md")
        self.assertEqual(picker_agent.install(), f"snapshot abcd1234 (installed: {self.target}, {index})")
        self.assertIn(os.path.join(self.picker, "delta-abcd1234.md"), open(self.target).read())
        self.assertEqual(picker_agent.install(), "snapshot abcd1234", "unchanged: not rewritten")

    def test_the_index_reading_type_is_installed_beside_it_without_the_snapshot(self):
        # Domain sessions (Globex) must not get the shared snapshot, and before 2026-11-21 they were told to use
        # general-purpose instead, which acted on its own in 204 of 976 runs (be3eba90). This type reads the INDEX file.
        json.dump({"ver": "abcd1234"}, open(os.path.join(self.picker, "current.json"), "w"))
        open(os.path.join(self.picker, "snap-abcd1234.md"), "w").write(SNAP)
        picker_agent.install()
        text = open(os.path.join(self.dir, "agents", "memory-picker-index.md"), encoding="utf-8").read()
        self.assertEqual(text, open(picker_agent.INDEX_TEMPLATE, encoding="utf-8").read())
        self.assertNotIn("INDEX snapshot", text)
        self.assertIn("tools: Read, mcp__lessons__lessons_get\n", text)

    def test_a_missing_snapshot_file_falls_back_to_plain(self):
        json.dump({"ver": "gone0000"}, open(os.path.join(self.picker, "current.json"), "w"))
        self.assertIn("plain", picker_agent.install())


class Targets(unittest.TestCase):
    """Every config dir the hooks run from gets the agent (2026-09-28: a second config dir, e.g. ~/.claude-<account>, had none)."""

    def test_hooked_config_dirs_and_the_running_one(self):
        home = tempfile.mkdtemp()
        for d, settings in ((".claude", '{"hooks": "lessons-mem0"}'), (".claude-acct", '{"x": ".memex/memex/hooks"}'),
                            (".claude-other", '{"hooks": {}}'), ("custom", "{}")):
            os.makedirs(os.path.join(home, d))
            open(os.path.join(home, d, "settings.json"), "w").write(settings)
        env = {"HOME": home, "CLAUDE_CONFIG_DIR": os.path.join(home, "custom")}
        with mock.patch.dict(os.environ, env), mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LESSONS_PICKER_AGENT", None)
            got = [os.path.relpath(t, home) for t in picker_agent.targets()]
        self.assertEqual(got, [".claude/agents/memory-picker.md", "custom/agents/memory-picker.md",
                               ".claude-acct/agents/memory-picker.md"])

    def test_tests_pin_a_single_target(self):
        with mock.patch.dict(os.environ, {"LESSONS_PICKER_AGENT": "/tmp/x/memory-picker.md"}):
            self.assertEqual(picker_agent.targets(), ["/tmp/x/memory-picker.md"])


if __name__ == "__main__":
    unittest.main()
