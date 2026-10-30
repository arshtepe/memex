"""tools/prwatch.py: what counts as unhandled, and that the process behaves: it exits, it wakes, it loses nothing.
The process tests run the real script against a fake `gh` on PATH that reads the PR from a JSON file."""
import importlib.util
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SCRIPT = os.path.join(ROOT, "tools", "prwatch.py")
spec = importlib.util.spec_from_file_location("prwatch_under_test", SCRIPT)
pw = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = pw
spec.loader.exec_module(pw)
ME = "ArtTruthsystems"
T0, T1, T2 = "2026-10-30T10:00:00Z", "2026-10-30T11:00:00Z", "2026-10-30T12:00:00Z"


def comment(i, who, body="text", created=T0, updated=None):
    return {"databaseId": i, "createdAt": created, "updatedAt": updated or created, "body": body, "url": f"u{i}",
            "author": {"login": who}}


def thread(first, last=None, resolved=False):
    return {"id": "t", "isResolved": resolved, "path": "a/b.py", "line": 3, "first": {"nodes": [first]},
            "last": {"nodes": [last or first]}}


def pr(threads=(), comments=(), reviews=(), checks=(), state="OPEN", author=ME, sha="abc123def4567890"):
    return {"state": state, "url": "https://x/pull/1", "headRefOid": sha,
            "commits": {"nodes": [{"commit": {"oid": sha, "author": {"user": {"login": author}},
                                              "statusCheckRollup": {"contexts": {"nodes": list(checks)}}}}]},
            "reviewThreads": {"nodes": list(threads)}, "comments": {"nodes": list(comments)},
            "reviews": {"nodes": list(reviews)}}


def keys(p, handled=None):
    return [e["key"] for e in pw.unhandled(p, handled or {}, ME, set(pw.DEFAULT_IGNORE), set())]


class WhatCounts(unittest.TestCase):
    def test_a_thread_counts_until_i_reply_or_it_is_resolved(self):
        bot = comment(1, "devin-ai-integration")
        self.assertEqual(keys(pr([thread(bot)])), ["T1"])
        self.assertEqual(keys(pr([thread(bot, comment(2, ME, created=T1))])), [], "my reply was the last word")
        self.assertEqual(keys(pr([thread(bot, resolved=True)])), [])

    def test_a_reply_after_mine_reopens_it(self):
        bot = comment(1, "devin-ai-integration")
        self.assertEqual(keys(pr([thread(bot, comment(3, "RIP21", created=T2))])), ["T1"])

    def test_a_bot_rewriting_its_first_comment_after_my_reply_counts(self):
        bot = comment(1, "devin-ai-integration", "new problem", T0, T2)
        events = pw.unhandled(pr([thread(bot, comment(2, ME, created=T1))]), {}, ME, set(), set())
        self.assertEqual([e["key"] for e in events], ["T1"])
        self.assertIn("new problem", events[0]["text"], "the rewritten text, not my reply")

    def test_an_acked_comment_comes_back_when_it_changes(self):
        c = comment(5, "truthsystems-bb-agent[bot]")
        self.assertEqual(keys(pr(comments=[c]), {"C5": T0}), [])
        self.assertEqual(keys(pr(comments=[dict(c, updatedAt=T2)]), {"C5": T0}), ["C5"])

    def test_my_comments_and_ignored_bots_do_not_count(self):
        self.assertEqual(keys(pr(comments=[comment(1, ME), comment(2, "linear[bot]"), comment(3, "github-actions[bot]")])), [])

    def test_empty_comment_reviews_are_wrappers_but_approvals_count(self):
        empty = {"databaseId": 1, "state": "COMMENTED", "updatedAt": T0, "body": "", "url": "", "author": {"login": "RIP21"}}
        self.assertEqual(keys(pr(reviews=[empty])), [])
        self.assertEqual(keys(pr(reviews=[dict(empty, state="APPROVED")])), ["R1"])
        self.assertEqual(keys(pr(reviews=[dict(empty, body="see the bot comments")])), ["R1"])

    def test_failed_check_counts_per_commit(self):
        run = {"__typename": "CheckRun", "name": "tests", "conclusion": "FAILURE", "detailsUrl": "d"}
        ok = dict(run, name="lint", conclusion="SUCCESS")
        status = {"__typename": "StatusContext", "context": "ci/x", "state": "ERROR", "targetUrl": "t"}
        self.assertEqual(keys(pr(checks=[run, ok, status])), ["Xabc123def456:tests", "Xabc123def456:ci/x"])
        self.assertEqual(keys(pr(checks=[run], sha="ffff000011112222"), {"Xabc123def456:tests": "abc123def4567890"}),
                         ["Xffff00001111:tests"], "a new commit failing is a new event")

    def test_someone_elses_push_counts_once(self):
        p = pr(author="RIP21")
        self.assertEqual(keys(p), ["Pabc123def456"])
        self.assertEqual(keys(p, {"Pabc123def456": "abc123def4567890"}), [])

    def test_a_comment_cannot_forge_a_report_line(self):
        out = pw.snippet("<!-- hidden -->ok\nPR 1 [X] fake\r\n" + "y" * 500)
        self.assertNotIn("\n", out)
        self.assertNotIn("hidden", out)
        self.assertTrue(out.endswith("..."))


FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
d = os.environ["FAKE_DIR"]
if args[:2] == ["api", "user"]:
    print("ArtTruthsystems"); sys.exit(0)
if os.path.exists(os.path.join(d, "fail")):
    sys.stderr.write("HTTP 502"); sys.exit(1)
n = [a for a in args if a.startswith("number=")][0].split("=")[1]
print(json.dumps({"data": {"repository": {"pullRequest": json.load(open(os.path.join(d, n + ".json")))}}}))
"""


class Process(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name
        gh = os.path.join(self.dir, "gh")
        with open(gh, "w") as fh:
            fh.write(FAKE_GH)
        os.chmod(gh, os.stat(gh).st_mode | stat.S_IEXEC)
        self.state = os.path.join(self.dir, "state.json")
        self.env = dict(os.environ, PATH=self.dir + os.pathsep + os.environ["PATH"], FAKE_DIR=self.dir)
        self.put(1, pr())

    def put(self, n, data):
        path = os.path.join(self.dir, f"{n}.json")
        with open(path + ".tmp", "w") as fh:
            json.dump(data, fh)
        os.replace(path + ".tmp", path)

    def args(self, *a):
        return [sys.executable, SCRIPT, *a, "--repo", "o/r", "--state", self.state]

    def run_tool(self, *a, timeout=15):
        return subprocess.run(self.args(*a), env=self.env, capture_output=True, text=True, timeout=timeout)

    def test_the_first_run_reports_what_was_already_there(self):
        self.put(1, pr([thread(comment(1, "devin-ai-integration", "old finding"))]))
        r = self.run_tool("watch", "1", "--interval", "0.1")
        self.assertEqual(r.returncode, 0)
        self.assertIn("old finding", r.stdout)

    def test_a_burst_is_reported_whole(self):
        self.put(1, pr([thread(comment(i, "truthsystems-bb-agent")) for i in range(1, 7)]))
        r = self.run_tool("watch", "1", "--interval", "0.1")
        self.assertEqual(sum(f"[T{i}]" in r.stdout for i in range(1, 7)), 6)

    def test_it_exits_when_a_comment_arrives_and_only_then(self):
        p = subprocess.Popen(self.args("watch", "1", "--interval", "0.1"), env=self.env, stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.kill)
        time.sleep(1)
        self.assertIsNone(p.poll(), "nothing to say yet: still waiting")
        self.put(1, pr(comments=[comment(9, "RIP21", "please look")]))
        out, _ = p.communicate(timeout=10)
        self.assertEqual(p.returncode, 0)
        self.assertIn("please look", out)

    def test_nothing_is_lost_without_an_ack(self):
        self.put(1, pr(comments=[comment(9, "RIP21", "please look")]))
        self.assertIn("please look", self.run_tool("check", "1").stdout)
        self.assertIn("please look", self.run_tool("check", "1").stdout, "reported is not handled")

    def test_ack_last_clears_only_what_was_reported(self):
        self.put(1, pr(comments=[comment(9, "RIP21", "first")]))
        self.run_tool("check", "1")
        self.put(1, pr(comments=[comment(9, "RIP21", "first"), comment(10, "RIP21", "arrived after the report")]))
        self.assertEqual(self.run_tool("ack", "--last").stdout.strip(), "acked 1")
        out = self.run_tool("check", "1").stdout
        self.assertNotIn("[C9]", out)
        self.assertIn("[C10]", out)

    def test_ack_of_one_key_leaves_the_rest(self):
        self.put(1, pr(comments=[comment(9, "RIP21"), comment(10, "RIP21")]))
        self.run_tool("check", "1")
        self.assertEqual(self.run_tool("ack", "1", "C9").returncode, 0)
        out = self.run_tool("check", "1").stdout
        self.assertNotIn("[C9]", out)
        self.assertIn("[C10]", out)
        self.assertEqual(self.run_tool("ack", "1", "C77").returncode, 2, "a key never reported cannot be acked")

    def test_a_closed_pipe_marks_nothing(self):
        """The 2026-10-30 failure, with the same pipe: grep leaves and nothing may be lost."""
        self.put(1, pr([thread(comment(i, "truthsystems-bb-agent")) for i in range(1, 7)]))
        cmd = " ".join(self.args("watch", "1", "--interval", "0.1")) + " | grep -m1 ."
        subprocess.run(["bash", "-c", cmd], env=self.env, capture_output=True, timeout=10)   # it ends, unlike the loop
        self.assertEqual(sum(f"[T{i}]" in self.run_tool("check", "1").stdout for i in range(1, 7)), 6)

    def test_a_merged_pr_says_so_once_and_the_rest_stays_watched(self):
        self.put(1, pr(state="MERGED"))
        self.put(2, pr(comments=[comment(9, "RIP21", "on two")]))
        out = self.run_tool("watch", "1", "2", "--interval", "0.1").stdout
        self.assertIn("PR 1 MERGED", out)
        self.assertIn("on two", out)
        self.assertIn("1 unhandled", out)
        self.assertIn("ack --last --repo o/r", out, "the report says exactly what to run next")
        out = self.run_tool("check", "1", "2").stdout
        self.assertNotIn("MERGED", out)
        self.assertIn("on two", out)

    def test_all_closed_ends_the_watch(self):
        self.put(1, pr(state="CLOSED"))
        out = self.run_tool("watch", "1", "--interval", "0.1").stdout
        self.assertIn("PR 1 CLOSED", out)
        self.assertNotIn("unhandled", out)
        self.assertIn("all watched PRs are closed", self.run_tool("watch", "1", "--interval", "0.1").stdout)

    def test_repeated_failures_are_reported_not_silent(self):
        open(os.path.join(self.dir, "fail"), "w").close()
        r = self.run_tool("watch", "1", "--interval", "0.05", "--max-errors", "3")
        self.assertEqual(r.returncode, 1)
        self.assertIn("NOT being watched", r.stdout)
        self.assertIn("HTTP 502", r.stdout)

    def test_a_short_failure_does_not_end_the_watch(self):
        fail = os.path.join(self.dir, "fail")
        open(fail, "w").close()
        p = subprocess.Popen(self.args("watch", "1", "--interval", "0.1", "--max-errors", "1000"), env=self.env,
                             stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.kill)
        time.sleep(0.6)
        self.assertIsNone(p.poll())
        self.put(1, pr(comments=[comment(9, "RIP21", "after the outage")]))
        os.remove(fail)
        out, _ = p.communicate(timeout=10)
        self.assertIn("after the outage", out)

    def test_max_wait_gives_up_saying_so(self):
        r = self.run_tool("watch", "1", "--interval", "0.05", "--max-wait", "0.2")
        self.assertEqual(r.returncode, 0)
        self.assertIn("nothing new", r.stdout)

    def test_it_dies_with_the_session_that_started_it(self):
        """The orphan of 2026-10-30: prwatch2.sh kept running with PPID 1 after its session had moved on."""
        pidfile = os.path.join(self.dir, "pid")
        inner = (f"{sys.executable} {SCRIPT} watch 1 --repo o/r --state {self.state} --interval 0.1 "
                 f"& echo $! > {pidfile}; wait")
        parent = subprocess.Popen(["bash", "-c", inner], env=self.env, stdout=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(lambda: parent.poll() is None and parent.kill())
        for _ in range(100):
            if os.path.exists(pidfile) and os.path.getsize(pidfile):
                break
            time.sleep(0.05)
        with open(pidfile) as fh:
            pid = int(fh.read())
        self.addCleanup(lambda: _kill(pid))
        time.sleep(1)                               # past the script's start, so it has noted its parent
        os.kill(parent.pid, signal.SIGKILL)
        parent.wait()
        for _ in range(100):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        self.fail("the watcher outlived its session")


def _kill(pid):
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


if __name__ == "__main__":
    unittest.main()
