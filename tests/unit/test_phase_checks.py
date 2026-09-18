"""Phase detection, failure lines and the stop gate's required-step rules (hooks/phases.py, hooks/completion.py).
Runs under /usr/bin/python3 (3.9) too: hooks run there. Cases come from the 2026-09-14 session analysis."""
from __future__ import annotations

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "hooks"))
os.environ.setdefault("LESSONS_SERVER", "http://127.0.0.1:9")

import completion  # noqa: E402
import phases  # noqa: E402

ALL = lambda ids: list(ids)  # noqa: E731  every source memory active
NONE = lambda ids: []  # noqa: E731
SVC = "Edit: /Users/a/Projects/speechify/agents/platform/1/platform/services/llm/app/src/x.ts"
CWD = "/Users/a/Projects/speechify/agents/platform/1/platform"


class Phases(unittest.TestCase):
    def detect(self, cmd, repo="platform"):
        hit = phases.detect("Bash", {"command": cmd}, repo)
        return hit[0] if hit else None

    def test_git_dash_c_push_is_a_push(self):
        # the action-rule regex on `git push` missed this form on 2026-09-14
        self.assertEqual(self.detect("git -C /Users/a/platform push origin HEAD"), "push:platform")

    def test_order_prefers_the_more_specific_phase(self):
        self.assertEqual(self.detect("git add x && git commit -m y && git push"), "push:platform")
        self.assertEqual(self.detect("gh pr create --fill"), "pr-create:platform")
        self.assertEqual(self.detect("./tools/development_tag.sh llm"), "deploy:platform")

    def test_reads_and_local_calls_are_not_phases(self):
        for cmd in ("grep -rn push src", "ls -la", "curl -s http://localhost:3009/v4/chats", "cat README.md"):
            self.assertIsNone(self.detect(cmd), cmd)

    def test_external_calls_and_gcp_are(self):
        self.assertEqual(self.detect("curl -s https://api.composio.dev/v3/tools", ""), "external-api:?")
        self.assertEqual(self.detect("gcloud logging read 'x'", ""), "gcp:?")

    def test_first_edit_in_a_repo(self):
        self.assertEqual(phases.detect("Edit", {"file_path": "/x/a.ts"}, "platform")[0], "edit:platform")


class Failures(unittest.TestCase):
    def test_real_failures(self):
        self.assertIsNotNone(phases.failure("Exit code 128\nfatal: repository 'https://github.com/arshtepe/browser-mcp/' not found"))
        self.assertIsNotNone(phases.failure({"stdout": "", "stderr": "ERROR: (gcloud) The project property must be set", "exit_code": 1}))
        self.assertIsNotNone(phases.failure("(eval):6: command not found: psql", is_error=True, command="psql -h localhost"))

    def test_output_that_mentions_errors_is_not_a_failure(self):
        # 2026-09-14: searching prod logs full of "failed" fired on 140 of 545 calls
        self.assertIsNone(phases.failure('16:18:22 Activity "extractContentToArtifact" failed', command="gcloud logging read x"))
        self.assertIsNone(phases.failure({"stdout": "Error: fetch failed", "stderr": "", "exit_code": 0}))

    def test_own_scripts_hooks_and_refusals_are_not_failures(self):
        self.assertIsNone(phases.failure("Exit code 1\nTraceback (most recent call last):\nKeyError: 'total'", command="python3 - <<'EOF'\nx\nEOF"))
        self.assertIsNone(phases.failure("PreToolUse:Bash hook error: [path_guard.py]: Memory for what you are about to do", is_error=True))
        self.assertIsNone(phases.failure("Permission for this action was denied by the Claude Code auto mode classifier.", is_error=True))

    def test_exploration_misses_are_not_failures(self):
        self.assertIsNone(phases.failure("Exit code 1\nls: /Users/artem/.claude/code-review: No such file or directory",
                                         command="cd ~/.claude/lessons-mem0 && ls ~/.claude/code-review"))
        self.assertIsNone(phases.failure("Exit code 1\n(eval):1: no matches found: ../eslint.config.*", command="ls ../eslint.config.*"))
        self.assertIsNotNone(phases.failure("Exit code 127\n(eval):12: command not found: psql", command="set -a; psql -h localhost"))

    def test_heredoc_text_is_not_a_command(self):
        self.assertIsNone(phases.detect("Bash", {"command": "cat > ~/.claude/CLAUDE.md <<'EOF'\nnever run psql or gcloud here\nEOF"}, ""))

    def test_same_error_with_other_numbers_has_one_signature(self):
        self.assertEqual(phases.signature("HTTP 404 for request 8f3a2b1c9d"), phases.signature("HTTP 404 for request 11aa22bb33"))


