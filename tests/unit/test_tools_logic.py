"""Unit tests for the offline tools' logic: daily review parsing, automatic signals, the resource wrapper's CLI."""
from __future__ import annotations

import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import auto_signals  # noqa: E402
import daily_review  # noqa: E402
import sync_skills  # noqa: E402


def point(evidence, created="2026-09-01T00:00:00", status="active"):
    return {"id": "abcd1234-0000", "payload": {"status": status, "kind": "fact", "trigger": "when", "evidence": evidence,
                                              "created_at": created}}


class SuggestedEdits(unittest.TestCase):
    def test_contradictions_and_edit_suggestions_are_listed(self):
        ev = ("[contradicted 2026-09-10, me@work.com] only true in the personal account\n"
              "[helped 2026-09-10] used it. One addition worth knowing: chain NOT filters\n"
              "[helped 2026-09-10] used exactly as written")
        rows = daily_review.suggested_edits([point(ev)], "2026-09-08")
        self.assertEqual([(r["outcome"], r["account"]) for r in rows], [("contradicted", "me@work.com"), ("helped", "")])

    def test_plain_praise_and_loose_words_are_not_edits(self):
        # 2026-09-10: "instead" and "different" matched ordinary confirmations and listed them as edits
        ev = "[helped 2026-09-10] measured it instead of guessing; a different run agreed"
        self.assertEqual(daily_review.suggested_edits([point(ev)], "2026-09-08"), [])

    def test_notes_carried_over_by_a_supersede_are_not_open(self):
        ev = ("[helped 2026-09-10] two gaps worth adding: x\nSuperseded 11112222-0000: folded in the gaps\n"
              "[helped 2026-09-10] used it")
        self.assertEqual(daily_review.suggested_edits([point(ev, created="2026-09-10T15:00:00")], "2026-09-08"), [])

    def test_old_notes_and_inactive_memories_are_skipped(self):
        self.assertEqual(daily_review.suggested_edits([point("[contradicted 2026-09-01] wrong")], "2026-09-08"), [])
        self.assertEqual(daily_review.suggested_edits([point("[contradicted 2026-09-10] wrong", status="retired")], "2026-09-08"), [])


class AutoSignals(unittest.TestCase):
    CHECK = 'test -x "$(git rev-parse --show-toplevel)/tools/firebase-auth-cli/artem.sh" && echo present'

    def test_check_command_detected_in_a_later_bash_call(self):
        self.assertTrue(auto_signals.ran_check({"verify": self.CHECK},
                                               'TOOL Bash: test -x "$(git rev-parse --show-toplevel)/tools/firebase-auth-cli/artem.sh" && echo present'))

    def test_check_text_in_output_or_prose_does_not_count(self):
        self.assertFalse(auto_signals.ran_check({"verify": self.CHECK}, "RESULT: test -x \"$(git rev-parse ..."))

    def test_short_checks_never_match(self):
        self.assertFalse(auto_signals.ran_check({"verify": "ls"}, "TOOL Bash: ls"))

    def test_test_sessions_are_not_counted_as_activity(self):
        self.assertTrue(all(p.isupper() or p.endswith("-") for p in auto_signals.TEST))
        self.assertNotIn("b02ebcb3", auto_signals.TEST)


class ResourceCli(unittest.TestCase):
    """tools/resource.py: argument handling that needs no server."""

    def run_cli(self, *args):
        return subprocess.run([sys.executable, os.path.join(ROOT, "tools", "resource.py"), *args], capture_output=True,
                              text=True, timeout=20, env=dict(os.environ, LESSONS_SERVER="http://127.0.0.1:9"))

    def test_run_needs_a_command(self):
        p = self.run_cli("run", "gpu", "--session", "TSTUNIT-CLI1")
        self.assertEqual(p.returncode, 2)
        self.assertIn("run needs a command after --", p.stderr)

    def test_options_after_the_resource_are_options_not_the_command(self):
        # 2026-09-11: argparse REMAINDER took "--session ..." as the command to run
        p = self.run_cli("run", "gpu", "--session", "TSTUNIT-CLI1", "--wait", "0")
        self.assertIn("run needs a command after --", p.stderr)

    def test_server_down_is_an_error_not_a_hang(self):
        p = self.run_cli("status")
        self.assertNotEqual(p.returncode, 0)


class SkillFrontmatter(unittest.TestCase):
    def write(self, text):
        import tempfile
        d = tempfile.mkdtemp(prefix="lessons-skillfm-")
        p = os.path.join(d, "SKILL.md")
        open(p, "w").write(text)
        return p

    def test_plain_quoted_and_folded_descriptions(self):
        self.assertEqual(sync_skills.frontmatter(self.write("---\nname: a\ndescription: Do A things.\n---\nbody"))["description"],
                         "Do A things.")
        self.assertEqual(sync_skills.frontmatter(self.write('---\nname: b\ndescription: "Quoted: B."\n---\n'))["description"],
                         "Quoted: B.")
        fm = sync_skills.frontmatter(self.write("---\nname: c\ndescription: >\n  Folded over\n  two lines.\nother: x\n---\n"))
        self.assertEqual((fm["description"], fm["other"]), ("Folded over two lines.", "x"))
        self.assertEqual(sync_skills.frontmatter(self.write("no header")), {})


if __name__ == "__main__":
    unittest.main()
