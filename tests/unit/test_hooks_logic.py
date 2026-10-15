"""Unit tests for the hooks' decision logic. Run under /usr/bin/python3 (3.9) as well: that is what hooks run on.

Most cases here are regressions from real sessions: the guard reading `>` inside a heredoc as a redirect, a
shell-local $SP joined onto the wrong checkout, backticks guessed into a path, the check-in asking mid-task.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HOOKS = os.path.join(ROOT, "hooks")
sys.path.insert(0, HOOKS)
os.environ.setdefault("LESSONS_SERVER", "http://127.0.0.1:9")      # nothing listens: hooks must fail open
# Every hook this file runs is a subprocess that logs through hooklog. Without this it writes into the LIVE
# logs/hooks.jsonl, and the daily review reads those rows as real sessions (2026-09-11: 75 of 88 recorded
# stop_check blocks were this file's TSTUNIT-SC01/SC02 fixtures).
os.environ.setdefault("LESSONS_HOOK_LOG_DIR", tempfile.mkdtemp(prefix="lessons-test-logs-"))

import account  # noqa: E402
import path_guard  # noqa: E402
import stop_feedback  # noqa: E402
import user_prompt  # noqa: E402

CWD = "/Users/x/work/platform"


def ops(cmd, cwd=CWD):
    return [(p, op) for p, op, _ in path_guard.bash_targets(cmd, cwd)]


class PathGuardTargets(unittest.TestCase):
    def test_plain_redirect_resolves_against_cwd(self):
        self.assertEqual(ops("echo hi > out/a.txt"), [(CWD + "/out/a.txt", "edit")])

    def test_heredoc_body_is_not_parsed(self):
        cmd = "cat > /tmp/x/script.sh <<'SH'\necho 'a > b' > /etc/passwd\ngit checkout main\nSH"
        self.assertEqual(ops(cmd), [("/tmp/x/script.sh", "edit")])

    def test_quoted_gt_is_not_a_redirect(self):
        self.assertEqual(ops("grep -n 'a > b' file.txt"), [])

    def test_shell_local_variable_is_expanded(self):
        # 2026-09-10: `SP=... cat > $SP/f` was joined onto the platform checkout and raised a false drift stop
        self.assertEqual(ops("SP=/tmp/scratch cat > $SP/etsy-probe.sh <<'SH'\nx\nSH"), [("/tmp/scratch/etsy-probe.sh", "edit")])
        self.assertEqual(ops("OUT=/x/repo/out; echo hi > $OUT/a.txt"), [("/x/repo/out/a.txt", "edit")])

    def test_unresolvable_paths_are_skipped_not_guessed(self):
        self.assertEqual(ops("echo hi > $UNSET_THING_XYZ/a.txt"), [])
        self.assertEqual(ops("echo hi > `mktemp`"), [])

    def test_git_operations(self):
        self.assertEqual(ops("git checkout main"), [(CWD, "branch")])
        self.assertEqual(ops("git add -A"), [(CWD, "stage_all")])
        self.assertEqual(ops("git commit -am wip"), [(CWD, "stage_all")])
        self.assertEqual([op for _, op in ops("git add services/a.ts")], ["index"])

    def test_cd_changes_the_base(self):
        self.assertEqual(ops('cd "/tmp/other" && git add -A'), [("/tmp/other", "stage_all")])

    def test_read_only_commands_have_no_targets(self):
        for cmd in ("ls -la", "git status", "git log --oneline -3", "cat a.txt | grep x"):
            self.assertEqual(ops(cmd), [], cmd)

    def test_repo_of_survives_a_folder_without_git(self):
        # 2026-09-10: a misplaced edit made repo_of crash on repos with no remote; the guard is live everywhere
        root, remote, branch = path_guard.repo_of(tempfile.mkdtemp())
        self.assertIsInstance((root, remote, branch), tuple)


class StopFeedbackFinished(unittest.TestCase):
    def test_finished_turns(self):
        for t in ("Fixed it and committed as abc123; all tests pass.", "Deployed to dev; PR #8548 is green."):
            self.assertTrue(stop_feedback.finished(t), t)

    def test_unfinished_turns(self):
        for t in ("I changed the handler. Should I also update the tests?",
                  "Build is running in the background; I will report when it finishes.",
                  "Here is how the selector works: it reads the whole index.",
                  "Everything green except the Greptile re-run in flight. Still need your prod userId."):
            self.assertFalse(stop_feedback.finished(t), t)

    def test_scan_counts_only_human_prompts(self):
        tr = os.path.join(tempfile.mkdtemp(), "t.jsonl")
        rows = [{"type": "user", "message": {"content": "do the thing"}},
                {"type": "user", "message": {"content": "<task-notification>x</task-notification>"}},
                {"type": "user", "message": {"content": "Stop hook feedback: check in"}},
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "name": "mcp__lessons__lesson_feedback", "input": {"id": "3a9565e7-xx"}},
                    {"type": "text", "text": "Done."}]}}]
        with open(tr, "w") as fh:
            fh.write("\n".join(json.dumps(r) for r in rows))
        self.assertEqual(stop_feedback.scan(tr), (1, {"3a9565e7"}, "Done."))


class UserPrompt(unittest.TestCase):
    def test_machine_turns_are_recognised(self):
        for t in ("<task-notification>x", "  <ci-monitor-event>", "<scheduled-task>"):
            self.assertTrue(user_prompt.MACHINE.match(t), t)
        self.assertFalse(user_prompt.MACHINE.match("push it"))

    def test_drop_seen_works_per_section(self):
        # 2026-09-10: deduping one item deleted the next section's heading with it
        seen = os.path.join(tempfile.mkdtemp(), "seen")
        block = ("## From memory, before you act\n\n- [aaaa1111-0000] (lesson) one\n\n- [bbbb2222-0000] (lesson) two\n\n"
                 "## Your prompt names repo:x\n\nrecord with scope repo:x")
        first = user_prompt.drop_seen(block, seen)
        self.assertIn("aaaa1111", first)
        self.assertEqual(user_prompt.drop_seen(block, seen), "", "nothing new: guidance alone is not worth interrupting for")
        newer = block.replace("- [bbbb2222-0000] (lesson) two", "- [cccc3333-0000] (lesson) three")
        out = user_prompt.drop_seen(newer, seen)
        self.assertNotIn("aaaa1111", out, "seen items are removed")
        self.assertRegex(out, r"## From memory, before you act\s+- \[cccc3333", "the heading stays with its remaining item")
        self.assertIn("## Your prompt names repo:x", out, "guidance goes along when there is something new")

    def test_compaction_clears_what_the_session_was_shown(self):
        """Compaction drops the delivered memories out of context, but the seen file kept claiming they were shown, so
        for the rest of that session they could never be sent again: exactly the long sessions Artem corrects twice."""
        state = tempfile.mkdtemp()
        os.environ["LESSONS_HOOK_STATE_DIR"] = state
        try:
            path = user_prompt.seen_path("session-A")
            block = "## From memory, before you act\n\n- [aaaa1111-0000] (lesson) one"
            self.assertIn("aaaa1111", user_prompt.drop_seen(block, path))
            self.assertEqual(user_prompt.drop_seen(block, path), "", "second time it is suppressed")
            os.remove(path)                                  # what session_start does on source=compact
            self.assertIn("aaaa1111", user_prompt.drop_seen(block, user_prompt.seen_path("session-A")),
                          "after a compaction the rule can reach the model again")
        finally:
            os.environ.pop("LESSONS_HOOK_STATE_DIR", None)


class Account(unittest.TestCase):
    def test_detect_reads_names_not_values_and_compares_accounts(self):
        home = tempfile.mkdtemp()
        work = os.path.join(home, ".claude-work")
        os.makedirs(work)
        json.dump({"oauthAccount": {"emailAddress": "me@personal.com"},
                   "mcpServers": {"sentry": {"env": {"TOKEN": "secret-value"}}},
                   "projects": {"/p/platform": {"mcpServers": {"growthbook": {}}}}}, open(os.path.join(home, ".claude.json"), "w"))
        json.dump({"oauthAccount": {"emailAddress": "me@work.com"}, "mcpServers": {"lessons": {}}},
                  open(os.path.join(work, ".claude.json"), "w"))
        old_home, old_env = account.HOME, os.environ.get("CLAUDE_CONFIG_DIR")
        try:
            account.HOME = home
            os.environ["CLAUDE_CONFIG_DIR"] = work
            a = account.detect("/p/platform")
            self.assertEqual((a["email"], a["servers"]), ("me@work.com", ["lessons"]))
            self.assertEqual(a["others"][0]["only_there"], ["growthbook", "sentry"])
            text = account.render(a)
            self.assertIn("Only in the other account (me@personal.com", text)
            self.assertNotIn("secret-value", json.dumps(a) + text)
        finally:
            account.HOME = old_home
            if old_env is None:
                os.environ.pop("CLAUDE_CONFIG_DIR", None)
            else:
                os.environ["CLAUDE_CONFIG_DIR"] = old_env


class StopCheck(unittest.TestCase):
    """stop_check.py does its work at import, so it is run as the hook runs: a subprocess reading stdin."""

    def run_hook(self, last_text, mutated=True, payload_text=None):
        tr = os.path.join(tempfile.mkdtemp(), "t.jsonl")
        content = ([{"type": "tool_use", "name": "Edit", "input": {}}] if mutated else []) + [{"type": "text", "text": last_text}]
        with open(tr, "w") as fh:
            fh.write(json.dumps({"type": "assistant", "message": {"content": content}}))
        payload = {"session_id": "TSTUNIT-SC01", "transcript_path": tr}
        if payload_text is not None:
            payload["last_assistant_message"] = payload_text
        p = subprocess.run([sys.executable, os.path.join(HOOKS, "stop_check.py")], capture_output=True, text=True,
                           input=json.dumps(payload), timeout=10, env=dict(os.environ))
        return json.loads(p.stdout).get("decision") if p.stdout.strip() else None

    def test_the_hook_log_goes_to_a_throwaway_dir_not_the_live_one(self):
        # 2026-09-11: this class's fixtures wrote 75 rows into the live logs/hooks.jsonl and the daily review
        # counted them as real stop_check blocks (88 recorded, 13 from actual sessions).
        # Look for this test's own session id in what the live log gained, not at its size: live sessions keep writing
        # to it while the suite runs (2026-09-16: a background suite failed here on a session's own tool calls).
        live = os.path.join(ROOT, "logs", "hooks.jsonl")
        before = os.path.getsize(live) if os.path.exists(live) else 0
        self.run_hook("All done, the fix is complete.")
        added = ""
        if os.path.exists(live):
            with open(live, errors="ignore") as fh:
                fh.seek(before)
                added = fh.read()
        self.assertNotIn("TSTUNIT-SC01", added, "the test hook wrote into the live hook log")
        rows = os.path.join(os.environ["LESSONS_HOOK_LOG_DIR"], "hooks.jsonl")
        self.assertTrue(os.path.exists(rows), "the hook logged nowhere at all")
        self.assertIn("TSTUNIT-SC01", open(rows).read())

    def test_claim_without_evidence_is_blocked(self):
        self.assertEqual(self.run_hook("All done, the fix is complete."), "block")

    def test_claim_with_evidence_passes(self):
        self.assertIsNone(self.run_hook("Done. I ran the tests against the real API: 12 tests passed."))

    def test_the_final_reply_comes_from_the_payload_not_the_lagging_transcript(self):
        # 2026-09-10: the transcript still held the previous report, so the hook judged the wrong message
        self.assertIsNone(self.run_hook("All done, the fix is complete.", payload_text="Here is how it works: it reads the index."))
        self.assertEqual(self.run_hook("Explaining the design.", payload_text="All done, the fix is complete."), "block")

    def run_turns(self, rows, payload_text):
        tr = os.path.join(tempfile.mkdtemp(), "t.jsonl")
        with open(tr, "w") as fh:
            fh.write("\n".join(json.dumps(r) for r in rows))
        p = subprocess.run([sys.executable, os.path.join(HOOKS, "stop_check.py")], capture_output=True, text=True, timeout=10,
                           env=dict(os.environ),
                           input=json.dumps({"session_id": "TSTUNIT-SC02", "transcript_path": tr, "cwd": "/tmp",
                                             "last_assistant_message": payload_text}))
        return json.loads(p.stdout).get("decision") if p.stdout.strip() else None

    @staticmethod
    def tool(name, **inp):
        return {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": name, "input": inp}]}}

    HUMAN = {"type": "user", "message": {"content": "next task please"}}

    def test_read_only_commands_are_not_changes(self):
        # 2026-09-11: an investigation of prod logs was blocked three times for "claiming done"
        rows = [self.HUMAN, self.tool("Bash", command="gcloud logging read 'x' --limit 50"), self.tool("Bash", command="grep -rn foo src")]
        self.assertIsNone(self.run_turns(rows, "It's done: the assistant was right."))

    def test_a_ticket_status_is_not_a_claim(self):
        rows = [self.HUMAN, self.tool("Edit", file_path="/tmp/x/a.ts")]
        self.assertIsNone(self.run_turns(rows, "| PLA-11900 | display labels | (Done) |\nNothing else changed."))

    def test_an_edit_in_an_earlier_turn_does_not_count(self):
        rows = [self.tool("Edit", file_path="/tmp/x/a.ts"), self.HUMAN, self.tool("Bash", command="git status")]
        self.assertIsNone(self.run_turns(rows, "All done."))

    def test_a_bash_write_this_turn_with_a_bare_claim_is_blocked(self):
        rows = [self.HUMAN, self.tool("Bash", command="echo fix > /Users/x/proj/a.txt")]
        self.assertEqual(self.run_turns(rows, "I fixed it."), "block")

    def test_no_change_no_check(self):
        self.assertIsNone(self.run_hook("All done.", mutated=False))


class HandoffNoSave(unittest.TestCase):
    """write_handoff.py skips a session whose user said not to keep it (2026-10-07: a chat that said "don't save this
    chat to memory" was stored as an auto handoff note anyway)."""

    def test_pattern(self):
        from patterns import no_save_requested
        for t in ("don't save this chat to memory", "do not record this in memory", "dont remember this conversation",
                  "Don't save it", "off the record, we tried X", "never write to memory about it"):
            self.assertTrue(no_save_requested(t), t)
        for t in ("don't save the file yet", "did it save this to memory", "save this to memory",
                  "we don't save memories when the selector is down", "remember this for tomorrow"):
            self.assertFalse(no_save_requested(t), t)

    def run_hook(self, prompts):
        tr = os.path.join(tempfile.mkdtemp(), "t.jsonl")
        with open(tr, "w") as fh:
            for p in prompts:
                fh.write(json.dumps({"type": "user", "message": {"content": p}}) + "\n")
        sess = "TSTHO" + uuid.uuid4().hex[:7]          # hooklog keeps the first 12 characters of a session id
        subprocess.run([sys.executable, os.path.join(HOOKS, "write_handoff.py")], capture_output=True, text=True,
                       input=json.dumps({"session_id": sess, "transcript_path": tr, "cwd": "/tmp", "trigger": "auto"}),
                       timeout=20, env=dict(os.environ))
        rows = os.path.join(os.environ["LESSONS_HOOK_LOG_DIR"], "hooks.jsonl")
        mine = [json.loads(l) for l in open(rows) if sess in l and '"write_handoff"' in l]
        return mine[-1].get("decision") if mine else None

    def test_no_save_session_writes_nothing(self):
        prompts = [f"step {i}: fix the build" for i in range(6)]
        self.assertEqual(self.run_hook(prompts[:3] + ["don't save this chat to memory"] + prompts[3:]), "skipped_no_save")
        # the same session without the request gets as far as the write (which fails: nothing listens on :9)
        self.assertEqual(self.run_hook(prompts), "write_failed")


class ActionRuleMatching(unittest.TestCase):
    def test_git_dash_c_push_matches_a_push_rule(self):
        import action_rules
        rule = {"on": [r"bash:\bgit\s+push\b"]}
        self.assertTrue(action_rules.matches(rule, "Bash", {"command": "git -C /Users/a/platform push origin HEAD"}))
        self.assertFalse(action_rules.matches(rule, "Bash", {"command": "git -C /Users/a/platform status"}))

    def test_cmd_rules_fire_on_commands_run_not_on_text_carried(self):
        # 2026-10-08: two heredocs writing JSON logs were stopped by the branch-switch rule because the text said
        # "git checkout"; and its own trigger excludes `git checkout <rev> -- <path>` restores.
        import action_rules
        rule = {"on": [r"cmd:\bgit\s+(checkout|switch)\b(?!.*\s--(\s|$))"]}
        fires = ["git checkout -b x", "git switch main", "cd repo && git checkout main", "git -C /p checkout main",
                 "echo start; git checkout main", "FOO=1 git switch dev"]
        quiet = ["cat > f.json <<'EOF'\n{\"note\": \"git checkout main\"}\nEOF", "echo \"git checkout main\"",
                 "python3 -c 'print(\"git switch x\")'", "git commit -m \"undo git checkout of x\"",
                 "git checkout HEAD~1 -- src/a.ts", "git checkout -- a.ts", "ls # git checkout main",
                 "python3 - <<EOF\nimport os\nos.system('git checkout x')\nEOF\ngit status"]
        for c in fires:
            self.assertTrue(action_rules.matches(rule, "Bash", {"command": c}), c)
        for c in quiet:
            self.assertFalse(action_rules.matches(rule, "Bash", {"command": c}), c)
        # bash: rules still read quoted text, which content rules need (SQL inside a bq or psql string)
        self.assertTrue(action_rules.matches({"on": ["bash:EXTERNAL_QUERY"]}, "Bash",
                                             {"command": 'bq query "select * from EXTERNAL_QUERY(1)"'}))


class WorkRoot(unittest.TestCase):
    """Notes are filed under the project the session's files are in, not the folder the terminal opened in
    (2026-10-08: a session opened in mobile-app filed eight memex and timesheet handoffs under repo:mobile-app)."""

    def test_the_most_touched_repo_wins_and_untouched_falls_back(self):
        import collections
        from scopes import dirs_in, work_roots
        msg = [{"type": "tool_use", "name": "Edit", "input": {"file_path": os.path.join(ROOT, "hooks", "scopes.py")}},
               {"type": "tool_use", "name": "Bash", "input": {"command": f"cd {ROOT}/tools && ls"}},
               {"type": "tool_use", "name": "Read", "input": {"file_path": "/nonexistent/x/y.py"}}]
        touched = collections.Counter(dirs_in(msg))
        self.assertEqual(work_roots(touched)[0], subprocess.run(["git", "-C", ROOT, "rev-parse", "--show-toplevel"],
                                                                capture_output=True, text=True).stdout.strip())
        self.assertEqual(work_roots(collections.Counter()), [], "nothing touched: the caller falls back to cwd")


class KnownIds(unittest.TestCase):
    """The ids a session already has, read from its transcript, so the server asks for a picker only when a prompt
    could bring something new (2026-10-13)."""

    def test_ids_from_hook_output_lessons_get_and_picker_hand_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            tp, seen = os.path.join(tmp, "t.jsonl"), os.path.join(tmp, "seen")
            rows = [{"type": "attachment", "content": "- [0fca828f-909b-44c0-85a4-4396a02543cb] (preference, global)"},
                    {"type": "user", "message": {"content": [{"type": "tool_result", "content":
                        "[Subagent hand-back]\n  INDEX: 477 memories\n  38d9f136: Covers hooks.\n  a46bdc74: model."}]}}]
            with open(tp, "w") as fh:
                fh.write("\n".join(json.dumps(r) for r in rows) + "\n")
            self.assertEqual(user_prompt.known_ids(tp, seen), ["0fca828f", "38d9f136", "a46bdc74"])
            with open(tp, "a") as fh:
                fh.write(json.dumps({"type": "user", "message": {"content": "[11112222-3333-4444-5555-666677778888]"}}) + "\n")
            self.assertIn("11112222", user_prompt.known_ids(tp, seen), "later reads pick up only the new part")
            self.assertIn("0fca828f", user_prompt.known_ids(tp, seen), "and keep what was read before")


class SelectorSectionSurvivesBudget(unittest.TestCase):
    def test_memory_items_make_room_for_the_picker_section(self):
        items = "\n".join(f"- [{i:08x}-0000-0000-0000-000000000000] (finding, repo:x)\n  WHEN: w\n  FOUND: " + "x" * 900
                          for i in range(8))
        block = "## From memory, before you act\n\n" + items + "\n\n## Memory selector is down: spawn the memory picker before you act\n\nspawn it"
        out = user_prompt.fit_keeping_selector(block)
        self.assertIn("spawn the memory picker", out)
        self.assertLessEqual(len(out.encode()), 7200)


class Domain(unittest.TestCase):
    """The session's memory domain comes from its account or its project's org (2026-10-15)."""

    def test_by_account_or_org(self):
        import scopes
        cfg = {"domains": {"truthsystems": {"orgs": ["org:truthsystems"], "accounts": ["@truthsystems.ai"]}}}
        with mock.patch.object(scopes, "_config", return_value=cfg), \
                mock.patch.object(scopes, "org_for", side_effect=lambda p: "org:truthsystems" if "TruthSystems" in p else "org:side-projects"):
            self.assertEqual(scopes.domain_for("/x/persona", "artem.shtepenko@truthsystems.ai"), "truthsystems")
            self.assertEqual(scopes.domain_for("/x/TruthSystems/charter", "me@proton.me"), "truthsystems")
            self.assertEqual(scopes.domain_for("/x/persona", "me@proton.me"), "")


class OrgScope(unittest.TestCase):
    """TruthSystems work gets its own org (2026-10-12: charter sessions were filed under org:side-projects)."""

    def test_truthsystems_by_remote_and_by_path(self):
        import scopes
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "charter")
            os.makedirs(repo)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "remote", "add", "origin", "git@github-truthsystems:TruthSystems/charter.git"],
                           cwd=repo, check=True)
            self.assertEqual(scopes.detect(repo), ("repo:charter", "org:truthsystems"))
            plain = os.path.join(tmp, "Projects", "TruthSystems", "notes")
            os.makedirs(plain)
            self.assertEqual(scopes.detect(plain), ("dir:notes", "org:truthsystems"))


