"""The diagnostic log (diag.py) and its exporter: nothing private gets through, retention, refusal on a bad line."""
from __future__ import annotations

import datetime as dt
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import diag  # noqa: E402
import diag_export  # noqa: E402

SECRETS = ["jane.doe@example.com", "/Users/jane/Projects/acme-secret/app", "C:\\Users\\Jane\\acme", "acme-secret",
           "sk-ant-api03-AAAAAAAAAAAAAAAAAAAAAAAA", "ghp_abcdefghijklmnopqrstuvwxyz0123456789",
           "Never push it to acme", "Jane Doe", "postgres://jane:hunter2@db.internal/acme"]

HOOK_REC = {  # shaped like real hooks.jsonl lines, with private values in every text field
    "ts": "2026-12-16T10:00:00.000+00:00", "hook": "user_prompt", "session": "0123456789ab",
    "cwd": SECRETS[1], "account": SECRETS[0], "source": "UserPromptSubmit", "decision": "called_prompt",
    "text_preview": SECRETS[6], "text_len": 42, "text_sha1": "abcdef012345", "scope": "repo:acme-secret,org:acme",
    "ids_returned": ["3f7e46ac-1111-2222-3333-444455556666", SECRETS[3]], "risk_match": SECRETS[4],
    "constraints_captured": 1, "prompt_source": "cross_session", "report_tail": SECRETS[7],
    "prompt_error": f"HTTPError: 500 for {SECRETS[8]}", "picker_due": True, "ms": 12, "printed_chars": 900,
}
SERVER_REC = {
    "ts": "2026-12-16T10:00:01.000+00:00", "event": "tool.lesson_feedback", "id": "3f7e46ac", "outcome": "not_used",
    "note_preview": SECRETS[6], "note_sha1": "abc", "scope": "repo:acme-secret", "session": "0123456789ab",
    "user_msg": SECRETS[5], "raw": SECRETS[2], "provenance": f"verified ({SECRETS[1]})", "reason": "no model loaded",
    "device": "janes-macbook", "error": f"ValueError: bad key {SECRETS[4]}", "conf_before": 0.5, "ok": True,
    "tags": ["constraint", "auto", SECRETS[1]], "model": SECRETS[0],
}


class Sanitize(unittest.TestCase):
    def setUp(self):
        self.key = b"k" * 64

    def test_no_private_value_survives(self):
        for rec in (HOOK_REC, SERVER_REC):
            out = json.dumps(diag.sanitize(rec, self.key))
            for s in SECRETS + ["acme", "jane", "Jane", "hunter2", "janes-macbook"]:
                self.assertNotIn(s, out, f"{s!r} leaked into {out}")

    def test_useful_fields_are_kept(self):
        h = diag.sanitize(HOOK_REC, self.key)
        self.assertEqual(h["decision"], "called_prompt")
        self.assertEqual(h["prompt_source"], "cross_session")
        self.assertEqual(h["ids_returned"], ["3f7e46ac"])
        self.assertEqual(h["prompt_error"], "HTTPError")
        self.assertEqual(h["text_len"], 42)
        self.assertTrue(h["scope"][0].startswith("repo#") and h["scope"][1].startswith("org#"))
        s = diag.sanitize(SERVER_REC, self.key)
        self.assertEqual((s["outcome"], s["provenance"], s["reason"], s["error"]),
                         ("not_used", "verified", "no_model_loaded", "ValueError"))
        self.assertEqual(s["tags"], ["constraint", "auto"])
        self.assertNotIn("model", s)                    # an email is not a label

    def test_hashes_are_stable_per_key_and_differ_across_keys(self):
        a, b = diag.sanitize(HOOK_REC, self.key), diag.sanitize(HOOK_REC, self.key)
        c = diag.sanitize(HOOK_REC, b"other" * 10)
        self.assertEqual(a["session"], b["session"])
        self.assertNotEqual(a["session"], c["session"])
        self.assertEqual(diag.sanitize(SERVER_REC, self.key)["session"], a["session"])   # joinable hooks <-> server

    def test_every_sanitized_line_passes_the_export_check(self):
        for rec in (HOOK_REC, SERVER_REC):
            line = {"v": 1, "src": "hooks", **diag.sanitize(rec, self.key)}
            self.assertEqual(diag.check(line), [], line)

    def test_check_refuses_text(self):
        self.assertTrue(diag.check({"src": "hooks", "text_preview": "hello"}))
        self.assertTrue(diag.check({"src": "hooks", "decision": "rm -rf /Users/jane"}))
        self.assertTrue(diag.check({"src": "hooks", "session": "0123456789ab"}))
        self.assertTrue(diag.check({"src": "hooks", "Jane Doe": 1}))