class RequiredSteps(unittest.TestCase):
    def rules(self, turn, report="", ask="fix the ticket", session=None, active=ALL, cwd=CWD, asks=None):
        return [h["rule"] for h in completion.check(turn, (session or []) + turn, report, ask, cwd, active, asks=asks)]

    def test_push_after_service_edit_without_local_run(self):
        # 701509b2: fixes pushed to #8603 with only unit tests
        turn = [SVC, "Bash: pnpm test", "Bash: git -C /x/platform push"]
        self.assertIn("H1", self.rules(turn))
        self.assertNotIn("H1", self.rules([SVC, "Bash: curl -s http://localhost:3009/v4/chats", "Bash: git push"]))

    def test_pushed_without_greptile_retrigger_but_not_when_retriggered(self):
        self.assertIn("H2", self.rules(["Bash: git push"]))
        self.assertNotIn("H2", self.rules(["Bash: git push", "Bash: gh pr comment 8603 --body '@greptileai re-review'"]))

    def test_pr_opened_and_not_watched(self):
        # 7390b8b2: "Reported." after opening #8583
        self.assertIn("H3", self.rules(["Bash: gh pr create --fill"]))
        self.assertNotIn("H3", self.rules(["Bash: gh pr create --fill", 'Monitor: {"description": "PR checks"}']))

    def test_asking_before_read_only_gcp(self):
        # 701509b2 turn 0: "... gcloud logging read ... OK to run it?"
        report = "The script runs `gcloud logging read` 40 times. OK to run it? Then all 151."
        self.assertEqual(self.rules([], report=report, ask="continue"), ["H5"])

    def test_uncommitted_service_edits_unless_the_report_says_why(self):
        # 7611279c: implemented, left staged
        self.assertIn("H7", self.rules([SVC], ask="implement the ticket"))
        self.assertNotIn("H7", self.rules([SVC], ask="implement the ticket", report="Left uncommitted until you review."))

    def test_finished_implementation_with_no_pr(self):
        # 8c0030cc (PLA-11795): "fix it", code and tests, then "say the word and I'll open the PR"
        report = "Full suite green. Still outstanding: no PR. Say the word and I'll open the PR."
        self.assertIn("H9", self.rules([SVC, "Bash: pnpm test"], report=report, ask="fix it"))
        self.assertIn("H9", self.rules(["Bash: git commit -m fix"], report=report, ask="continue",
                                       session=[SVC], asks=["fix it", "continue"]), "the implementation ask came earlier")
        self.assertNotIn("H9", self.rules([SVC, "Bash: git push", "Bash: gh pr create --fill"], ask="fix it"))
        self.assertNotIn("H9", self.rules([SVC], ask="fix it but no PR yet, I want to look first"))
        self.assertNotIn("H9", self.rules(["Bash: grep -rn x src"], ask="what does x do", session=[SVC],
                                          asks=["fix it", "what does x do"]), "a later question turn touches nothing")
        self.assertNotIn("H9", self.rules(["Edit: /Users/a/Projects/wywallet/services/api/x.ts"], ask="fix it",
                                          cwd="/Users/a/Projects/wywallet"), "only the platform repo has this flow")

    def test_greptile_pending_at_stop_is_no_longer_a_rule(self):
        """H8 retired 2026-09-18: it could only fire on a turn that HAD re-triggered Greptile and said so, i.e. on the
        sessions doing the right thing (10 of 16 shadow blocks on 09-17; 41 of 48 judged wrong in the 16-day replay)."""
        turn = ["Bash: gh pr comment 8555 --body '@greptileai'"]
        self.assertNotIn("H8", self.rules(turn, report="Re-triggered; I'll wait past the comment lag."))

    def test_rules_need_their_memory(self):
        self.assertEqual(self.rules([SVC, "Bash: git push", "Bash: gh pr create"], active=NONE), [])

    def test_outside_platform_most_rules_stay_quiet(self):
        turn = ["Edit: /Users/a/Projects/wywallet/app/x.ts", "Bash: git push"]
        self.assertEqual(self.rules(turn, cwd="/Users/a/Projects/wywallet"), [])

    def test_feedback_is_inferred_from_the_rules(self):
        hits = completion.check([SVC, "Bash: git push"], [SVC, "Bash: git push"], "", "fix", CWD, ALL)
        fb = completion.infer_feedback(["4b899107", "97fe2101", "32c77ba3"], hits, [SVC, "Bash: git push"])
        self.assertIn("4b899107", fb["missed"])
        self.assertIn("97fe2101", fb["unknown"])

    def test_a_commit_after_a_long_add_list_counts_as_committed(self):
        # a10c379b 2026-09-14 17:18: H7 fired though the command ended in `git -c commit.gpgsign=false commit`
        cmd = ("cd /x/platform && P=services/llm/app/src/modules && git add " + " ".join(f"$P/content/service/file-{i}.ts" for i in range(12)) +
               " && git -c commit.gpgsign=false commit -q -m 'fix(llm): skip OCR'")
        commit = completion.compact({"name": "Bash", "input": {"command": cmd}})
        self.assertNotIn("H7", self.rules([SVC, commit], ask="yes, add option to skip ocr and use it for enrichment"))
        self.assertTrue(completion.PUSH.search("Bash: git -c http.version=HTTP/1.1 -C /x push origin HEAD"))

    def test_feedback_follows_a_reworded_memory(self):
        live = lambda ids: ["a5bfff07" if i == "4b899107" else i for i in ids]  # noqa: E731
        hits = completion.check([SVC, "Bash: git push"], [SVC, "Bash: git push"], "", "fix", CWD, live)
        self.assertIn("a5bfff07", hits[0]["memories"])
        fb = completion.infer_feedback(["a5bfff07"], [], [SVC, "Bash: curl localhost:3009/v4/chats", "Bash: git push"], live)
        self.assertEqual(fb["followed"], ["a5bfff07"])


