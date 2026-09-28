"""Unit tests for the pure modules the server is built from: pathkey, locks, presence, resources, events."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TMP = tempfile.mkdtemp(prefix="lessons-unit-")
# state files and logs of every module go to a scratch dir; set before import, the modules read these at import
os.environ.update({"LESSONS_LOCKS_FILE": os.path.join(TMP, "locks.json"),
                   "LESSONS_PRESENCE_FILE": os.path.join(TMP, "presence.json"),
                   "LESSONS_RESOURCES_FILE": os.path.join(TMP, "resources.json"),
                   "LESSONS_RESOURCES_CONFIG": os.path.join(TMP, "resources-config.json"),
                   "LESSONS_LOG_DIR": os.path.join(TMP, "logs")})
json.dump({"default_capacity": 1, "resources": {"gpu": {"capacity": 1}, "sims": {"capacity": 3}}},
          open(os.environ["LESSONS_RESOURCES_CONFIG"], "w"))
sys.path.insert(0, ROOT)

import events  # noqa: E402
import locks  # noqa: E402
import pathkey  # noqa: E402
import presence  # noqa: E402
import resources  # noqa: E402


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
        self.assertTrue(pathkey.contains("/p/platform", "/p/platform/services/a.ts"))
        self.assertFalse(pathkey.contains("/p/platform", "/p/platform-2/a.ts"))

    def test_overlaps_is_symmetric(self):
        self.assertTrue(pathkey.overlaps("/p/x", "/p/x/y"))
        self.assertTrue(pathkey.overlaps("/p/x/y", "/p/x"))
        self.assertFalse(pathkey.overlaps("/p/x", "/p/z"))

    def test_unc_and_abs(self):
        self.assertTrue(pathkey.is_abs("\\\\server\\share\\f"))
        self.assertTrue(pathkey.is_abs("/tmp/x"))
        self.assertFalse(pathkey.is_abs("relative/x"))


def target(path, op, root, remote="acme/coop", branch="feature"):
    return {"path": path, "op": op, "root": root, "remote": remote, "branch": branch, "why": op}


class Locks(unittest.TestCase):
    def setUp(self):
        locks._st.update({"activity": [], "claims": [], "switching": {}, "checkouts": {}, "branches": {}, "drift_shown": {}})

    def check(self, s, *t):
        return locks.check(s, list(t))

    def test_two_sessions_share_a_checkout_on_different_files(self):
        self.assertTrue(self.check("TSTUNIT-A001", target("/c/web/a.ts", "edit", "/c"))["allowed"])
        self.assertTrue(self.check("TSTUNIT-B001", target("/c/api/b.ts", "edit", "/c"))["allowed"])

    def test_same_file_is_stopped(self):
        self.check("TSTUNIT-A001", target("/c/web/a.ts", "edit", "/c"))
        r = self.check("TSTUNIT-B001", target("/c/web/a.ts", "edit", "/c"))
        self.assertFalse(r["allowed"])
        self.assertEqual(r["denials"][0]["type"], "same_file")

    def test_branch_switch_waits_for_others(self):
        self.check("TSTUNIT-A001", target("/c/web/a.ts", "edit", "/c"))
        r = self.check("TSTUNIT-B001", target("/c", "branch", "/c"))
        self.assertEqual([d["type"] for d in r["denials"]], ["busy_checkout"])

    def test_session_id_prefixes_are_one_session(self):
        # 2026-09-10: a session was blocked by its own lease, recorded under 8 chars and checked under 12
        self.check("TSTUNIT-A001", target("/c/web/a.ts", "edit", "/c"))
        self.assertTrue(locks.same_session("TSTUNIT-A001", "TSTUNIT-"))
        self.assertFalse(locks.same_session("TSTUNIT-A001", "TSTUNIT"), "7 chars is too short to be sure")
        self.assertTrue(self.check("TSTUNIT-", target("/c/web/a.ts", "edit", "/c"))["allowed"])

    def test_claim_require_free_refuses_a_busy_checkout(self):
        self.check("TSTUNIT-A001", target("/c/web/a.ts", "edit", "/c"))
        self.assertFalse(locks.claim("TSTUNIT-B001", "/c", "new task", require_free=True)["granted"])
        self.assertTrue(locks.claim("TSTUNIT-B001", "/d", "new task", require_free=True)["granted"])


class Presence(unittest.TestCase):
    def test_update_describe_end(self):
        presence.update("TSTUNIT-P001", ask="fix the build", root="/p/platform/1/platform", branch="feat/x", account="me@x.com")
        line = presence.describe(presence.get("TSTUNIT-P001"))
        for part in ("TSTUNIT-", "[me@x.com]", "1/platform@feat/x", "asked: fix the build"):
            self.assertIn(part, line)
        self.assertTrue(presence.end("TSTUNIT-P001"))
        self.assertIsNone(presence.get("TSTUNIT-P001"))

    def test_explicit_status_wins_over_the_last_ask(self):
        presence.update("TSTUNIT-P002", ask="something old")
        presence.update("TSTUNIT-P002", status="rendering the intro video")
        self.assertIn("rendering the intro video", presence.describe(presence.get("TSTUNIT-P002")))


class PresenceJobs(unittest.TestCase):
    """Background jobs on the board (hooks/jobs.py): shown to other sessions on this machine until they end."""

    def test_a_job_is_seen_by_others_until_it_ends(self):
        presence.job_start("TSTUNIT-J001", "toolu_j1", "Render reel (`node comic_reel_v.js`)", "/d/llm/face-gen")
        mine = [j["id"] for j in presence.jobs(exclude="TSTUNIT-J001")]
        self.assertNotIn("toolu_j1", mine, "a session is not told about its own job")
        others = presence.jobs(exclude="TSTUNIT-J999")
        row = next(j for j in others if j["id"] == "toolu_j1")
        self.assertIn("face-gen: Render reel", row["line"])
        self.assertTrue(presence.job_end("toolu_j1"))
        self.assertNotIn("toolu_j1", [j["id"] for j in presence.jobs()])
        self.assertFalse(presence.job_end("toolu_j1"), "ending twice is a no-op")

    def test_session_end_takes_its_jobs(self):
        presence.job_start("TSTUNIT-J002", "toolu_j2", "x")
        presence.end("TSTUNIT-J002")
        self.assertNotIn("toolu_j2", [j["id"] for j in presence.jobs()])

    def test_a_job_whose_end_was_never_seen_expires(self):
        presence.job_start("TSTUNIT-J003", "toolu_j3", "x")
        with mock.patch.object(presence, "JOB_MAX_S", -1):
            self.assertNotIn("toolu_j3", [j["id"] for j in presence.jobs()])

    def test_another_machines_jobs_are_not_listed(self):
        presence.job_start("TSTUNIT-J004", "toolu_j4", "x", device="some-other-pc")
        self.assertNotIn("toolu_j4", [j["id"] for j in presence.jobs()])

    def test_a_job_that_stops_renewing_drops_off(self):
        presence.job_start("TSTUNIT-J005", "proc-5", "x (ComfyUI)", ttl_s=60)
        self.assertIn("proc-5", [j["id"] for j in presence.jobs()])
        with mock.patch.object(presence.time, "time", return_value=time.time() + 120):
            self.assertNotIn("proc-5", [j["id"] for j in presence.jobs()], "not renewed: the process is gone")
        started = presence._s["TSTUNIT-J005"]["jobs"]["proc-5"]["started"]
        presence.job_start("TSTUNIT-J005", "proc-5", "x (ComfyUI)", ttl_s=60)
        self.assertEqual(presence._s["TSTUNIT-J005"]["jobs"]["proc-5"]["started"], started, "a renewal keeps the start")

    def test_a_script_already_listed_by_its_session_is_not_listed_twice(self):
        presence.job_start("TSTUNIT-J006", "toolu_6", "Render (`node comic_reel_v.js lena --full`)")
        self.assertFalse(presence.job_start("TSTUNIT-J006", "proc-6", "comic_reel_v.js lena --full (ComfyUI)",
                                            unless_listed="comic_reel_v.js"))
        self.assertTrue(presence.job_start("TSTUNIT-J007", "proc-7", "comic_reel_v.js yui (ComfyUI)",
                                           unless_listed="comic_reel_v.js"), "a run no session listed is shown")


class Resources(unittest.TestCase):
    A, B, C = "TSTUNIT-RA01", "TSTUNIT-RB02", "TSTUNIT-RC03"

    def setUp(self):
        resources._st.update({"holds": [], "queue": []})

    def g(self, r):
        return r["granted"], r.get("position")

    def test_exclusive_queue_is_first_come(self):
        self.assertEqual(self.g(resources.acquire(self.A, "gpu", purpose="render")), (True, None))
        r = resources.acquire(self.B, "gpu")
        self.assertEqual(self.g(r), (False, 1))
        self.assertEqual(r["holders"][0]["purpose"], "render")
        self.assertEqual(self.g(resources.acquire(self.C, "gpu")), (False, 2))
        resources.release(self.A, "gpu")
        self.assertEqual(self.g(resources.acquire(self.C, "gpu")), (False, 2), "C must not jump ahead of B")
        self.assertEqual(self.g(resources.acquire(self.B, "gpu")), (True, None))

    def test_renew_does_not_queue(self):
        resources.acquire(self.A, "gpu")
        resources.acquire(self.B, "gpu")
        self.assertTrue(resources.acquire(self.A, "gpu")["renewed"])

    def test_limited_capacity_with_units(self):
        self.assertTrue(resources.acquire(self.A, "sims", units=2)["granted"])
        self.assertTrue(resources.acquire(self.B, "sims", units=1)["granted"])
        self.assertEqual(self.g(resources.acquire(self.C, "sims", units=1)), (False, 1))
        self.assertIn("error", resources.acquire(self.C, "sims", units=4))

    def test_undeclared_names_are_exclusive(self):
        self.assertTrue(resources.acquire(self.A, "ios-device")["granted"])
        self.assertFalse(resources.acquire(self.B, "ios-device")["granted"])

    def test_expiry_and_queue_lapse(self):
        resources.acquire(self.A, "gpu", ttl_s=0.1)
        time.sleep(0.2)
        self.assertTrue(resources.acquire(self.B, "gpu")["granted"])
        old = resources.QUEUE_TTL
        try:
            resources.QUEUE_TTL = 0.1
            resources.acquire(self.C, "gpu")
            time.sleep(0.2)
            self.assertEqual(resources.status("gpu")[0]["queue"], [])
        finally:
            resources.QUEUE_TTL = old

    def test_release_all(self):
        resources.acquire(self.A, "gpu")
        resources.acquire(self.A, "sims")
        resources.acquire(self.B, "gpu")
        self.assertEqual(sorted(resources.release(self.A)["released"]), ["gpu", "sims"])
        # nothing is pushed to a waiter: B is still queued until it asks again
        self.assertEqual(resources.release(self.B)["left_queue"], ["gpu"])

    def test_bad_input(self):
        with self.assertRaises(ValueError):
            resources.acquire("", "gpu")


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


if __name__ == "__main__":
    unittest.main()