class Files(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="diag-test-")
        self.env = dict(os.environ)
        os.environ.pop("MEMEX_DIAG_DIR", None)
        os.environ.pop("MEMEX_DIAG", None)
        diag._pruned.clear()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env)

    def test_record_writes_private_files_and_key(self):
        diag.record("hooks", self.tmp, HOOK_REC)
        d = os.path.join(self.tmp, "diag")
        self.assertEqual(os.stat(d).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(os.path.join(d, ".key")).st_mode & 0o777, 0o600)
        f = os.path.join(d, "2026-12-16.hooks.jsonl")
        self.assertEqual(os.stat(f).st_mode & 0o777, 0o600)
        line = json.loads(open(f).read().splitlines()[0])
        self.assertEqual((line["src"], line["decision"]), ("hooks", "called_prompt"))

    def test_old_day_files_are_deleted(self):
        d = os.path.join(self.tmp, "diag")
        os.makedirs(d)
        old = (dt.date(2026, 12, 16) - dt.timedelta(days=diag.KEEP_DAYS + 1)).isoformat()
        keep = (dt.date(2026, 12, 16) - dt.timedelta(days=diag.KEEP_DAYS - 1)).isoformat()
        for day in (old, keep):
            open(os.path.join(d, f"{day}.server.jsonl"), "w").close()
        diag.record("server", self.tmp, SERVER_REC)
        names = sorted(os.listdir(d))
        self.assertNotIn(f"{old}.server.jsonl", names)
        self.assertIn(f"{keep}.server.jsonl", names)

    def test_off_switch(self):
        os.environ["MEMEX_DIAG"] = "0"
        diag.record("hooks", self.tmp, HOOK_REC)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "diag")))

    def _export(self, *args):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = diag_export.main(["--dir", os.path.join(self.tmp, "diag"), "--days", "3650", *args])
        return rc, buf.getvalue()

    def test_export_writes_checked_lines_without_the_key(self):
        diag.record("hooks", self.tmp, HOOK_REC)
        diag.record("server", self.tmp, SERVER_REC)
        out = os.path.join(self.tmp, "export.jsonl")
        rc, said = self._export("--out", out)
        self.assertEqual(rc, 0, said)
        text = open(out).read()
        self.assertEqual(len(text.splitlines()), 3)        # header + 2
        key = open(os.path.join(self.tmp, "diag", ".key")).read().strip()
        for s in SECRETS + [key]:
            self.assertNotIn(s, text)

    def test_export_refuses_a_tampered_line_and_writes_nothing(self):
        diag.record("hooks", self.tmp, HOOK_REC)
        with open(os.path.join(self.tmp, "diag", "2026-12-16.hooks.jsonl"), "a") as fh:
            fh.write(json.dumps({"v": 1, "src": "hooks", "text_preview": SECRETS[6]}) + "\n")
        out = os.path.join(self.tmp, "export.jsonl")
        rc, said = self._export("--out", out)
        self.assertEqual(rc, 2)
        self.assertFalse(os.path.exists(out))
        self.assertNotIn(SECRETS[6], said)


class HookFields(unittest.TestCase):
    """The new fields the hooks add for the diagnostic log."""

    def setUp(self):
        sys.path.insert(0, os.path.join(ROOT, "hooks"))

    def test_prompt_source(self):
        import user_prompt
        cases = {"fix the bug": "typed", "/review 12": "slash_command",
                 "<cross-session-message from=x>hi</cross-session-message>": "cross_session",
                 "<task-notification>done</task-notification>": "task-notification",
                 "look <pasted_content id=1>x</pasted_content>": "typed_with_paste", "<foo>": "other_tagged"}
        for text, want in cases.items():
            self.assertEqual(user_prompt.prompt_source(text), want, text)

    def test_constraint_capture_switch(self):
        import user_prompt
        old = os.environ.get("MEMEX_CONSTRAINT_CAPTURE")
        try:
            for val, want in (("0", False), ("off", False), ("1", True)):
                os.environ["MEMEX_CONSTRAINT_CAPTURE"] = val
                self.assertEqual(user_prompt.capture_enabled(), want, val)
        finally:
            if old is None:
                os.environ.pop("MEMEX_CONSTRAINT_CAPTURE", None)
            else:
                os.environ["MEMEX_CONSTRAINT_CAPTURE"] = old

    def test_turn_usage_counts_the_last_turn_and_names_a_checkin(self):
        import stop_gate
        rows = [
            {"type": "user", "message": {"content": "first prompt"}},
            {"type": "assistant", "message": {"id": "m0", "usage": {"input_tokens": 9, "cache_read_input_tokens": 999}}},
            {"type": "user", "isMeta": True, "message": {"content": "Stop hook feedback:\nMemory check-in, asked once"}},
            {"type": "assistant", "message": {"id": "m1", "usage": {"input_tokens": 1, "cache_read_input_tokens": 100,
                                                                     "output_tokens": 2}}},
            {"type": "assistant", "message": {"id": "m1", "usage": {"input_tokens": 1, "cache_read_input_tokens": 100,
                                                                     "output_tokens": 7}}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "x"}]}},
            {"type": "assistant", "message": {"id": "m2", "usage": {"input_tokens": 1, "cache_read_input_tokens": 200,
                                                                     "cache_creation_input_tokens": 5,
                                                                     "output_tokens": 3}}},
        ]
        path = os.path.join(tempfile.mkdtemp(prefix="diag-turn-"), "t.jsonl")
        with open(path, "w") as fh:
            fh.write("\n".join(json.dumps(r) for r in rows) + "\n")
        self.assertEqual(stop_gate.turn_usage(path), {
            "turn_kind": "checkin", "turn_calls": 2, "turn_input": 2, "turn_cache_read": 300,
            "turn_cache_write": 5, "turn_output": 10})


if __name__ == "__main__":
    unittest.main()
