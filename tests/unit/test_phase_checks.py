"""Phase detection, failure lines and the stop gate's required-step rules (hooks/phases.py, hooks/completion.py).
Runs under /usr/bin/python3 (3.9) too: hooks run there. Cases come from the 2026-09-14 session analysis."""
from __future__ import annotations

import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "hooks"))
os.environ.setdefault("LESSONS_SERVER", "http://127.0.0.1:9")

import completion  # noqa: E402
import phases  # noqa: E402

# the rules as shipped in the example config; a real install reads config/completion-rules.json
completion.configure(completion.load(os.path.join(ROOT, "config", "completion-rules.example.json")))

ALL = lambda ids: list(ids)  # noqa: E731  every source memory active
NONE = lambda ids: []  # noqa: E731
SVC = "Edit: /Users/a/src/acme/monorepo/services/llm/app/src/x.ts"
CWD = "/Users/a/src/acme/monorepo"


class Phases(unittest.TestCase):
    def detect(self, cmd, repo="monorepo"):
        hit = phases.detect("Bash", {"command": cmd}, repo)
        return hit[0] if hit else None

    def test_git_dash_c_push_is_a_push(self):
        # the action-rule regex on `git push` missed this form on 2026-09-14
        self.assertEqual(self.detect("git -C /Users/a/monorepo push origin HEAD"), "push:monorepo")

    def test_order_prefers_the_more_specific_phase(self):
        self.assertEqual(self.detect("git add x && git commit -m y && git push"), "push:monorepo")
        self.assertEqual(self.detect("gh pr create --fill"), "pr-create:monorepo")
        self.assertEqual(self.detect("./tools/deploy.sh api"), "deploy:monorepo")

    def test_reads_and_local_calls_are_not_phases(self):
        for cmd in ("grep -rn push src", "ls -la", "curl -s http://localhost:3009/api/items", "cat README.md"):
            self.assertIsNone(self.detect(cmd), cmd)

    def test_external_calls_and_gcp_are(self):
        self.assertEqual(self.detect("curl -s https://api.example.com/v3/tools", ""), "external-api:?")
        self.assertEqual(self.detect("gcloud logging read 'x'", ""), "gcp:?")

    def test_first_edit_in_a_repo(self):
        self.assertEqual(phases.detect("Edit", {"file_path": "/x/a.ts"}, "monorepo")[0], "edit:monorepo")


