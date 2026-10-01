"""Unit tests for the offline tools' logic: daily review parsing, automatic signals, the resource wrapper's CLI."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import auto_signals  # noqa: E402
import daily_review  # noqa: E402
import sync_skills  # noqa: E402
import volatile_sweep  # noqa: E402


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


class StopHookPatterns(unittest.TestCase):
    def test_reads_the_live_stop_hook(self):
        claim, evid = daily_review.evidence_patterns(os.path.join(ROOT, "hooks", "stop_check.py"))
        self.assertIsNotNone(claim)
        self.assertIsNotNone(evid)
        self.assertTrue(claim.search("I fixed it."))
        self.assertTrue(evid.search("tests passed"))

    def test_old_done_name_still_reads_and_missing_names_do_not_crash(self):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as fh:
            fh.write('import re\nDONE = re.compile(r"done")\nEVIDENCE = re.compile(r"ran")\n')
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as fh2:
            fh2.write("X = 1\n")
        try:
            claim, evid = daily_review.evidence_patterns(fh.name)
            self.assertTrue(claim.search("done") and evid.search("ran"))
            self.assertEqual(daily_review.evidence_patterns(fh2.name), (None, None))
        finally:
            os.unlink(fh.name)
            os.unlink(fh2.name)

    def test_merged_fixes_are_not_in_flight(self):
        self.assertTrue(daily_review.describes_fix_in_flight("Fixed on branch `fix/x` (commit 1cd3881a72)"))
        self.assertFalse(daily_review.describes_fix_in_flight("#8541 (llm, merged 2026-09-10, commit 67b970c173)"))
        self.assertFalse(daily_review.describes_fix_in_flight("no fix yet"))

    def test_selector_outage_is_measured(self):
        import tempfile
        rows = [{"ts": "2026-09-11T16:06:48+00:00", "event": "selector.call", "ok": True},
                {"ts": "2026-09-12T03:00:00+00:00", "event": "selector.call", "ok": False, "error": "timed out"},
                {"ts": "2026-09-12T04:00:00+00:00", "event": "http.prompt", "outage_block": "index"},
                {"ts": "2026-09-12T05:00:00+00:00", "event": "http.prompt", "outage_block": "reminder"},
                {"ts": "2026-09-13T01:00:00+00:00", "event": "selector.call", "ok": True}]
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as fh:
            fh.write("\n".join(json.dumps(r) for r in rows) + "\n")
        try:
            h = daily_review.selector_health("2026-09-12", [fh.name])
        finally:
            os.unlink(fh.name)
        self.assertEqual((h["calls_ok"], h["calls_failed"]), (0, 1))
        self.assertEqual(h["last_ok"], "2026-09-11T16:06:48+00:00")   # a later day's success does not count
        self.assertEqual(h["outage_blocks"], {"index": 1, "reminder": 1})
        self.assertEqual(h["last_error"], "timed out")

    def test_skipped_calls_are_not_failures_and_a_down_box_is_named(self):
        """2026-09-17 reported '0 ok, 0 failed' on a day the box was down with no model loaded: nothing in the line
        said whether the selector was unused or unreachable, and on 09-16 the 46 calls it never attempted were
        counted as failures."""
        import tempfile
        rows = [{"ts": "2026-09-16T12:00:00+00:00", "event": "selector.call", "ok": True},
                {"ts": "2026-09-16T13:31:42+00:00", "event": "selector.box", "state": "down",
                 "reason": "no model loaded"},
                {"ts": "2026-09-17T03:00:00+00:00", "event": "selector.call", "ok": False,
                 "skipped": "box_down", "error": "box down"},
                {"ts": "2026-09-17T03:05:00+00:00", "event": "selector.call", "ok": False,
                 "skipped": "breaker_open", "error": "breaker open"},
                {"ts": "2026-09-17T04:00:00+00:00", "event": "http.prompt", "outage_block": "shortlist"}]
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as fh:
            fh.write("\n".join(json.dumps(r) for r in rows) + "\n")
        try:
            h = daily_review.selector_health("2026-09-17", [fh.name])
        finally:
            os.unlink(fh.name)
        self.assertEqual((h["calls_ok"], h["calls_failed"]), (0, 0), "a call never attempted is not a failure")
        self.assertEqual(h["calls_skipped"], {"box_down": 1, "breaker_open": 1})
        self.assertEqual(h["box"], {"state": "down", "reason": "no model loaded",
                                    "since": "2026-09-16T13:31:42+00:00"})
        store = {"active": 1, "by_kind": {}, "recalls": 0, "helped": 0, "contradicted": 0, "feedback_rate": 0.0,
                 "at_default_conf": 0, "in_flight_findings": [], "duplicate_pairs": [], "never_recalled": [],
                 "numeric_without_verify": []}
        sess = {"sessions": 0, "injections": 0, "injections_by_trigger": {}, "injection_tokens": 0,
                "lessons_tool_calls": {}, "stop_blocks": 0, "stop_blocks_still_valid": 0,
                "repeated_within_session": {}, "selector": h}
        line = next(x for x in daily_review.render("2026-09-17", store, sess, {}, "").splitlines()
                    if "selector calls" in x)
        self.assertIn("box down (no model loaded) since 2026-09-16", line)
        self.assertIn("never attempted", line)

    def test_checkins_are_not_counted_as_blocks(self):
        self.assertEqual(daily_review.stop_message_kind("Stop hook feedback:\nMemory check-in, asked once per memory."), "checkin")
        self.assertEqual(daily_review.stop_message_kind("Stop hook feedback:\nBefore finishing: your report says"), "block")
        self.assertIsNone(daily_review.stop_message_kind("please fix the bug"))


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


class ReportGuard(unittest.TestCase):
    """daily_review.py must never replace a report a review has written into (2026-09-16: it replaced 09-15's)."""

    def test_the_reviews_own_write_up_counts_as_reviewed(self):
        self.assertTrue(daily_review.already_reviewed("# Memory review\n\n## Store\n...\n\n## Verdict\n\nThe number that matters"))

    def test_a_judged_what_to_improve_section_counts_as_reviewed(self):
        self.assertTrue(daily_review.already_reviewed("## Store\n\n## What to improve\n\nMerge the fix."))

    def test_bare_numbers_are_not_reviewed(self):
        self.assertFalse(daily_review.already_reviewed("## Store\n\n## What to improve\n\n_Skipped (--no-llm)._\n"))
        self.assertFalse(daily_review.already_reviewed(""))


class VolatileSweep(unittest.TestCase):
    """The sweep runs stored CHECK lines. Two things have to hold: it never runs one that writes, and it runs each in
    the repo the memory's scope names (2026-09-16: half the store 'fails' when checked from the wrong directory)."""

    def test_it_refuses_anything_that_is_not_a_read(self):
        for bad in ("rm -rf build", "git push origin main", "curl -s -X POST http://localhost:8765/lessons",
                    "docker compose up -d", "npm run deploy", "", "   "):
            self.assertTrue(volatile_sweep.runnable(bad), f"should be refused: {bad!r}")
        for ok in ("test -f docker-compose.yml", "grep -q LESSONS_SERVER hooks/server_auth.py",
                   "git rev-parse --abbrev-ref HEAD", "curl -s http://localhost:8765/health",
                   "python3 -c 'import sys; sys.exit(0)'", "docker ps --filter name=lessons"):
            self.assertEqual(volatile_sweep.runnable(ok), "", f"should be allowed: {ok!r}")

    def test_a_check_runs_in_the_repo_its_scope_names(self):
        d = volatile_sweep.scope_dir("repo:lessons-mem0")
        self.assertTrue(os.path.exists(os.path.join(d, "server.py")), "repo:lessons-mem0 maps to the store's checkout")
        self.assertTrue(os.path.isdir(volatile_sweep.scope_dir("repo:one-nobody-has")),
                        "an unknown scope still runs somewhere rather than crashing the sweep")

    def test_the_result_says_where_it_ran_and_what_came_back(self):
        r = volatile_sweep.run_check({"scope": "repo:lessons-mem0", "verify": "test -f server.py"})
        self.assertEqual((r["ran"], r["ok"]), (True, True))
        self.assertTrue(r["cwd"].endswith(os.path.join(".memex", "memex")))
        r = volatile_sweep.run_check({"scope": "repo:lessons-mem0", "verify": "test -f no-such-file-here"})
        self.assertEqual((r["ran"], r["ok"]), (True, False))
        r = volatile_sweep.run_check({"scope": "global", "verify": "rm -rf /tmp/x"})
        self.assertEqual((r["ran"], r["reason"]), (False, "not read-only"))

    def test_a_check_this_machine_cannot_ask_is_not_a_failed_claim(self):
        # 2026-09-16: the only two failures in the whole store were expired gcloud credentials, not stale memories
        r = volatile_sweep.run_check({"scope": "global", "verify":
                                      "python3 -c \"import sys; sys.stderr.write('Reauthentication failed'); sys.exit(1)\""})
        self.assertFalse(r["ran"])
        self.assertIn("could not ask", r["reason"])
        r = volatile_sweep.run_check({"scope": "repo:lessons-mem0", "verify": "grep -q NOTHINGLIKETHIS README.md"})
        self.assertEqual((r["ran"], r["ok"]), (True, False), "a plain non-zero exit is still a failed claim")


if __name__ == "__main__":
    unittest.main()


class SyncPort(unittest.TestCase):
    """tools/install_gate.py publishes the sync port only on a machine that syncs."""

    def setUp(self):
        import importlib
        import tempfile
        sys.path.insert(0, os.path.join(ROOT, "tools"))
        self.ig = importlib.import_module("install_gate")
        self.dir = tempfile.mkdtemp()
        self.saved = self.ig.ROOT, self.ig.OVERRIDE
        self.ig.ROOT, self.ig.OVERRIDE = self.dir, os.path.join(self.dir, "docker-compose.override.yml")

    def tearDown(self):
        self.ig.ROOT, self.ig.OVERRIDE = self.saved

    def env(self, text):
        with open(os.path.join(self.dir, ".env"), "w") as fh:
            fh.write(text)

    def test_off_by_default_publishes_nothing(self):
        self.env("GATE_HOST_PORT=8764\n")
        self.assertEqual(self.ig.ensure_sync_port(), [])
        self.assertFalse(os.path.exists(self.ig.OVERRIDE))

    def test_on_publishes_then_off_removes(self):
        self.env("LESSONS_SYNC=on\nLESSONS_LAN_BIND=100.64.0.9\n")
        self.assertTrue(self.ig.ensure_sync_port())
        self.assertIn("8767:8767", open(self.ig.OVERRIDE).read())
        self.assertEqual(self.ig.ensure_sync_port(), [], "nothing to do the second time")
        self.env("LESSONS_SYNC=off\n")
        self.assertTrue(self.ig.ensure_sync_port())
        self.assertFalse(os.path.exists(self.ig.OVERRIDE))

    def test_a_users_own_override_is_left_alone(self):
        self.env("LESSONS_SYNC=off\n")
        with open(self.ig.OVERRIDE, "w") as fh:
            fh.write("services: {}\n")
        self.assertEqual(self.ig.ensure_sync_port(), [])
        self.assertTrue(os.path.exists(self.ig.OVERRIDE))
