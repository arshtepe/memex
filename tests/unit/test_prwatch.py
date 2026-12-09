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


def pr(threads=(), comments=(), reviews=(), checks=(), state="OPEN", author=ME, sha="abc123def4567890", rollup=None, **meta):
    return {"state": state, "url": "https://x/pull/1", "headRefOid": sha, **meta,
            "commits": {"nodes": [{"commit": {"oid": sha, "author": {"user": {"login": author}},
                                              "statusCheckRollup": {"state": rollup, "contexts": {"nodes": list(checks)}}}}]},
            "reviewThreads": {"nodes": list(threads)}, "comments": {"nodes": list(comments)},
            "reviews": {"nodes": list(reviews)}}


def keys(p, handled=None, skip=(), ignore=()):
    return [e["key"] for e in pw.unhandled(p, handled or {}, ME, skip, ignore)]


def texts(p, handled=None, skip=()):
    return " | ".join(e["text"] for e in pw.unhandled(p, handled or {}, ME, skip))


class WhatCounts(unittest.TestCase):
    def test_everything_is_on_by_default(self):
        p = pr([thread(comment(1, "devin-ai-integration"))],
               comments=[comment(2, ME), comment(3, "linear[bot]"), comment(4, "github-actions[bot]"), comment(5, "RIP21")],
               reviews=[{"databaseId": 6, "state": "COMMENTED", "updatedAt": T0, "body": "summary", "url": "",
                         "author": {"login": "truthsystems-bb-agent[bot]"}}],
               checks=[{"__typename": "CheckRun", "name": "tests", "conclusion": "FAILURE", "detailsUrl": "d"}])
        self.assertEqual(keys(p), ["T1", "C2", "C3", "C4", "C5", "R6", "Xabc123def456:tests:d"])

    def test_each_kind_can_be_turned_off(self):
        run = {"__typename": "CheckRun", "name": "tests", "conclusion": "FAILURE", "detailsUrl": "d"}
        p = pr([thread(comment(1, "RIP21"))], [comment(2, "RIP21")],
               [{"databaseId": 3, "state": "APPROVED", "updatedAt": T0, "body": "", "url": "", "author": {"login": "RIP21"}}], [run])
        self.assertEqual(keys(p, skip={"threads"}), ["C2", "R3", "Xabc123def456:tests:d"])
        self.assertEqual(keys(p, skip={"comments"}), ["T1", "R3", "Xabc123def456:tests:d"])
        self.assertEqual(keys(p, skip={"reviews"}), ["T1", "C2", "Xabc123def456:tests:d"])
        self.assertEqual(keys(p, skip={"checks"}), ["T1", "C2", "R3"])

    def test_mine_bots_and_one_login_can_be_turned_off(self):
        p = pr(comments=[comment(1, ME), comment(2, "linear[bot]"), comment(3, "devin-ai-integration"), comment(4, "RIP21")])
        p["comments"]["nodes"][2]["author"]["__typename"] = "Bot"       # GraphQL gives a bot no [bot] suffix
        self.assertEqual(keys(p, skip={"mine"}), ["C2", "C3", "C4"])
        self.assertEqual(keys(p, skip={"bots"}), ["C1", "C4"])
        self.assertEqual(keys(p, ignore={"RIP21"}), ["C1", "C2", "C3"])

    def test_a_reply_of_mine_is_an_update_but_does_not_ask_for_an_answer(self):
        bot = comment(1, "devin-ai-integration")
        self.assertIn("NEEDS ANSWER", texts(pr([thread(bot)])))
        mine = pr([thread(bot, comment(2, ME, created=T1))])
        self.assertEqual(keys(mine), ["T1"])
        self.assertNotIn("NEEDS ANSWER", texts(mine))
        self.assertEqual(keys(mine, skip={"mine"}), [], "with mine off a thread I answered is quiet again")

    def test_a_reply_after_mine_asks_again(self):
        bot = comment(1, "devin-ai-integration")
        self.assertIn("NEEDS ANSWER", texts(pr([thread(bot, comment(3, "RIP21", created=T2))])))

    def test_a_bot_rewriting_its_first_comment_after_my_reply_counts(self):
        bot = comment(1, "devin-ai-integration", "new problem", T0, T2)
        p = pr([thread(bot, comment(2, ME, created=T1))])
        self.assertEqual(keys(p, skip={"mine"}), ["T1"])
        self.assertIn("NEEDS ANSWER", texts(p))
        self.assertIn("new problem", texts(p), "the rewritten text, not my reply")

    def test_a_resolve_is_reported_only_for_a_thread_reported_before(self):
        bot = comment(1, "devin-ai-integration")
        done = thread(bot, resolved=True)
        done["resolvedBy"] = {"login": "RIP21"}
        self.assertEqual(keys(pr([done])), [], "history, not a change")
        self.assertEqual(keys(pr([done]), {"T1": "1@old"}), ["T1"])
        self.assertIn("resolved by RIP21", texts(pr([done]), {"T1": "1@old"}))

    def test_an_acked_comment_comes_back_when_it_changes(self):
        c = comment(5, "truthsystems-bb-agent[bot]")
        self.assertEqual(keys(pr(comments=[c]), {"C5": T0}), [])
        self.assertEqual(keys(pr(comments=[dict(c, updatedAt=T2)]), {"C5": T0}), ["C5"])

    def test_empty_comment_reviews_are_wrappers_but_approvals_count(self):
        empty = {"databaseId": 1, "state": "COMMENTED", "updatedAt": T0, "body": "", "url": "", "author": {"login": "RIP21"}}
        self.assertEqual(keys(pr(reviews=[empty])), [])
        self.assertEqual(keys(pr(reviews=[dict(empty, state="APPROVED")])), ["R1"])
        self.assertEqual(keys(pr(reviews=[dict(empty, body="see the bot comments")])), ["R1"])

    def test_failed_check_counts_per_commit(self):
        run = {"__typename": "CheckRun", "name": "tests", "conclusion": "FAILURE", "detailsUrl": "d"}
        ok = dict(run, name="lint", conclusion="SUCCESS")
        status = {"__typename": "StatusContext", "context": "ci/x", "state": "ERROR", "targetUrl": "t"}
        self.assertEqual(keys(pr(checks=[run, ok, status])), ["Xabc123def456:tests:d", "Xabc123def456:ci/x:t"])
        self.assertEqual(keys(pr(checks=[run], sha="ffff000011112222"), {"Xabc123def456:tests:d": "abc123def4567890"}),
                         ["Xffff00001111:tests:d"], "a new commit failing is a new event")

    def test_a_rerun_failing_again_is_a_new_event(self):
        first = {"__typename": "CheckRun", "name": "console", "conclusion": "FAILURE",
                 "detailsUrl": "https://github.com/o/r/actions/runs/1/job/111"}
        rerun = dict(first, detailsUrl="https://github.com/o/r/actions/runs/1/job/222")
        self.assertEqual(keys(pr(checks=[rerun]), {"Xabc123def456:console:111": "abc123def4567890"}),
                         ["Xabc123def456:console:222"], "the rerun's failure is not the acked one")

    def test_all_checks_passing_is_an_update(self):
        p = pr(rollup="SUCCESS")
        self.assertEqual(keys(p), ["Sabc123def456"])
        self.assertEqual(keys(p, skip={"passing"}), [])
        self.assertEqual(keys(p, skip={"checks"}), [], "checks covers both")
        self.assertEqual(keys(pr(rollup="PENDING")), [])

    def test_my_own_head_is_known_but_someone_elses_is_reported(self):
        self.assertEqual(keys(pr()), [])
        self.assertEqual(keys(pr(author="RIP21")), ["M:head"])
        self.assertEqual(keys(pr(author="RIP21"), skip={"pushes"}), [])
        self.assertEqual(keys(pr(author="RIP21"), {"M:head": "abc123def4567890"}), [])

    def test_any_new_push_is_reported_with_mine_too(self):
        p = pr(sha="ffff000011112222")
        self.assertEqual(keys(p, {"M:head": "abc123def4567890"}), ["M:head"])
        self.assertIn("(was abc123def4567890)", texts(p, {"M:head": "abc123def4567890"}))
        self.assertEqual(keys(p, {"M:head": "abc123def4567890"}, skip={"mine"}), [])

    def test_title_labels_and_the_like_report_changes_not_history(self):
        p = pr(title="new", baseRefName="main", isDraft=False, reviewDecision="APPROVED", body="text",
               labels={"nodes": [{"name": "b"}, {"name": "a"}]},
               assignees={"nodes": [{"login": "RIP21"}]},
               reviewRequests={"nodes": [{"requestedReviewer": {"name": "team"}}, {"requestedReviewer": {"login": "x"}}]})
        self.assertEqual(keys(p), [], "the first look has nothing to compare with")
        baseline = {e["key"]: e["seed"] for e in pw.all_events(p, ME, ()) if "seed" in e}
        self.assertEqual(keys(p, baseline), [])
        for field, change, key in (("title", {"title": "newer"}, "M:title"), ("base", {"baseRefName": "dev"}, "M:base"),
                                   ("draft", {"isDraft": True}, "M:draft"), ("body", {"body": "edited"}, "M:description"),
                                   ("decision", {"reviewDecision": "CHANGES_REQUESTED"}, "M:review decision"),
                                   ("labels", {"labels": {"nodes": []}}, "M:labels"),
                                   ("assignees", {"assignees": {"nodes": []}}, "M:assignees"),
                                   ("reviewers", {"reviewRequests": {"nodes": []}}, "M:requested reviewers")):
            with self.subTest(field):
                self.assertEqual(keys(dict(p, **change), baseline), [key])
                self.assertEqual(keys(dict(p, **change), baseline, skip={"meta"}), [])
        self.assertIn("title changed from new to newer", texts(dict(p, title="newer"), baseline))

    def test_a_conflict_and_a_queue_entry_are_reported_at_first_sight(self):
        self.assertEqual(keys(pr(mergeable="CONFLICTING")), ["M:mergeable"])
        self.assertEqual(keys(pr(mergeable="MERGEABLE")), [])
        self.assertEqual(keys(pr(mergeable="UNKNOWN")), [], "GitHub is still working it out")
        self.assertEqual(keys(pr(mergeQueueEntry={"state": "QUEUED"})), ["M:queue"])
        self.assertIn("from QUEUED to not queued", texts(pr(), {"M:queue": "QUEUED"}))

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
        self.assertIn("1 updates", out)
        self.assertIn("ack --last --repo o/r", out, "the report says exactly what to run next")
        out = self.run_tool("check", "1", "2").stdout
        self.assertNotIn("MERGED", out)
        self.assertIn("on two", out)

    def test_all_closed_ends_the_watch(self):
        self.put(1, pr(state="CLOSED"))
        out = self.run_tool("watch", "1", "--interval", "0.1").stdout
        self.assertIn("PR 1 CLOSED", out)
        self.assertNotIn("updates", out)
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

    def test_skip_narrows_the_watch_and_rejects_nonsense(self):
        self.put(1, pr(comments=[comment(9, ME, "mine"), comment(10, "RIP21", "theirs")]))
        out = self.run_tool("check", "1", "--skip", "mine").stdout
        self.assertNotIn("[C9]", out)
        self.assertIn("[C10]", out)
        self.assertEqual(self.run_tool("check", "1", "--skip", "nonsense").returncode, 2)

    def test_a_title_change_wakes_the_watch_after_a_quiet_first_look(self):
        self.put(1, pr(title="before"))
        p = subprocess.Popen(self.args("watch", "1", "--interval", "0.1"), env=self.env, stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.kill)
        # change the title only after the watcher has recorded "before" as its baseline: on a loaded machine its first
        # look can take longer than a fixed sleep, and then it records "after" and never wakes (2026-12-09, load 95)
        deadline = time.time() + 30
        while time.time() < deadline and "before" not in (open(self.state).read() if os.path.exists(self.state) else ""):
            time.sleep(0.1)
        self.assertIsNone(p.poll())
        self.put(1, pr(title="after"))
        out, _ = p.communicate(timeout=30)
        self.assertIn("title changed from before to after", out)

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
