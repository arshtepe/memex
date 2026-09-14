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


class Matching(unittest.TestCase):
    def test_bad_regex_is_ignored_not_fatal(self):
        self.assertFalse(action_rules.matches({"on": ["bash:([unclosed"]}, "Bash", {"command": "x"}))

    def test_patterns_are_case_insensitive(self):
        self.assertTrue(action_rules.matches(PUSH, "Bash", {"command": "GIT PUSH origin"}))


if __name__ == "__main__":
    unittest.main()