class ResourceWait(unittest.TestCase):
    """Commands that need a shared resource wait while another session holds it (2026-09-15: two sessions ran the test
    suite at once and broke each other's runs)."""

    CFG = {"resources": {"lan-llm": {"commands": [r"eval/run_eval\.py"]},
                         "test-server": {"commands": [r"unittest[^|;&]*tests[./](integration|unit)", "(unclosed"]}}}

    def test_matching_commands_need_the_resource(self):
        self.assertEqual(path_guard.resources_needed("python3 eval/run_eval.py --model m", self.CFG), ["lan-llm"])
        self.assertEqual(path_guard.resources_needed("python3 -m unittest tests.unit.test_selector", self.CFG),
                         ["test-server"])
        self.assertEqual(path_guard.resources_needed("ls tests/unit", self.CFG), [], "a bad pattern is skipped")

    def test_a_command_already_queueing_for_it_passes(self):
        cmd = "python3 tools/resource.py run lan-llm --session s --purpose eval -- python3 eval/run_eval.py"
        self.assertEqual(path_guard.resources_needed(cmd, self.CFG), [])

    def test_only_other_sessions_count_as_holders(self):
        row = {"holders": [{"session": "cc1cc43b-3f9"}, {"session": "95c2c85f"}]}
        self.assertEqual(path_guard.held_by_others(row, "cc1cc43b-3f9b-4bb9-b28f"), [{"session": "95c2c85f"}])
        self.assertEqual(path_guard.held_by_others({"holders": []}, "x"), [])

    def test_no_server_allows_the_call(self):
        self.assertIsNone(path_guard.resource_wait("s", "python3 eval/run_eval.py"))


if __name__ == "__main__":
    unittest.main()