class Failures(unittest.TestCase):
    def test_real_failures(self):
        self.assertIsNotNone(phases.failure("Exit code 128\nfatal: repository 'https://github.com/myname/some-tool/' not found"))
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
        self.assertIsNone(phases.failure("Exit code 1\nls: /Users/me/.claude/code-review: No such file or directory",
                                         command="cd ~/.memex/memex && ls ~/.claude/code-review"))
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
        # fixes pushed to a PR with only unit tests
        turn = [SVC, "Bash: pnpm test", "Bash: git -C /x/monorepo push"]
        self.assertIn("H1", self.rules(turn))
        self.assertNotIn("H1", self.rules([SVC, "Bash: curl -s http://localhost:3009/api/items", "Bash: git push"]))
        self.assertNotIn("H1", self.rules([SVC, "Bash: ./scripts/smoke_test.sh", "Bash: git push"]),
                         "the config's live_call adds a project's own way of calling the running service")

    def test_pushed_without_greptile_retrigger_but_not_when_retriggered(self):
        self.assertIn("H2", self.rules(["Bash: git push"]))
        self.assertNotIn("H2", self.rules(["Bash: git push", "Bash: gh pr comment 102 --body '@greptileai re-review'"]))

    def test_pr_opened_and_not_watched(self):
        # "Reported." after opening a PR
        self.assertIn("H3", self.rules(["Bash: gh pr create --fill"]))
        self.assertNotIn("H3", self.rules(["Bash: gh pr create --fill", 'Monitor: {"description": "PR checks"}']))

    def test_asking_before_read_only_gcp(self):
        # "... gcloud logging read ... OK to run it?"
        report = "The script runs `gcloud logging read` 40 times. OK to run it? Then all 151."
        self.assertEqual(self.rules([], report=report, ask="continue"), ["H5"])

    def test_uncommitted_service_edits_unless_the_report_says_why(self):
        # implemented, left staged
        self.assertIn("H7", self.rules([SVC], ask="implement the ticket"))
        self.assertNotIn("H7", self.rules([SVC], ask="implement the ticket", report="Left uncommitted until you review."))

    def test_finished_implementation_with_no_pr(self):
        # 2026-09-15: "fix it", code and tests, then "say the word and I'll open the PR"
        report = "Full suite green. Still outstanding: no PR. Say the word and I'll open the PR."
        self.assertIn("H9", self.rules([SVC, "Bash: pnpm test"], report=report, ask="fix it"))
        self.assertIn("H9", self.rules(["Bash: git commit -m fix"], report=report, ask="continue",
                                       session=[SVC], asks=["fix it", "continue"]), "the implementation ask came earlier")
        self.assertNotIn("H9", self.rules([SVC, "Bash: git push", "Bash: gh pr create --fill"], ask="fix it"))
        self.assertNotIn("H9", self.rules([SVC], ask="fix it but no PR yet, I want to look first"))
        self.assertNotIn("H9", self.rules(["Bash: grep -rn x src"], ask="what does x do", session=[SVC],
                                          asks=["fix it", "what does x do"]), "a later question turn touches nothing")
        self.assertNotIn("H9", self.rules(["Edit: /Users/a/Projects/myapp/services/api/x.ts"], ask="fix it",
                                          cwd="/Users/a/Projects/myapp"), "only the monorepo repo has this flow")

    def test_greptile_pending_at_stop_is_no_longer_a_rule(self):
        """H8 retired 2026-09-18: it could only fire on a turn that HAD re-triggered Greptile and said so, i.e. on the
        sessions doing the right thing (10 of 16 shadow blocks on 09-17; 41 of 48 judged wrong in the 16-day replay)."""
        turn = ["Bash: gh pr comment 103 --body '@greptileai'"]
        self.assertNotIn("H8", self.rules(turn, report="Re-triggered; I'll wait past the comment lag."))

    def test_rules_need_their_memory(self):
        self.assertEqual(self.rules([SVC, "Bash: git push", "Bash: gh pr create"], active=NONE), [])

    def test_outside_platform_most_rules_stay_quiet(self):
        turn = ["Edit: /Users/a/Projects/myapp/app/x.ts", "Bash: git push"]
        self.assertEqual(self.rules(turn, cwd="/Users/a/Projects/myapp"), [])

    def test_feedback_is_inferred_from_the_rules(self):
        hits = completion.check([SVC, "Bash: git push"], [SVC, "Bash: git push"], "", "fix", CWD, ALL)
        fb = completion.infer_feedback(["aaaa0001", "aaaa0005", "aaaa0004"], hits, [SVC, "Bash: git push"])
        self.assertIn("aaaa0001", fb["missed"])
        self.assertIn("aaaa0005", fb["unknown"])

    def test_a_commit_after_a_long_add_list_counts_as_committed(self):
        # 2026-09-14: H7 fired though the command ended in `git -c commit.gpgsign=false commit`
        cmd = ("cd /x/monorepo && P=services/llm/app/src/modules && git add " + " ".join(f"$P/content/service/file-{i}.ts" for i in range(12)) +
               " && git -c commit.gpgsign=false commit -q -m 'fix(llm): skip OCR'")
        commit = completion.compact({"name": "Bash", "input": {"command": cmd}})
        self.assertNotIn("H7", self.rules([SVC, commit], ask="yes, add option to skip ocr and use it for enrichment"))
        self.assertTrue(completion.PUSH.search("Bash: git -c http.version=HTTP/1.1 -C /x push origin HEAD"))

    def test_feedback_follows_a_reworded_memory(self):
        live = lambda ids: ["bbbb0001" if i == "aaaa0001" else i for i in ids]  # noqa: E731
        hits = completion.check([SVC, "Bash: git push"], [SVC, "Bash: git push"], "", "fix", CWD, live)
        self.assertIn("bbbb0001", hits[0]["memories"])
        fb = completion.infer_feedback(["bbbb0001"], [], [SVC, "Bash: curl localhost:3009/api/items", "Bash: git push"], live)
        self.assertEqual(fb["followed"], ["bbbb0001"])


class StopGateState(unittest.TestCase):
    def setUp(self):
        import tempfile
        import stop_gate
        self.gate = stop_gate
        self.gate.STATE = tempfile.mkdtemp(prefix="stop-gate-state-")

    def test_brief_rows_map_to_the_live_memory(self):
        rows = [{"id": "aaaa0001", "status": "superseded", "current": "bbbb0001", "current_status": "active"},
                {"id": "aaaa0006", "status": "rejected", "current": "aaaa0006", "current_status": "rejected"},
                {"id": "aaaa0005", "status": "active"}]      # a server from before `current`
        self.assertEqual(self.gate.live_ids(rows), {"aaaa0001": "bbbb0001", "aaaa0006": None, "aaaa0005": "aaaa0005"})

    def test_a_rule_is_reported_once_per_human_turn(self):
        h1, h7 = {"rule": "H1", "memories": ["a"]}, {"rule": "H7", "memories": ["b"]}
        self.assertEqual(self.gate.unreported([h1], "s", "turn1"), ([h1], []))
        self.assertEqual(self.gate.unreported([h1, h7], "s", "turn1"), ([h7], ["H1"]))
        self.assertEqual(self.gate.unreported([h1, h7], "s", "turn1"), ([], ["H1", "H7"]))
        self.assertEqual(self.gate.unreported([h1], "s", "turn2"), ([h1], []), "a new human prompt starts over")
        self.assertEqual(self.gate.unreported([h1], "other", "turn1"), ([h1], []))


