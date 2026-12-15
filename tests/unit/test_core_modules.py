"""Unit tests for the pure modules the server is built from: pathkey, presence, events."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TMP = tempfile.mkdtemp(prefix="lessons-unit-")
# state files and logs of every module go to a scratch dir; set before import, the modules read these at import
os.environ.update({"LESSONS_PRESENCE_FILE": os.path.join(TMP, "presence.json"),
                   "LESSONS_LOG_DIR": os.path.join(TMP, "logs")})
sys.path.insert(0, ROOT)

import events  # noqa: E402
import migrations  # noqa: E402
import pathkey  # noqa: E402
import presence  # noqa: E402
from redaction import redact  # noqa: E402


class PathKey(unittest.TestCase):
    def test_windows_forms_are_one_path(self):
        forms = ["C:\\Users\\T\\coop\\a.ts", "c:/users/t/COOP/a.ts"]
        self.assertEqual(len({pathkey.key(f) for f in forms}), 1, [pathkey.key(f) for f in forms])
        # Git Bash's /c/... is a Windows path only on a Windows host; on this Mac it is an ordinary POSIX path
        self.assertEqual(pathkey.key("/c/Users/T/coop/a.ts", host_windows=True), pathkey.key(forms[0]))
        self.assertNotEqual(pathkey.key("/c/Users/T/coop/a.ts", host_windows=False), pathkey.key(forms[0]))

    def test_posix_paths_stay_case_sensitive(self):
        self.assertNotEqual(pathkey.key("/Users/a/Repo"), pathkey.key("/Users/a/repo"))

    def test_contains_is_by_component_not_prefix(self):
        self.assertTrue(pathkey.contains("/p/monorepo", "/p/monorepo/services/a.ts"))
        self.assertFalse(pathkey.contains("/p/monorepo", "/p/monorepo-2/a.ts"))

    def test_overlaps_is_symmetric(self):
        self.assertTrue(pathkey.overlaps("/p/x", "/p/x/y"))
        self.assertTrue(pathkey.overlaps("/p/x/y", "/p/x"))
        self.assertFalse(pathkey.overlaps("/p/x", "/p/z"))

    def test_unc_and_abs(self):
        self.assertTrue(pathkey.is_abs("\\\\server\\share\\f"))
        self.assertTrue(pathkey.is_abs("/tmp/x"))
        self.assertFalse(pathkey.is_abs("relative/x"))


class Presence(unittest.TestCase):
    def test_account_by_any_id_prefix_until_session_end(self):
        presence.update("TSTUNIT-P001-full-uuid", account="me@x.com", root="/ignored")
        self.assertEqual(presence.get("TSTUNIT-P001")["account"], "me@x.com")
        self.assertNotIn("root", presence.get("TSTUNIT-P001"))
        self.assertTrue(presence.end("TSTUNIT-P001"))
        self.assertIsNone(presence.get("TSTUNIT-P001"))

    def test_same_session_needs_eight_characters(self):
        self.assertTrue(presence.same_session("TSTUNIT-A001", "tstunit-"))
        self.assertFalse(presence.same_session("TSTUNIT-A001", "TSTUNIT"))


class ToolPathMigration(unittest.TestCase):
    """migrations.tool_paths: memories that name a tool that moved to loom get its new path, once."""

    def test_old_and_interim_paths_get_the_loom_path_and_a_second_run_changes_nothing(self):
        for old, new in [("run `python3 ~/.memex/memex/tools/prwatch.py watch 1`", "run `python3 ~/.loom/tools/prwatch.py watch 1`"),
                         ("run `python3 ~/.memex/orchestrator/tools/prwatch.py watch 1`", "run `python3 ~/.loom/tools/prwatch.py watch 1`"),
                         ("Hold lan-llm via tools/resource.py", "Hold lan-llm via ~/.loom/tools/resource.py"),
                         ("%USERPROFILE%\\.memex\\memex\\tools\\jobs.py run", "%USERPROFILE%\\.loom\\tools\\jobs.py run"),
                         ("see hooks/jobs.py", "see ~/.loom/loom/jobs.py"),
                         ("see ~/.memex/orchestrator/orch/jobs.py", "see ~/.loom/loom/jobs.py"),
                         ("in ~/.memex/orchestrator/config/resources.json", "in ~/.loom/config/resources.json")]:
            self.assertEqual(migrations.rewrite_paths(old), new)
            self.assertEqual(migrations.rewrite_paths(new), new)
        self.assertEqual(migrations.rewrite_paths("tools/daily_review.py and sync/tools/resource.py"),
                         "tools/daily_review.py and sync/tools/resource.py", "other tools and other folders stay")

    def test_only_changed_fields_of_active_memories_are_patched(self):
        rows = [{"id": "a1", "rule": "use tools/prwatch.py", "trigger": "When a PR is open"},
                {"id": "b2", "rule": "nothing to change", "trigger": "x"}]
        patched = []
        n = migrations.tool_paths(lambda *a: rows, lambda mid, **f: patched.append((mid, f)))
        self.assertEqual((n, patched), (1, [("a1", {"rule": "use ~/.loom/tools/prwatch.py"})]))


class Events(unittest.TestCase):
    def test_span_collects_notes_and_writes_one_line(self):
        with events.span("unit.test", a=1):
            events.note(b=2, skipped=None)
        line = json.loads(open(events.LOG_FILE).read().splitlines()[-1])
        self.assertEqual((line["event"], line["a"], line["b"], line["ok"]), ("unit.test", 1, 2, True))
        self.assertNotIn("skipped", line)

    def test_span_records_errors(self):
        with self.assertRaises(ZeroDivisionError):
            with events.span("unit.fail"):
                1 / 0
        line = json.loads(open(events.LOG_FILE).read().splitlines()[-1])
        self.assertFalse(line["ok"])
        self.assertIn("ZeroDivisionError", line["error"])

    def test_text_fields_are_redacted_previews(self):
        events.set_redactor(lambda s: s.replace("SECRET", "[x]"))
        try:
            f = events.text_fields("q", "my SECRET  text")
            self.assertEqual((f["q_preview"], f["q_len"]), ("my [x] text", 15))
        finally:
            events.set_redactor(lambda s: s)


class Redaction(unittest.TestCase):
    """redaction.py is pure and shared by the server and the hooks, so it is tested here where no Docker is needed."""

    def test_secret_shapes_are_redacted(self):
        pem = ("-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAexamplexamplexample\nabcdEFGH1234\n"
               "-----END RSA PRIVATE KEY-----")
        cases = {
            '{"api_key": "abc123secretvalue", "n": 1}': ('{"api_key": "[redacted]", "n": 1}', "abc123secretvalue"),
            '{"password":"hunter2"}': ('{"password":"[redacted]"}', "hunter2"),
            '{"access_token": "tok\\"en42"}': ('{"access_token": "[redacted]"}', "en42"),
            "Authorization: Bearer abcDEF123456.xyz": ("Authorization: Bearer [redacted]", "abcDEF123456"),
            "curl -H 'Authorization: Basic dXNlcjpwYXNzMTIz'": ("Authorization: Basic [redacted]", "dXNlcjpwYXNzMTIz"),
            "use bearer eyz0123456789abc here": ("bearer [redacted] here", "eyz0123456789abc"),
            "key AKIAABCDEFGHIJKLMNOP in env": ("key [redacted key] in env", "AKIAABCDEFGHIJKLMNOP"),
            "github_pat_11ABCDEFG0123456789_abcdefghijklmnop": ("[redacted key]", "11ABCDEFG"),
            "glpat-abcdefghij0123456789": ("[redacted key]", "glpat-"),
            "hf_abcdefghijklmnopqrstuvwxyz012345": ("[redacted key]", "hf_abc"),
            f"before\n{pem}\nafter": ("before\n[redacted private key]\nafter", "MIIE"),
            "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADAN cut off": ("[redacted private key]", "MIIE"),
            "postgres://admin:s3cr3t@db.internal:5432/app": ("postgres://[redacted]@db.internal:5432/app", "s3cr3t"),
            "https://user:pa55@example.com/x": ("https://[redacted]@example.com/x", "pa55"),
        }
        for text, (want, gone) in cases.items():
            out = redact(text)
            self.assertIn(want, out, text)
            self.assertNotIn(gone, out, text)

    def test_ordinary_text_is_untouched(self):
        for t in ("ssh://git@example.com/repo.git", "https://example.com/a:b", "bearer authentication is used",
                  '{"name": "token bucket"}', "the hf_model flag", "AKIA is the prefix", "Authorization: Basic auth",
                  "fix the build on monorepo/1", "PR #101 merged"):
            self.assertEqual(redact(t), t)


if __name__ == "__main__":
    unittest.main()
