"""Memories delivered at their action by the path guard (hooks/action_rules.py). Runs the guard as a hook runs:
a subprocess under /usr/bin/python3, with a prepared rule cache and no server (it must fail open)."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HOOKS = os.path.join(ROOT, "hooks")
sys.path.insert(0, HOOKS)
import action_rules  # noqa: E402

PUSH = {"id": "aaaa1111-push", "kind": "lesson", "scope": "global", "on": [r"bash:\bgit push\b"], "on_mode": "before",
        "text": "- [aaaa1111-push] (lesson) WHEN: About to push. DO: run the checks first."}
GCLOUD = {"id": "bbbb2222-gcl", "kind": "fact", "scope": "global", "on": [r"bash:(^|[\s;&|(])gcloud\s"], "on_mode": "after",
          "text": "- [bbbb2222-gcl] (fact) WHEN: Reading logs. FACT: use the log-scope project."}
PLAT = {"id": "cccc3333-plat", "kind": "reference", "scope": "repo:platform", "on": ["edit:repo:platform"], "on_mode": "before",
        "text": "- [cccc3333-plat] (reference) WHEN: First platform edit. REF: load ship-platform-feature."}


class Guard(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.mkdtemp(prefix="lessons-actions-")
        with open(os.path.join(self.state, "action-rules.json"), "w") as fh:
            json.dump([PUSH, GCLOUD, PLAT], fh)
        self.sess = "TSTACT-" + os.urandom(3).hex()

    def run_guard(self, tool, **inp):
        env = dict(os.environ, LESSONS_HOOK_STATE_DIR=self.state, LESSONS_SERVER="http://127.0.0.1:9",
                   LESSONS_HOOK_LOG_DIR=self.state)
        p = subprocess.run(["/usr/bin/python3", os.path.join(HOOKS, "path_guard.py")], env=env, capture_output=True,
                           text=True, timeout=20, input=json.dumps({"session_id": self.sess, "cwd": "/tmp",
                                                                      "tool_name": tool, "tool_input": inp}))
        ctx = json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"] if p.stdout.strip() else ""
        return p.returncode, p.stderr, ctx

    def test_a_before_rule_stops_once_then_lets_the_retry_through(self):
        code, err, _ = self.run_guard("Bash", command="git push -u origin feat/x")
        self.assertEqual(code, 2)
        self.assertIn("run the checks first", err)
        self.assertIn("run the same call again", err)
        self.assertEqual(self.run_guard("Bash", command="git push -u origin feat/x")[0], 0, "once per session")

    def test_an_after_rule_rides_along_with_a_read_only_command(self):
        code, err, ctx = self.run_guard("Bash", command="gcloud logging read 'x' --limit 5")
        self.assertEqual(code, 0)
        self.assertIn("use the log-scope project", ctx)
        self.assertEqual(self.run_guard("Bash", command="gcloud logging read 'y'")[2], "", "delivered once")

    def test_a_rule_the_prompt_hook_already_delivered_is_not_repeated(self):
        seen = os.path.join(self.state, "seen", hashlib.sha1(self.sess.encode()).hexdigest()[:16])
        os.makedirs(os.path.dirname(seen), exist_ok=True)
        with open(seen, "w") as fh:
            fh.write("aaaa1111-push\n")
        self.assertEqual(self.run_guard("Bash", command="git push")[0], 0)

    def test_first_edit_in_a_repo(self):
        # one base dir for both repos, removed as a whole: the second repo used to get its own mkdtemp that nothing
        # removed, and 48 empty tmp*/mobile folders piled up in the home directory (2026-09-14)
        import shutil
        base = tempfile.mkdtemp(prefix="lessons-guard-test-", dir=os.path.expanduser("~"))   # not /tmp: the guard skips it
        self.addCleanup(shutil.rmtree, base, True)
        repo = os.path.join(base, "platform")
        os.makedirs(repo)
        subprocess.run(["git", "init", "-q", repo], check=True)
        code, err, _ = self.run_guard("Write", file_path=os.path.join(repo, "services", "a.ts"))
        self.assertEqual(code, 2)
        self.assertIn("ship-platform-feature", err)
        other = os.path.join(base, "mobile")
        os.makedirs(other)
        subprocess.run(["git", "init", "-q", other], check=True)
        self.assertEqual(self.run_guard("Write", file_path=os.path.join(other, "a.ts"))[0], 0, "other repos untouched")

    def test_a_repo_scoped_rule_fires_only_in_its_repo(self):
        scoped = {"id": "dddd4444-pp", "kind": "lesson", "scope": "repo:platform", "on": [r"bash:\bgit push\b"],
                  "on_mode": "before", "text": "- [dddd4444-pp] platform pre-push checklist"}
        with open(os.path.join(self.state, "action-rules.json"), "w") as fh:
            json.dump([scoped], fh)
        base = tempfile.mkdtemp(prefix="lessons-guard-test-", dir=os.path.expanduser("~"))
        try:
            for name in ("platform", "mobile-app"):
                os.makedirs(os.path.join(base, name))
                subprocess.run(["git", "init", "-q", os.path.join(base, name)], check=True)
            code, err, _ = self.run_guard("Bash", command=f"cd {base}/mobile-app && git push")
            self.assertEqual(code, 0, "not a platform push")
            code, err, _ = self.run_guard("Bash", command=f"cd {base}/platform && git push")
            self.assertEqual(code, 2)
            self.assertIn("pre-push checklist", err)
        finally:
            import shutil
            shutil.rmtree(base, ignore_errors=True)

    def test_unrelated_commands_and_tools_pass_silently(self):
        for tool, inp in (("Bash", {"command": "ls -la"}), ("Read", {"file_path": "/tmp/x"}), ("Bash", {"command": "echo gitpush"})):
            code, err, ctx = self.run_guard(tool, **inp)
            self.assertEqual((code, ctx), (0, ""), inp)

    def test_no_cache_and_no_server_fails_open(self):
        os.remove(os.path.join(self.state, "action-rules.json"))
        self.assertEqual(self.run_guard("Bash", command="git push")[0], 0)


class RuleListFetch(unittest.TestCase):
    """2026-12-09: a slow server timed the rule fetch out, nothing marked the attempt, and every tool call of ~25
    sessions asked again (568 requests in 30 min) until the server stalled. A failed fetch waits out the minute too."""

    def setUp(self):
        from unittest import mock
        self.state = tempfile.mkdtemp(prefix="lessons-rulefetch-")
        self.calls = []

        def urlopen(*a, **kw):
            self.calls.append(a)
            raise TimeoutError("timed out")
        self.patches = [mock.patch.object(action_rules, "STATE", self.state),
                        mock.patch.object(action_rules.urllib.request, "urlopen", urlopen)]
        for p in self.patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self.patches])

    def test_a_failed_fetch_is_not_retried_within_the_minute(self):
        self.assertEqual(action_rules.load("http://127.0.0.1:9"), [])
        for _ in range(20):
            self.assertEqual(action_rules.load("http://127.0.0.1:9"), [])
        self.assertEqual(len(self.calls), 1, "one attempt a minute, however many tool calls ask")

    def test_the_old_list_is_kept_while_a_fetch_fails(self):
        path = os.path.join(self.state, "action-rules.json")
        with open(path, "w") as fh:
            json.dump([{"id": "aaaa1111", "on": ["bash:git push"]}], fh)
        os.utime(path, (0, 0))                  # expired
        self.assertEqual(action_rules.load("http://127.0.0.1:9")[0]["id"], "aaaa1111")
        self.assertEqual(action_rules.load("http://127.0.0.1:9")[0]["id"], "aaaa1111")
        self.assertEqual(len(self.calls), 1)


class SkillRules(unittest.TestCase):
    """A delivered rule that says "load the X skill" keeps stopping edits until the skill is loaded (2026-09-15, 8c0030cc:
    the session retried its edit and never loaded ship-platform-feature)."""

    def setUp(self):
        import shutil
        self.state = tempfile.mkdtemp(prefix="lessons-skills-")
        self.config = tempfile.mkdtemp(prefix="lessons-skills-config-")
        self.addCleanup(shutil.rmtree, self.state, True)
        self.addCleanup(shutil.rmtree, self.config, True)
        os.makedirs(os.path.join(self.config, "skills", "demo-flow"))
        open(os.path.join(self.config, "skills", "demo-flow", "SKILL.md"), "w").write("---\nname: demo-flow\n---\n")
        rule = {"id": "eeee5555-flow", "kind": "reference", "scope": "global", "on": [r"edit:\.ts$"], "on_mode": "before",
                "text": "- [eeee5555-flow] (reference) WHEN: Implementing a ticket. REF: Load the demo-flow skill: branch, PR."}
        with open(os.path.join(self.state, "action-rules.json"), "w") as fh:
            json.dump([rule], fh)
        self.sess = "TSTSKL-" + os.urandom(3).hex()
        self.transcript = os.path.join(self.state, "t.jsonl")
        open(self.transcript, "w").write(json.dumps({"type": "user", "message": {"content": "fix it"}}) + "\n")

    def edit(self):
        env = dict(os.environ, LESSONS_HOOK_STATE_DIR=self.state, LESSONS_SERVER="http://127.0.0.1:9",
                   LESSONS_HOOK_LOG_DIR=self.state, CLAUDE_CONFIG_DIR=self.config)
        p = subprocess.run(["/usr/bin/python3", os.path.join(HOOKS, "path_guard.py")], env=env, capture_output=True, text=True,
                           timeout=20, input=json.dumps({"session_id": self.sess, "cwd": "/tmp", "tool_name": "Edit",
                                                         "transcript_path": self.transcript,
                                                         "tool_input": {"file_path": "/tmp/x/a.ts"}}))
        return p.returncode, p.stderr

    def test_edits_stay_stopped_until_the_skill_is_loaded(self):
        code, err = self.edit()
        self.assertEqual(code, 2)
        self.assertIn("skill: demo-flow", err)
        code, err = self.edit()
        self.assertEqual(code, 2, "retrying the edit without loading the skill is stopped again")
        self.assertIn("STOP: this edit needs the `demo-flow` skill", err)
        with open(self.transcript, "a") as fh:
            fh.write(json.dumps({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "t1", "name": "Skill", "input": {"skill": "demo-flow"}}]}}) + "\n")
        self.assertEqual(self.edit()[0], 0, "loaded: edits go through")

    def test_never_wedges_a_session(self):
        codes = [self.edit()[0] for _ in range(action_rules.MAX_SKILL_STOPS + 2)]
        self.assertEqual(codes[-1], 0)
        self.assertLessEqual(codes.count(2), action_rules.MAX_SKILL_STOPS)

    def test_a_skill_this_session_cannot_load_is_not_required(self):
        import shutil
        shutil.rmtree(os.path.join(self.config, "skills"))
        code, err = self.edit()
        self.assertEqual(code, 2, "the rule itself is still delivered once")
        self.assertNotIn("skill: demo-flow", err)
        self.assertEqual(self.edit()[0], 0)

    def test_names_come_from_the_rule_text(self):
        self.assertEqual(action_rules.skills_named([{"id": "x", "text": "REF: Load the ship-platform-feature skill: ..."}]),
                         ["ship-platform-feature"])
        self.assertEqual(action_rules.skills_named([{"id": "x", "text": "the skill to load later"}]), [])
        self.assertEqual(action_rules.skills_named([{"id": "x", "skill": "deploy-dev", "text": "anything"}]), ["deploy-dev"])


class Matching(unittest.TestCase):
    def test_bad_regex_is_ignored_not_fatal(self):
        self.assertFalse(action_rules.matches({"on": ["bash:([unclosed"]}, "Bash", {"command": "x"}))

    def test_patterns_are_case_insensitive(self):
        self.assertTrue(action_rules.matches(PUSH, "Bash", {"command": "GIT PUSH origin"}))


if __name__ == "__main__":
    unittest.main()
