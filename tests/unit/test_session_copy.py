"""tools/session_copy.py: path rewriting, CLI detection, the append-only copy rule and app entries. The ssh side was
run for real on 2026-11-13 against the new Mac (89 sessions, second run 88 unchanged)."""
import hashlib
import importlib.util
import json
import os
import tempfile
import unittest

TOOLS = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "tools")


def load(name):
    spec = importlib.util.spec_from_file_location(name + "_under_test", os.path.join(TOOLS, name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sc = load("session_copy")


def meta(data: bytes) -> dict:
    return {"size": len(data), "sha": hashlib.sha256(data).hexdigest()}


class Rewrite(unittest.TestCase):
    def test_paths_and_encoded_folders_move_to_the_other_home(self):
        rw = sc.rewriter("/Users/artem", "/Users/art")
        self.assertEqual(rw('{"cwd":"/Users/artem/Projects/x"}'), '{"cwd":"/Users/art/Projects/x"}')
        self.assertEqual(rw('"/Users/artem"'), '"/Users/art"')
        self.assertEqual(rw("/private/tmp/claude-501/-Users-artem-Projects-x/s"), "/private/tmp/claude-501/-Users-art-Projects-x/s")
        self.assertEqual(rw(".claude/projects/-Users-artem/a.jsonl"), ".claude/projects/-Users-art/a.jsonl")

    def test_other_names_and_prose_stay(self):
        rw = sc.rewriter("/Users/artem", "/Users/art")
        self.assertEqual(rw("/Users/artemis/x"), "/Users/artemis/x")
        self.assertEqual(rw("artem.shtepenko@example.com"), "artem.shtepenko@example.com")
        self.assertEqual(rw("cd /Users/artem; ls"), "cd /Users/artem; ls")

    def test_encode_matches_claude_code_folder_names(self):
        self.assertEqual(sc.encode("/Users/art/Library/Application Support/Claude"), "-Users-art-Library-Application-Support-Claude")
        self.assertEqual(sc.encode("/Users/artem/Projects/wywallet-full/mobile-app"), "-Users-artem-Projects-wywallet-full-mobile-app")


class Decide(unittest.TestCase):
    def test_missing_copies_identical_is_same(self):
        self.assertEqual(sc.decide(b"abc", None), "copy")
        self.assertEqual(sc.decide(b"abc", meta(b"abc")), "same")

    def test_a_prefix_there_is_replaced_by_the_longer_transcript(self):
        self.assertEqual(sc.decide(b"line1\nline2\n", meta(b"line1\n")), "copy")

    def test_turns_added_on_the_other_mac_are_never_overwritten(self):
        self.assertEqual(sc.decide(b"line1\nline2\n", meta(b"line1\nother\n")), "conflict")
        self.assertEqual(sc.decide(b"line1\n", meta(b"line1\nmore from there\n")), "conflict")


class Transcripts(unittest.TestCase):
    def write(self, d, name, rows):
        p = os.path.join(d, name)
        with open(p, "w") as fh:
            fh.write("\n".join(json.dumps(r) for r in rows) + "\n")
        return p

    def test_cli_and_desktop_sessions_are_told_apart(self):
        with tempfile.TemporaryDirectory() as d:
            cli = self.write(d, "a.jsonl", [{"type": "queue-operation"}, {"type": "user", "entrypoint": "cli"}])
            app = self.write(d, "b.jsonl", [{"type": "user", "entrypoint": "claude-desktop"}])
            self.assertTrue(sc.is_cli(cli))
            self.assertFalse(sc.is_cli(app))

    def test_entry_takes_title_times_model_and_prompt_count(self):
        with tempfile.TemporaryDirectory() as d:
            p = self.write(d, "s.jsonl", [
                {"type": "user", "cwd": "/Users/artem/Projects/x", "timestamp": "2026-11-12T10:00:00Z",
                 "message": {"role": "user", "content": "fix the deploy\nplease"}},
                {"type": "user", "isMeta": True, "message": {"role": "user", "content": "meta"}},
                {"type": "user", "message": {"role": "user", "content": "<system-reminder>x</system-reminder>"}},
                {"type": "assistant", "timestamp": "2026-11-12T10:05:00Z", "message": {"model": "claude-opus-5-5"}}])
            info = sc.summarize(p)
            e = sc.app_entry("abc", info, "/Users/art/Projects/x")
            self.assertEqual((e["cliSessionId"], e["cwd"], e["title"], e["model"], e["completedTurns"]),
                             ("abc", "/Users/art/Projects/x", "fix the deploy", "claude-opus-5-5", 1))
            self.assertEqual(e["lastActivityAt"] - e["createdAt"], 300000)
            self.assertTrue(e["sessionId"].startswith("local_"))


if __name__ == "__main__":
    unittest.main()