if __name__ == "__main__":
    unittest.main()


class PhaseRecallCap(unittest.TestCase):
    """Once a session reaches the phase cap, later tool calls must not keep spawning child processes.

    Before 2026-09-19 the cap branch recorded nothing, so main()'s dedupe never matched and every later
    Edit/Write/Bash call spawned a detached python process that could only log another skipped_cap line
    (25 of the 63 phase_recall runs on 2026-09-18 were exactly that)."""

    def setUp(self):
        import json as _json
        import tempfile
        self.tmp = tempfile.mkdtemp(prefix="phase-cap-")
        self.logs = tempfile.mkdtemp(prefix="phase-cap-logs-")
        os.environ["LESSONS_HOOK_STATE_DIR"] = self.tmp
        os.environ["LESSONS_HOOK_LOG_DIR"] = self.logs
        for m in ("phase_recall", "hooklog"):
            sys.modules.pop(m, None)
        import phase_recall
        self.pr = phase_recall
        self._json = _json
        self.sess = "cap-test-session"
        self.payload = {"session_id": self.sess, "cwd": ROOT, "tool_name": "Edit",
                        "tool_input": {"file_path": os.path.join(ROOT, "hooks", "x.py")},
                        "transcript_path": os.path.join(self.tmp, "no-such-transcript.jsonl")}

    def tearDown(self):
        for k in ("LESSONS_HOOK_STATE_DIR", "LESSONS_HOOK_LOG_DIR"):
            os.environ.pop(k, None)
        for m in ("phase_recall", "hooklog"):
            sys.modules.pop(m, None)

    def logged(self, decision):
        path = os.path.join(self.logs, "hooks.jsonl")
        if not os.path.exists(path):
            return []
        out = []
        for line in open(path):
            line = line.strip()
            if not line:
                continue
            try:
                r = self._json.loads(line)
            except ValueError:
                continue
            if r.get("decision") == decision:
                out.append(r)
        return out

    def run_main(self, io):
        """Run main() for a "pre" event and return the phase_recall child spawns it made.

        subprocess is a shared module, and hooklog's account lookup shells out too, so count only the
        children whose argv points at phase_recall itself."""
        spawned = []
        real_popen = self.pr.subprocess.Popen

        def fake(*a, **k):
            argv = a[0] if a else k.get("args") or []
            if any("phase_recall" in str(x) for x in argv):
                spawned.append(argv)
                return real_popen(["true"], stdin=subprocess.PIPE)
            return real_popen(*a, **k)

        real_argv, real_stdin = sys.argv, sys.stdin
        self.pr.subprocess.Popen = fake
        try:
            sys.argv = ["phase_recall.py", "pre"]
            sys.stdin = io.StringIO(self._json.dumps(self.payload))
            self.assertEqual(self.pr.main(), 0)
        finally:
            self.pr.subprocess.Popen = real_popen
            sys.argv, sys.stdin = real_argv, real_stdin
        return spawned

    def fill_to_cap(self):
        self.pr.save_state(self.sess, {"phases": [f"edit:filler{i}" for i in range(self.pr.MAX_PHASES)],
                                       "failures": [], "shown": [], "start_ids": [], "calls": 0, "capped": []})

    def test_cap_is_logged_once_and_recorded(self):
        self.fill_to_cap()
        self.assertEqual(self.pr.work("pre", self.payload), "")
        self.assertIn("phase", self.pr.load_state(self.sess).get("capped", []))
        self.assertEqual(len(self.logged("skipped_cap")), 1)
        # a second capped call adds neither a log line nor state churn
        self.assertEqual(self.pr.work("pre", self.payload), "")
        self.assertEqual(len(self.logged("skipped_cap")), 1)

    def test_main_spawns_no_child_once_capped(self):
        import io
        self.fill_to_cap()
        st = self.pr.load_state(self.sess)
        st["capped"] = ["phase"]
        self.pr.save_state(self.sess, st)
        spawned = self.run_main(io)
        self.assertEqual(spawned, [], "capped session still spawned a phase_recall child")

    def test_an_uncapped_session_still_spawns(self):
        import io
        self.pr.save_state(self.sess, {"phases": [], "failures": [], "shown": [], "start_ids": [], "calls": 0,
                                       "capped": []})
        spawned = self.run_main(io)
        self.assertEqual(len(spawned), 1, "an uncapped phase must still be looked up")

    def test_state_without_capped_key_still_works(self):
        # states written before this change have no "capped" key
        self.pr.save_state(self.sess, {"phases": [f"edit:f{i}" for i in range(self.pr.MAX_PHASES)],
                                       "failures": [], "shown": [], "start_ids": [], "calls": 0})
        self.assertEqual(self.pr.work("pre", self.payload), "")
        self.assertIn("phase", self.pr.load_state(self.sess).get("capped", []))