class StopGateState(unittest.TestCase):
    def setUp(self):
        import tempfile
        import stop_gate
        self.gate = stop_gate
        self.gate.STATE = tempfile.mkdtemp(prefix="stop-gate-state-")

    def test_brief_rows_map_to_the_live_memory(self):
        rows = [{"id": "4b899107", "status": "superseded", "current": "a5bfff07", "current_status": "active"},
                {"id": "2dd6616d", "status": "rejected", "current": "2dd6616d", "current_status": "rejected"},
                {"id": "97fe2101", "status": "active"}]      # a server from before `current`
        self.assertEqual(self.gate.live_ids(rows), {"4b899107": "a5bfff07", "2dd6616d": None, "97fe2101": "97fe2101"})

    def test_a_rule_is_reported_once_per_human_turn(self):
        h1, h7 = {"rule": "H1", "memories": ["a"]}, {"rule": "H7", "memories": ["b"]}
        self.assertEqual(self.gate.unreported([h1], "s", "turn1"), ([h1], []))
        self.assertEqual(self.gate.unreported([h1, h7], "s", "turn1"), ([h7], ["H1"]))
        self.assertEqual(self.gate.unreported([h1, h7], "s", "turn1"), ([], ["H1", "H7"]))
        self.assertEqual(self.gate.unreported([h1], "s", "turn2"), ([h1], []), "a new human prompt starts over")
        self.assertEqual(self.gate.unreported([h1], "other", "turn1"), ([h1], []))


if __name__ == "__main__":
    unittest.main()
