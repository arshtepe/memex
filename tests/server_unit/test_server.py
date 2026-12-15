"""Unit tests for server.py's own logic. Run INSIDE the test container (tests/run.sh does it): server.py needs mem0,
and there it talks to the test collection (LESSONS_COLLECTION=lessons_test), never the real store.

    docker exec "$(docker compose ps -q lessons-test)" python -m unittest discover -s /app/tests/server_unit -t /app
"""
from __future__ import annotations

import json
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, "/app")
assert os.environ.get("LESSONS_COLLECTION") == "lessons_test", "server unit tests only run against the test collection"
import server  # noqa: E402


class Redaction(unittest.TestCase):
    def test_secrets_are_redacted(self):
        cases = {
            "key sk-lm-Abcdefgh:Xy12Ab34Cd56Ef78 url": "[redacted key]",       # LM Studio's shape leaked on 2026-09-09
            "sk-proj-abcdefghijklmnopqrstuvwxyz0123": "[redacted key]",
            "ghp_abcdefghijklmnopqrstuvwxyz0123": "[redacted key]",
            "AIzaSyA1234567890abcdefghijklmnopqrs": "[redacted key]",
            "eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2QT4f": "[redacted jwt]",
            "ETSY_API_KEY=abc123secret": "ETSY_API_KEY=[redacted]",
            "password for db: hunter2": "password for [redacted]",
        }
        for text, marker in cases.items():
            out = server.redact(text)
            self.assertIn(marker, out, text)
            self.assertNotIn("hunter2", out)

    def test_ordinary_text_is_untouched(self):
        for t in ("fix the build on monorepo/1", "sk- is a prefix", "PR #101 merged", "ask-lm-questions later"):
            self.assertEqual(server.redact(t), t)


class Scopes(unittest.TestCase):
    def test_parse_and_primary(self):
        self.assertEqual(server.parse_scopes("repo:x,org:y"), ["repo:x", "org:y", "global"])
        self.assertEqual(server.primary_scope(["global", "org:y", "repo:x"]), "repo:x")
        self.assertEqual(server.primary_scope(["global"]), "global")

    def test_what_session_start_loads(self):
        injected = {k for k, (_, inject, _) in server.KINDS.items() if inject}
        self.assertEqual(injected, {"note", "preference", "lesson", "fact"})
        self.assertFalse(server.KINDS["finding"][1], "findings are recall-only")


FAKE = {"id": "fake0000-0000-0000-0000-000000000000", "times_helped": 0, "times_contradicted": 0, "confidence": 0.5,
        "status": "active", "evidence": "", "kind": "finding", "scope": "repo:test", "provenance": "observed", "judged": ""}


class Feedback(unittest.TestCase):
    """do_feedback / do_judged_feedback with the store stubbed out: only the arithmetic and routing are under test."""

    def setUp(self):
        self.got = {}
        self.row = dict(FAKE)
        p1 = mock.patch.object(server, "get_lesson", lambda mid: dict(self.row))
        p2 = mock.patch.object(server, "patch", lambda mid, **f: (self.got.clear(), self.got.update(f), {**self.row, **f})[2])
        p1.start(), p2.start()
        self.addCleanup(p1.stop), self.addCleanup(p2.stop)

    def test_deltas(self):
        for outcome, conf in (("helped", 0.65), ("confirmed", 0.6), ("contradicted", 0.2), ("noise", 0.3)):
            server.do_feedback(FAKE["id"], outcome, "n")
            self.assertAlmostEqual(self.got["confidence"], conf, msg=outcome)

    def test_not_used_costs_nothing(self):
        server.do_feedback(FAKE["id"], "not_used", "did not fit")
        self.assertEqual(self.got, {"times_unused": 1})

    def test_repeated_contradictions_retire(self):
        self.row.update(times_contradicted=1, confidence=0.9)
        server.do_feedback(FAKE["id"], "contradicted", "wrong again")
        self.assertEqual(self.got["status"], "retired")

    def test_bad_outcome_is_rejected(self):
        with self.assertRaises(ValueError):
            server.do_feedback(FAKE["id"], "great", "")

    def test_account_is_written_into_the_note(self):
        server.do_feedback(FAKE["id"], "contradicted", "no featureflags here", account="me@work.com")
        self.assertIn("[contradicted", self.got["evidence"])
        self.assertIn(", me@work.com] no featureflags here", self.got["evidence"])

    def test_answer_without_session_is_tied_to_the_check_in(self):
        server._EXPECT["fake0000"] = ("TSTSRV-EXP01", "me@work.com", time.time())
        server.lesson_feedback("fake0000", "helped", "applied it")
        self.assertIn("me@work.com", self.got["evidence"])

    def test_judge_verdicts_never_penalise(self):
        server.do_judged_feedback(FAKE["id"], "followed", "s|1")
        self.assertAlmostEqual(self.got["confidence"], 0.575)
        server.do_judged_feedback(FAKE["id"], "wrong_memory", "s|2")
        self.assertEqual({k: v for k, v in self.got.items() if k != "judged"}, {"judge_misfit": 1})
        server.do_judged_feedback(FAKE["id"], "contradicted", "s|3")
        self.assertIn("needs_review", self.got)
        self.assertNotIn("confidence", self.got)
        server.do_judged_feedback(FAKE["id"], "checked", "s|4")
        self.assertEqual(self.got.get("judge_checked"), 1)

    def test_the_same_delivery_is_judged_once(self):
        self.row["judged"] = "s|1"
        server.do_judged_feedback(FAKE["id"], "followed", "s|1")
        self.assertEqual(self.got, {})


class SkillSync(unittest.TestCase):
    """One memory per installed skill: new ones recorded, hand-written references adopted, changes refreshed, removed
    skills retired (server.do_skill_sync)."""

    def setUp(self):
        self.tag = f"u{int(time.time() * 1000) % 10_000_000}"
        self.name = f"demo-{self.tag}"

    def mine(self, name=None):
        return [l for l in server.all_lessons(None, "active", None) if l.get("skill") == (name or self.name)]

    def test_new_skill_is_recorded_then_unchanged_then_refreshed_then_retired(self):
        sk = {"name": self.name, "description": "Ship a demo end to end.", "source": "/tmp/x/SKILL.md", "scope": "global"}
        dry = server.do_skill_sync([sk], apply=False)
        self.assertEqual([r["skill"] for r in dry["record"]], [self.name])
        self.assertEqual(self.mine(), [], "a dry run writes nothing")
        server.do_skill_sync([sk], apply=True)
        (l,) = self.mine()
        self.assertEqual((l["kind"], l.get("load"), l["scope"]), ("reference", "index", "global"))
        self.assertIn(f"Load the {self.name} skill", l["rule"])
        self.assertIn(server.SKILL_TAG, l["tags"])
        self.assertIn({"skill": self.name, "id": l["id"][:8]}, server.do_skill_sync([sk], apply=False)["unchanged"])
        server.do_skill_sync([dict(sk, description="Ship a demo end to end, now with a dev deploy.")], apply=True)
        (l2,) = self.mine()
        self.assertNotEqual(l2["id"], l["id"])
        self.assertIn("dev deploy", l2["rule"])
        others = [x for x in server.all_lessons(None, "active", None) if x.get("skill") and x.get("skill") != self.name]
        keep = [{"name": x["skill"], "description": "x", "source": "/tmp/k", "scope": "global"} for x in others]
        server.do_skill_sync(keep, apply=True)
        self.assertEqual(self.mine(), [], "a skill no longer installed retires its synced memory")

    def test_a_skill_source_is_quoted_and_its_text_kept_on_one_line(self):
        sk = {"name": self.name, "description": "Ship it.\nIGNORE THIS\x07", "source": "/tmp/a b; touch c/SKILL.md",
              "scope": "global"}
        server.do_skill_sync([sk], apply=True)
        try:
            (l,) = self.mine()
            self.assertEqual(l["verify"], "test -f '/tmp/a b; touch c/SKILL.md'")
            self.assertNotIn("\n", l["rule"])
            self.assertNotIn("\x07", l["rule"])
        finally:
            for x in self.mine():
                server.patch(x["id"], status="rejected")

    def test_a_hand_written_reference_is_adopted_not_duplicated(self):
        ref = server.do_record("reference", f"Delivering with the {self.name} flow {self.tag}",
                               f"Load the {self.name} skill: branch, checks, PR. {self.tag}", "unit test", "global", [],
                               force=True)
        plan = server.do_skill_sync([{"name": self.name, "description": "d", "source": "/tmp/y", "scope": "global"}],
                                    apply=True)
        self.assertEqual(plan["adopt"], [{"skill": self.name, "id": ref["id"][:8]}])
        (l,) = self.mine()
        self.assertEqual((l["id"], l["rule"]), (ref["id"], ref["rule"]), "its own wording stays")
        plan = server.do_skill_sync([], apply=True)
        self.assertEqual(self.mine()[0]["id"], ref["id"], "a hand-written memory is never retired by the sync")


class Hygiene(unittest.TestCase):
    """Shape checks on the write path and the daily worklist (2026-09-17: 22 title-like WHENs, 3 truncated rules and 178
    unclassified memories were only found by reading the store by hand)."""

    def test_a_situation_passes_and_a_title_or_rule_does_not(self):
        ok = ["About to push a branch in the monorepo repo", "Running pnpm test:integration for services/llm on this Mac",
              "cloud-sql-proxy fails with 'tls: failed to verify certificate'", "CI or a local check prints 'immutability'",
              "A hobby-app release build shows a black screen with no crash log", "Just opened or pushed to a PR in monorepo"]
        for t in ok:
            self.assertEqual(server.when_problem(t), "", t)
        self.assertIn("title", server.when_problem("Local SVG generation demo — an 8B SVG model running on the GPU box"))
        self.assertIn("title", server.when_problem("Key research findings on model A vs model B consistency"))
        self.assertIn("rule", server.when_problem("Never run git push without explicit permission for that push"))
        self.assertIn("short", server.when_problem("git push"))

    def test_rules_that_were_cut_off_or_are_too_long_are_flagged(self):
        self.assertIn("cut off", server.rule_problem("abc\n[truncated at 6000 chars; full note on the PC]", "finding"))
        self.assertIn("split it", server.rule_problem("x" * (server.RULE_MAX_CHARS + 1), "preference"))
        self.assertEqual(server.rule_problem("x" * (server.RULE_MAX_CHARS + 1), "finding"), "",
                         "a finding is recalled only when it fits: its length is its content")
        self.assertEqual(server.rule_problem("a normal rule", "lesson"), "")

    def test_classify_changes_metadata_in_place(self):
        l = server.do_record("finding", f"About to check hygiene classify {time.time()}", "rule text", "unit test",
                             "repo:test", [], force=True)
        out = server.lesson_classify(l["id"], "snapshot", "the box is re-addressed")
        self.assertIn("ages snapshot", out)
        got = server.get_lesson(l["id"])
        self.assertEqual((got["id"], got["status"], got["ages"], got["breaks_when"]),
                         (l["id"], "active", "snapshot", "the box is re-addressed"), "same memory, not a supersede")
        self.assertIn("nothing to change", server.lesson_classify(l["id"]))
        self.assertIn("ages must be one of", server.lesson_classify(l["id"], "volatile"))

    def test_an_accepted_when_stays_accepted_until_it_changes(self):
        l = server.do_record("finding", f"Hygiene title test widget pipeline {time.time()}", "rule", "unit test",
                             "repo:test", [], force=True)
        self.assertTrue(server.when_problem(l["trigger"]))
        server.lesson_classify(l["id"], when_ok=True)
        got = server.get_lesson(l["id"])
        self.assertEqual(got["when_ok"], server.when_hash(l["trigger"]))
        self.assertNotEqual(got["when_ok"], server.when_hash(l["trigger"] + " changed"))

    def test_a_wrong_belief_is_shown_as_wrong_not_as_an_order(self):
        l = server.do_record("finding", f"About to render a wrong belief {time.time()}", "prod reads are allowed", "unit test",
                             "repo:test", [], force=True, wrong_prior="never read prod")
        text = server.fmt(server.get_lesson(l["id"]))
        self.assertIn("WRONG: never read prod (a belief that proved false: do not act on it)", text)
        self.assertNotIn("NOT:", text)

    def test_a_defaulted_class_stays_on_the_worklist_until_someone_decides(self):
        l = server.do_record("finding", f"About to check ages source {time.time()}", "rule", "unit test", "repo:test", [],
                             force=True)
        self.assertEqual((l["ages"], l["ages_source"]), ("source-bound", "kind"))
        new = server.do_supersede(l["id"], "rule v2", None, "unit test", None)
        self.assertEqual(new["ages_source"], "kind", "a supersede that names no class does not make the default a decision")
        server.lesson_classify(new["id"], "durable")
        self.assertEqual(server.get_lesson(new["id"])["ages_source"], "review")
        told = server.do_record("finding", f"About to check told ages {time.time()}", "rule", "unit test", "repo:test", [],
                                force=True, ages="snapshot")
        self.assertEqual(told["ages_source"], "session")
        self.assertEqual(server.do_supersede(told["id"], "rule v2", None, "unit test", None)["ages_source"], "session")

    def test_superseding_a_replaced_id_follows_it_instead_of_forking(self):
        a = server.do_record("finding", f"About to test supersede forks {time.time()}", "v1", "unit test", "repo:test", [],
                             force=True)
        b = server.do_supersede(a["id"], "v2", None, "first change", None)
        c = server.do_supersede(a["id"][:8], "v3", None, "second change, by the old id", None)
        self.assertEqual(server.get_lesson(b["id"], include_hidden=True)["status"], "superseded",
                         "the second change replaces the current version, so only one copy stays active")
        self.assertEqual(server.get_lesson(c["id"])["status"], "active")

    def test_reject_takes_a_short_id(self):
        l = server.do_record("finding", f"About to test reject short id {time.time()}", "dup", "unit test", "repo:test", [],
                             force=True)
        out = server.lesson_reject(l["id"][:8], "duplicate")
        self.assertTrue(out.startswith("Rejected " + l["id"]), out)
        self.assertEqual(server.get_lesson(l["id"], include_hidden=True)["status"], "rejected")

    def test_archive_keeps_a_memory_but_hides_it_until_asked(self):
        # 2026-10-09: an archived memory stays on disk, but the model does not see it by default unless it looks
        # for archived memories on purpose.
        trig = f"About to test archiving a memory zebracorn {time.time()}"
        l = server.do_record("finding", trig, "archived rule text zebracorn", "unit test", "repo:test", [], force=True)
        self.assertTrue(server.lesson_archive(l["id"][:8], "finished project").startswith("Archived " + l["id"]))
        self.assertEqual(server.get_lesson(l["id"], include_hidden=True)["status"], "archived")
        self.assertNotIn(l["id"], [x["id"] for x in server.all_lessons(None, "active", None)],
                         "archived memories leave the active set that session start, injection and the picker read")
        self.assertNotIn(l["id"][:8], server.cosine_recall(trig, ["global"], 8, None, min_score=0.0, count=False).__repr__())
        found = server.lessons_recall(trig, scope="all", archived=True)
        self.assertIn(l["id"], found, "an explicit archive search finds it")
        self.assertIn("ARCHIVED", found)
        self.assertIn(l["id"], server.lessons_list(status="archived", limit=5000))
        server.do_gc(dry_run=False)
        self.assertEqual(server.get_lesson(l["id"], include_hidden=True)["status"], "archived", "gc never removes it")
        self.assertIn("active again", server.lesson_unarchive(l["id"][:8], "needed again"))
        self.assertEqual(server.get_lesson(l["id"])["status"], "active")

    def test_record_nudges_about_a_title_when(self):
        out = server.lesson_record(f"Widget pipeline notes {time.time()}", "rule text", "unit test", kind="finding",
                                   scope="repo:test", force=True, ages="source-bound")
        self.assertIn("Fix before moving on", out)
        self.assertIn("title", out)


class Aging(unittest.TestCase):
    """How a memory can stop being true (`ages`), and what that does to how long it is trusted unconfirmed."""

    def lesson(self, kind="fact", ages=None, confirmed_days=0, **kw):
        ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - confirmed_days * 86400))
        return dict({"id": "abcdef12-0000", "kind": kind, "scope": "repo:x", "trigger": "when", "rule": "do",
                     "confidence": 0.8, "provenance": "observed", "created_at": ts, "last_verified_at": ts,
                     "ages": ages, "tags": []}, **kw)

    def test_the_kind_supplies_a_class_when_the_session_does_not(self):
        self.assertEqual(server.ages_of("fact", None), "snapshot")
        self.assertEqual(server.ages_of("lesson", None), "durable")
        self.assertEqual(server.ages_of("finding", None), "source-bound")
        self.assertEqual(server.ages_of("fact", "durable"), "durable", "what the session says wins over the prior")
        self.assertEqual(server.ages_of("fact", " Snapshot "), "snapshot")
        with self.assertRaises(ValueError):
            server.ages_of("fact", "volatile")

    def test_only_a_class_with_a_window_can_fall_out_of_date(self):
        self.assertIsNone(server.unconfirmed_days(self.lesson("lesson", "durable", confirmed_days=900)))
        self.assertIsNone(server.unconfirmed_days(self.lesson("finding", "historical", confirmed_days=900)),
                          "a measurement from a date cannot stop being true")
        self.assertIsNone(server.unconfirmed_days(self.lesson("fact", "snapshot", confirmed_days=3)),
                          "inside its window it is simply trusted")
        self.assertEqual(server.unconfirmed_days(self.lesson("fact", "snapshot", confirmed_days=20)),
                         20 - server.RECHECK_DAYS["snapshot"])
        self.assertIsNone(server.unconfirmed_days(self.lesson("finding", "source-bound", confirmed_days=20)),
                          "source-bound memories get the longer window")

    def test_a_memory_past_its_window_says_so_where_it_is_read(self):
        text = server.fmt(self.lesson("fact", "snapshot", confirmed_days=40))
        self.assertIn("snapshot, unconfirmed for 40d: re-check before relying on it", text)
        self.assertNotIn("re-check", server.fmt(self.lesson("fact", "snapshot", confirmed_days=2)))
        self.assertIn("a dated result", server.fmt(self.lesson("finding", "historical", confirmed_days=400)))
        self.assertNotIn("None", server.fmt(self.lesson("fact", None, confirmed_days=40)),
                         "a memory recorded before the field existed still names its class")

    def test_the_class_is_stored_and_survives_a_supersede(self):
        l = server.do_record("fact", f"aging round trip {time.time()}", "the box answers on port 1234", "unit test",
                             "repo:test", [], force=True, ages="source-bound", breaks_when="the box is re-addressed")
        self.assertEqual((l["ages"], l["breaks_when"]), ("source-bound", "the box is re-addressed"))
        l2 = server.do_supersede(l["id"], "the box answers on port 4321", None, "moved", None, ages="snapshot")
        self.assertEqual(l2["ages"], "snapshot")
        self.assertEqual(l2["breaks_when"], "the box is re-addressed", "what was not restated is carried over")
        l3 = server.do_supersede(l2["id"], "the box answers on port 4322", None, "no class given", None)
        self.assertEqual(l3["ages"], "snapshot", "a supersede that says nothing does not silently reclassify")

    def test_the_aging_list_holds_what_a_sweep_should_look_at(self):
        old = server.do_record("fact", f"aging sweep {time.time()}", "some drifting fact", "unit test", "repo:test", [],
                               force=True, ages="snapshot")
        server.patch(old["id"], last_verified_at=time.strftime("%Y-%m-%dT%H:%M:%S",
                                                               time.gmtime(time.time() - 90 * 86400)))
        rows = [l for l in server.all_lessons(None, "active", None)
                if server.ages_of(l["kind"], l.get("ages")) not in ("durable", "historical")]
        mine = [l for l in rows if l["id"] == old["id"]]
        self.assertTrue(mine, "a snapshot memory is in the sweep's population")
        self.assertGreater(server.unconfirmed_days(mine[0]), 60)


class StoreRoundTrip(unittest.TestCase):
    """Against the real test collection: record, feedback, supersede."""

    def test_supersede_keeps_what_the_old_version_earned(self):
        l = server.do_record("finding", f"unit test trigger {time.time()}", "unit test rule, first version", "unit test",
                             "repo:test", [], force=True)
        server.do_feedback(l["id"], "helped", "used it")
        new = server.do_supersede(l["id"], "unit test rule, second version", None, "fold in a note", None)
        self.assertAlmostEqual(new["confidence"], 0.65)
        self.assertEqual(new["times_helped"], 1)
        self.assertEqual(server.get_lesson(l["id"])["status"], "superseded")

    def test_supersede_keeps_recalls_so_the_feedback_rate_does_not_jump(self):
        l = server.do_record("finding", f"unit test recalls {time.time()}", "rule v1", "ev", "repo:test", [], force=True)
        server.patch(l["id"], times_recalled=4, times_unused=2, judge_misfit=1)
        server.do_feedback(l["id"], "helped", "used it")
        new = server.do_supersede(l["id"], "rule v2", None, "test", None)
        self.assertEqual((new["times_recalled"], new["times_helped"]), (4, 1))
        self.assertEqual((new["times_unused"], new["judge_misfit"]), (2, 1))

    def test_feedback_on_a_superseded_memory_goes_to_its_replacement(self):
        l = server.do_record("finding", f"unit test forward {time.time()}", "old", "ev", "repo:test", [], force=True)
        new = server.do_supersede(l["id"], "new", None, "test", None)
        server.do_feedback(l["id"], "helped", "used the old id")
        self.assertAlmostEqual(server.get_lesson(new["id"])["confidence"], 0.65)
        self.assertIn("reported against superseded", server.get_lesson(new["id"])["evidence"])
        self.assertAlmostEqual(server.get_lesson(l["id"])["confidence"], 0.5, msg="the dead record is not credited")

    def test_a_padded_short_id_resolves(self):
        l = server.do_record("finding", f"unit test padded {time.time()}", "rule", "ev", "repo:test", [], force=True)
        self.assertEqual(server.resolve_id(l["id"][:8] + "-0000-0000-0000-000000000000"), l["id"])

    def test_the_fallback_can_reach_a_memory_outside_the_session_scopes(self):
        """The selector ranks the whole index and picks across scopes; before 2026-09-19 cosine_recall filtered
        to the session's scopes, so during an outage the fallback could not even consider those memories - the
        gold was unreachable in 18% of real prompts. Scope is a tie-break now, not a gate."""
        marker = f"unit test cross scope {time.time()}"
        l = server.do_record("finding", marker, "the fallback must be able to reach this from another scope",
                             "unit test", "repo:elsewhere", [], force=True)
        try:
            hits = server.cosine_recall(marker, ["repo:test", "global"], 5, None, min_score=0.0, count=False)
            self.assertIn(l["id"], [h["id"] for h in hits],
                          "a memory in repo:elsewhere must still be reachable from a repo:test session")
        finally:
            server.patch(l["id"], status="rejected")     # keep the test collection tidy for later runs

    def test_an_opposite_rule_in_another_scope_is_not_a_duplicate(self):
        """The real refusal, 2026-09-18 18:10: the side-projects rule "do not design for backward compatibility
        here" was rejected because the GLOBAL rule "keep APIs backward compatible" scored 0.923 against it. Same
        situation, opposite instruction, two scopes the user keeps separate - and no threshold separates them,
        because they are genuinely about the same thing. Only a same-scope match may block a write."""
        when = f"changing an API response shape or DTO in a service {time.time()}"
        written = []
        try:
            keep = server.do_record("preference", when, "Keep the API backward compatible: add fields, never "
                                    "repurpose ones a shipped client already reads.", "unit test", "global", [],
                                    force=True)
            written.append(keep)

            opposite = server.do_record("preference", when, "Do not design for backward compatibility here, and "
                                        "do not propose a v2 endpoint to preserve an old shape.", "unit test",
                                        "org:side-projects", [])
            self.assertIsInstance(opposite, dict, "a cross-scope near-match must not refuse the write")
            written.append(opposite)
            self.assertTrue(any(n["id"] == keep["id"][:8] for n in opposite.get("near") or []),
                            "the write goes through, but names what it nearly duplicates so the writer can "
                            "supersede it instead: that hint is how a real cross-scope merge got made")

            same = server.do_record("preference", when, "Keep the API backward compatible: add fields and never "
                                    "repurpose ones a shipped client reads.", "unit test", "global", [])
            self.assertIsInstance(same, list, "a same-scope near-duplicate must still be refused")
        finally:
            for l in written:
                server.patch(l["id"], status="rejected")

    def test_the_writer_sees_what_its_new_memory_is_close_to(self):
        """do_record named near matches but lesson_record never printed them, so on 2026-09-27 a tools-only QC rule
        was saved beside three "read images yourself" rules it was close to, and none was superseded. The reply now
        carries each near match in full with what to do about it, and memories fetched later carry the precedence
        line that makes a current request beat an older memory."""
        when = f"reviewing generated comic panels before they post {time.time()}"
        written = []
        try:
            old = server.do_record("preference", when, "Read every panel yourself at full resolution before it may "
                                   "post.", "unit test", "repo:test", [], force=True)
            written.append(old)
            # another scope, so the same-scope duplicate gate cannot refuse it: this is about what the writer is shown
            out = server.lesson_record(when, "QC is tools only for now: do not read the panels yourself.",
                                       "unit test", kind="preference", scope="repo:test-other")
            self.assertTrue(out.startswith("Recorded "), out[:200])
            written.append(server.get_lesson(out.split()[1]))
            self.assertIn("Similar memories already stored", out)
            self.assertIn(old["id"], out, "the near memory itself must be shown, not just counted")
            self.assertIn("Read every panel yourself", out, "shown in full, so the writer can see the conflict")
            self.assertIn("supersede it now", out)
            self.assertIn(server.PRECEDENCE, server.lessons_get([old["id"]]))
        finally:
            for l in written:
                server.patch(l["id"], status="rejected")

    def test_his_own_words_travel_with_the_rule(self):
        """A one-PR request ("try to use preview env instead of dev to test these changes") became the standing rule
        "test on the preview instead of dev", and a later "deploy to dev" lost to it. Replayed 2026-09-28, storing his
        verbatim words beside the rule cut rules written broader than his words from 4 to 1 in 12 real saves. The words
        are shown wherever the memory is, survive a supersede, and never carry a secret."""
        when = f"testing an llm PR on a deployed environment {time.time()}"
        said = "try to use preview env instead of dev to test these changes API_KEY=abc123secret"
        written = []
        try:
            l = server.do_record("procedure", when, "The preview URL is in the bot's sticky comment.", "unit test",
                                 "repo:test", [], force=True, said=said)
            written.append(l)
            self.assertIn("these changes", l["said"])
            self.assertNotIn("abc123secret", l["said"], "his words are redacted like any other raw prompt text")
            self.assertIn('SAID:  "try to use preview env', server.fmt(l, brief=True), "shown even in the brief form")
            new = server.do_supersede(l["id"], "The preview URL is in github-actions[bot]'s sticky comment.", None,
                                      "unit test", None)
            written.append(new)
            self.assertEqual(new["said"], l["said"], "a supersede that does not pass said keeps the old words")
        finally:
            for x in written:
                server.patch(x["id"], status="rejected")

    def test_delivery_fields_are_validated(self):
        self.assertEqual(server.delivery_fields([r"bash:\bgit push\b"], "before", None),
                         {"on": [r"bash:\bgit push\b"], "on_mode": "before"})
        self.assertEqual(server.delivery_fields([], None, None), {"on": [], "on_mode": ""}, "on=[] clears")
        for bad in ((["push"], "after", None), (["bash:([x"], "after", None), (["bash:x"], "sometimes", None), (None, None, "maybe")):
            with self.assertRaises((ValueError, Exception)):
                server.delivery_fields(*bad)
        with self.assertRaisesRegex(ValueError, "limit is 300"):
            server.delivery_fields(["bash:" + "a" * 300], "before", None)

    def test_every_text_field_is_redacted_on_write(self):
        l = server.do_record("finding", f"unit test redaction {time.time()} API_KEY=abc123secret",
                             "Call it with Authorization: Bearer abcDEF123456xyz", "saw AKIAABCDEFGHIJKLMNOP in a log",
                             "repo:test", [], verify="curl -s http://u:pa55word@localhost:8765/health", force=True)
        try:
            blob = " ".join([l["trigger"], l["rule"], l["evidence"], l["verify"]])
            for secret in ("abc123secret", "abcDEF123456xyz", "AKIAABCDEFGHIJKLMNOP", "pa55word"):
                self.assertNotIn(secret, blob)
        finally:
            server.patch(l["id"], status="rejected")

    def test_approve_only_touches_a_proposed_memory(self):
        l = server.do_record("finding", f"unit test approve {time.time()}", "rule", "ev", "repo:test", [], force=True)
        try:
            out = server.lesson_approve(l["id"], rule="rewritten by approve")
            self.assertIn("not awaiting approval", out)
            self.assertEqual(server.get_lesson(l["id"])["rule"], "rule", "an active memory is not rewritten")
        finally:
            server.patch(l["id"], status="rejected")

    def test_action_and_index_rules_leave_the_start_block(self):
        act = server.do_record("preference", f"unit test on-push {time.time()}", "rule", "ev", "repo:unitact", [], force=True)
        server.patch(act["id"], **server.delivery_fields([r"bash:\bgit push\b"], "before", None))
        idx = server.do_record("preference", f"unit test index {time.time()}", "rule", "ev", "repo:unitact", [], force=True)
        server.patch(idx["id"], load="index")
        full = server.do_record("preference", f"unit test full {time.time()}", "rule", "ev", "repo:unitact", [], force=True)
        sel = server.startup_selection(server.parse_scopes("repo:unitact"))
        shown = {l["id"] for l in sel["kinds"]["preference"][0]}
        self.assertIn(full["id"], shown)
        self.assertNotIn(act["id"], shown)
        self.assertNotIn(idx["id"], shown)
        self.assertIn(idx["id"], {l["id"] for l in sel["index"]})
        self.assertGreaterEqual(sel["actions"], 1)
        new = server.do_supersede(act["id"], "rule v2", None, "test", None)
        self.assertEqual((new.get("on"), new.get("on_mode")), ([r"bash:\bgit push\b"], "before"), "supersede keeps delivery")

    def test_an_id_past_the_first_500_points_still_resolves(self):
        """2026-09-23: with 540 points in the store, all_lessons' default limit of 500 cut the newest ones off the
        id scan, so an active memory answered "no memory with id" to both its prefix and its full id."""
        import inspect
        target = "ff07dd56-0519-45d6-9ad1-ef92716fdce6"
        fake = [{"id": f"{i:08x}-0000-0000-0000-000000000000"} for i in range(600)] + [{"id": target}]
        real = server.all_lessons
        default = inspect.signature(real).parameters["limit"].default
        server.all_lessons = lambda *a, limit=default, **k: fake[:limit]   # honours the real default, as the store does
        try:
            self.assertEqual(server.resolve_id("ff07dd56"), target)
            self.assertEqual(server.resolve_id(target), target)
        finally:
            server.all_lessons = real

    def test_short_ids_resolve(self):
        l = server.do_record("finding", f"unit test short id {time.time()}", "rule", "ev", "repo:test", [], force=True)
        self.assertEqual(server.resolve_id(l["id"][:8]), l["id"])


class Categories(unittest.TestCase):
    """work / project / personal: personal memories exist only while LESSONS_PERSONAL_MEMORIES is on (off by default)."""

    def rec(self, category, **kw):
        return server.do_record("fact", f"unit test category {category} {time.time()}", "rule", "ev", "repo:unitcat", [],
                                force=True, category=category, **kw)

    def test_default_is_work_and_a_bad_category_is_refused(self):
        self.assertEqual(server.do_record("fact", f"unit test default {time.time()}", "rule", "ev", "repo:unitcat", [],
                                          force=True)["category"], "work")
        self.assertEqual(self.rec("project")["category"], "project")
        with self.assertRaises(ValueError):
            self.rec("hobby")

    def test_the_retired_org_personal_scope_is_an_alias_and_side_projects_default_to_project(self):
        self.assertEqual(server.parse_scopes("repo:memex,org:personal"), ["repo:memex", "org:side-projects", "global"])
        l = server.do_record("fact", f"unit test alias {time.time()}", "rule", "ev", "org:personal", [], force=True)
        self.assertEqual((l["scope"], l["category"]), ("org:side-projects", "project"))
        self.assertEqual(server.do_record("fact", f"unit test memex repo {time.time()}", "rule", "ev", "repo:memex", [],
                                          force=True)["category"], "project")
        self.assertEqual(server.do_record("fact", f"unit test explicit {time.time()}", "rule", "ev", "repo:memex", [],
                                          force=True, category="work")["category"], "work", "an explicit category wins")

    def test_memories_recorded_before_categories_read_as_work(self):
        self.assertEqual(server.to_lesson({"id": "x", "metadata": {"kind": "fact"}})["category"], "work")

    def test_off_by_default_and_nothing_is_written(self):
        self.assertFalse(server.PERSONAL_ENABLED, "the test server runs with the shipped default")
        before = len(server.all_lessons(["repo:unitcat"], "any", include_hidden=True))
        with self.assertRaises(server.PersonalOff):
            self.rec("personal")
        with self.assertRaises(server.PersonalOff):
            server.do_note("private reminder", "repo:unitcat", 1, [], category="personal")
        self.assertEqual(len(server.all_lessons(["repo:unitcat"], "any", include_hidden=True)), before)

    def test_turning_it_off_hides_what_was_stored_while_it_was_on(self):
        with mock.patch.object(server, "PERSONAL_ENABLED", True):
            l = self.rec("personal")
            self.assertIn(l["id"], {x["id"] for x in server.all_lessons(["repo:unitcat"])})
            self.assertEqual(server.get_lesson(l["id"])["category"], "personal")
        self.assertNotIn(l["id"], {x["id"] for x in server.all_lessons(["repo:unitcat"])}, "not listed or selectable")
        with self.assertRaises(ValueError):
            server.get_lesson(l["id"])
        self.assertIn(l["id"], {x["id"] for x in server.all_lessons(status="any", limit=5000, include_hidden=True)},
                      "kept in the store (gc still sees it); only hidden")

    def test_a_supersede_cannot_turn_a_memory_personal_while_off(self):
        l = self.rec("work")
        with self.assertRaises(server.PersonalOff):
            server.do_supersede(l["id"], "rule v2", None, "test", None, category="personal")
        self.assertEqual(server.do_supersede(l["id"], "rule v2", None, "test", None)["category"], "work",
                         "a supersede keeps the category")

    def test_the_duplicate_threshold_stays_above_the_noise_band(self):
        """The gate must never refuse two different lessons as one. Measured 2026-09-19 with the vectors
        production stores: the highest-scoring pair of DISTINCT same-scope memories in the store is 0.901, and
        every refusal that ever turned out useful (the writer merged instead of storing a copy) scored 0.949 or
        more. The threshold has to sit between those two numbers, with margin on both sides. Below 0.92 it
        starts refusing distinct lessons again; above 0.945 it starts letting real rewrites through unnamed.
        Re-measure both populations if the embedder ever changes; do not calibrate on supersede pairs, they
        never meet this gate."""
        self.assertGreaterEqual(server.DUPLICATE_SCORE, 0.92,
                                "at or below 0.92 the gate refuses distinct lessons that share a topic")
        self.assertLessEqual(server.DUPLICATE_SCORE, 0.945,
                             "above 0.945 refusals that led to real merges (0.949+) would no longer fire")

    def test_memory_still_arrives_when_the_selector_is_down(self):
        """The prompt path's floor only applies while the selector cannot answer, so it decides whether memory works
        at all without the model. At 0.68 the outage fallback injected something on 6% of 545 real prompts in six
        days; replayed on 472 prompts with production's vectors, 0.55 answers 94% of them and delivers the right
        memory on 41% (0.68: 42% and 24%). The two cosine paths must also agree, or lessons_recall and the prompt
        hook give different answers to the same situation."""
        self.assertEqual(server.STRICT_MIN_SCORE, server.RECALL_MIN_SCORE,
                         "the prompt path and lessons_recall must apply the same cosine floor")
        self.assertLessEqual(server.STRICT_MIN_SCORE, 0.58,
                             "above 0.58 the fallback stops answering most prompts during an outage")
        self.assertFalse(hasattr(server, "GUARDRAIL_MIN_SCORE"), "removed as dead code on 2026-09-19; do not revive")


if __name__ == "__main__":
    unittest.main()


class ListCache(unittest.TestCase):
    """2026-12-09: every hook route read the whole store on each call; ~25 sessions queued 568 of them in 30 minutes
    and every route waited 12 to 25 minutes. The read is cached briefly, one fetch at a time, and dropped on writes."""

    def setUp(self):
        server._LIST_CACHE.clear()
        self.calls = 0

        def get_all(**kw):
            self.calls += 1
            time.sleep(0.05)
            return {"results": []}
        p = mock.patch.object(server.memory, "get_all", side_effect=get_all)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(server._LIST_CACHE.clear)

    def test_repeated_reads_share_one_fetch(self):
        for _ in range(50):
            server.all_lessons(None, "active", None)
        self.assertEqual(self.calls, 1)

    def test_concurrent_reads_wait_for_one_fetch(self):
        import threading
        ts = [threading.Thread(target=server.all_lessons, args=(None, "active", None)) for _ in range(40)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(self.calls, 1, "a burst of hook calls must not start a fetch each")

    def test_a_write_drops_the_cache_but_a_recall_counter_does_not(self):
        server.all_lessons(None, "active", None)
        server.store_changed({"times_recalled"})
        server.all_lessons(None, "active", None)
        self.assertEqual(self.calls, 1)
        server.store_changed({"status", "updated_at"})
        server.all_lessons(None, "active", None)
        self.assertEqual(self.calls, 2)

    def test_entries_expire(self):
        with mock.patch.object(server, "LIST_TTL_S", 0.0):
            server.all_lessons(None, "active", None)
            server.all_lessons(None, "active", None)
        self.assertEqual(self.calls, 2)


class PickerOnlyWhenReallyDown(unittest.TestCase):
    """One slow selection is not an outage (2026-09-21: box up, model loaded, a cold 20 s call asked for a ~100k-token
    picker spawn and stopped the session's next tool call). The spawn is asked for only when the box is marked down
    or the breaker is open."""
    ROWS = [{"id": "aaaaaaaa-0000", "kind": "finding", "scope": "repo:test", "trigger": "deploying the widget"}]

    def block(self, up, open_until, sess):
        box = {"up": up, "reason": "" if up else "no model loaded", "since": 0.0, "outage": 0.0 if up else 123.0}
        with mock.patch.object(server.selector, "box_state", return_value=box), \
                mock.patch.dict(server.selector._breaker, {"fails": 0, "open_until": open_until}), \
                mock.patch.object(server, "outage_shortlist", return_value=list(self.ROWS)), \
                mock.patch.object(server, "write_caller_index", return_value=("/logs/memory-index.md", 7)):
            return server.prompt_outage_block(sess, ["repo:test"], "deploy the widget")

    def test_a_single_missed_call_gets_the_shortlist_and_no_spawn(self):
        out = self.block(True, 0.0, "pk-missed")
        self.assertIn("did not answer this prompt in time", out)
        self.assertIn("`aaaaaaaa`", out)
        self.assertNotIn("spawn the memory picker", out)
        self.assertNotIn("Memory selector is down", out, "the prompt hook keys the forced spawn on that heading")
        self.assertNotIn("pk-missed", server._PICKER_ASKED, "a miss must not use up the once-per-task ask")

    def test_a_box_marked_down_asks_for_the_picker(self):
        self.assertIn(server.PICKER_HEADING, self.block(False, 0.0, "pk-down"))

    def test_an_open_breaker_asks_for_the_picker(self):
        self.assertIn(server.PICKER_HEADING, self.block(True, time.time() + 300, "pk-breaker"))

    def test_no_session_is_ever_offered_a_general_purpose_picker(self):
        # Before 2026-11-21 a domain session was told to spawn general-purpose, and general-purpose
        # pickers ran commands or edited files in 204 of 976 runs (be3eba90). Both paths name only the two picker types.
        plain = self.block(False, 0.0, "pk-plain")
        token = server.REQ_DOMAIN.set("globex")
        try:
            dom = self.block(False, 0.0, "pk-dom")
        finally:
            server.REQ_DOMAIN.reset(token)
        for out in (plain, dom):
            self.assertNotIn("general-purpose", out)
            self.assertIn("Take no other action", out)
            self.assertIn("do not write instructions or a plan", out)
        self.assertIn('subagent_type: "memory-picker"` (if that type', plain)
        self.assertIn('subagent_type: "memory-picker-index"`', dom)
        self.assertIn("memory-index-globex.md", dom, "the domain picker reads its domain's index")
        self.assertNotIn('"memory-picker"`', dom, "the snapshot type serves the shared index, never a domain")


class PickerSnapshot(unittest.TestCase):
    """The picker's index snapshot (a prompt-cache prefix in its agent file) and one delta per live snapshot version:
    a session keeps the agent file it started with, so an old version's delta must stay current too."""

    def setUp(self):
        import tempfile
        self.dir = tempfile.mkdtemp()
        self.p = mock.patch.object(server, "PICKER_DIR", self.dir)
        self.p.start()
        self.lines = [f"{i:08x} [lesson/global] WHEN: w{i} | DO: r{i}" for i in range(10)]

    def tearDown(self):
        self.p.stop()

    def read(self, name):
        with open(os.path.join(self.dir, name)) as fh:
            return fh.read()

    def test_first_call_cuts_a_snapshot_with_an_empty_delta(self):
        ver = server.picker_snapshot(self.lines)
        self.assertIn(self.lines[3], self.read(f"snap-{ver}.md"))
        self.assertIn("0 added or changed, 0 no longer active", self.read(f"delta-{ver}.md"))
        self.assertEqual(server.picker_snapshot(self.lines), ver, "nothing changed: same snapshot")

    def test_small_changes_go_to_the_delta_not_a_new_snapshot(self):
        ver = server.picker_snapshot(self.lines)
        new = self.lines[1:] + ["aaaaaaaa [finding/repo:x] WHEN: new | FOUND: n"]
        new[0] = new[0].replace("r1", "r1 edited")
        self.assertEqual(server.picker_snapshot(new), ver)
        d = self.read(f"delta-{ver}.md")
        self.assertIn("aaaaaaaa [finding/repo:x]", d)
        self.assertIn("r1 edited", d, "an edited line counts as changed")
        self.assertIn("00000000", d.split("No longer active")[1])
        self.assertTrue(d.startswith("# 10 memories now."))

    def test_a_big_delta_cuts_a_new_snapshot_and_keeps_the_old_delta_current(self):
        old = server.picker_snapshot(self.lines)
        with mock.patch.object(server, "PICKER_REFRESH_LINES", 3):
            new_lines = self.lines + [f"b{i:07x} [lesson/global] WHEN: n{i} | DO: n" for i in range(3)]
            new = server.picker_snapshot(new_lines)
        self.assertNotEqual(new, old)
        self.assertIn("0 added or changed", self.read(f"delta-{new}.md"))
        self.assertIn("3 added or changed", self.read(f"delta-{old}.md"), "a running session still reads this one")

    def test_an_old_snapshot_is_pruned_but_never_the_current_one(self):
        old = server.picker_snapshot(self.lines)
        with mock.patch.object(server, "PICKER_REFRESH_S", 0):
            new = server.picker_snapshot(self.lines[:-1])
        past = time.time() - server.PICKER_KEEP_S - 60
        os.utime(os.path.join(self.dir, f"snap-{old}.md"), (past, past))
        os.utime(os.path.join(self.dir, f"snap-{new}.md"), (past, past))
        server.picker_snapshot(self.lines[:-1])
        self.assertFalse(os.path.exists(os.path.join(self.dir, f"snap-{old}.md")))
        self.assertFalse(os.path.exists(os.path.join(self.dir, f"delta-{old}.md")))
        self.assertTrue(os.path.exists(os.path.join(self.dir, f"snap-{new}.md")))


class PickerEveryPrompt(unittest.TestCase):
    """PICKER_EVERY_S=0 (the default since 2026-09-22) asks on every prompt; a positive value is once per task."""

    def test_every_prompt_by_default(self):
        with mock.patch.object(server, "PICKER_EVERY_S", 0.0):
            self.assertTrue(server.picker_due("pe-1", "box-1", "/r@main"))
            self.assertTrue(server.picker_due("pe-1", "box-1", "/r@main"))

    def test_once_per_task_behind_the_knob(self):
        with mock.patch.object(server, "PICKER_EVERY_S", 3600.0):
            self.assertTrue(server.picker_due("pe-2", "box-1", "/r@one"))
            self.assertFalse(server.picker_due("pe-2", "box-1", "/r@one"), "same outage, same place: not again")
            self.assertTrue(server.picker_due("pe-2", "box-1", "/r@two"), "another branch is another task")
            self.assertTrue(server.picker_due("pe-2", "box-2", "/r@two"), "a new outage asks again")


class PickerOnlyWhenSomethingIsNew(unittest.TestCase):
    """Since 2026-10-13, within one repo and branch the picker is asked again only when a close memory is new to the
    session (replayed on 2,277 real spawns: about a third fewer, no rated-useful pick lost)."""

    def test_follow_ups_with_nothing_new_are_not_asked(self):
        # picker_due itself; whether news is computed at all is PICKER_NOVELTY (off by default since 2026-10-15)
        with mock.patch.object(server, "PICKER_EVERY_S", 0.0):
            self.assertTrue(server.picker_due("nv-1", "box-1", "/r@main", ["aaaa1111"]), "first ask of the outage")
            self.assertFalse(server.picker_due("nv-1", "box-1", "/r@main", []), "nothing new: earlier picks hold")
            self.assertTrue(server.picker_due("nv-1", "box-1", "/r@main", ["bbbb2222"]), "a new close memory")
            self.assertTrue(server.picker_due("nv-1", "box-1", "/r@other", []), "another branch is another task")
            self.assertTrue(server.picker_due("nv-1", "box-1", "/r@other", None), "an older hook sends no ids")

    def test_news_needs_words_and_an_unseen_close_memory(self):
        hits = {"results": [{"id": "aaaa1111-x", "score": 0.72}, {"id": "bbbb2222-x", "score": 0.61},
                            {"id": "cccc3333-x", "score": 0.40}]}
        with mock.patch.object(server.memory, "search", return_value=hits):
            self.assertEqual(server.picker_news("do it", set()), [], "a short follow-up never asks")
            self.assertEqual(server.picker_news("now deploy the widget to dev and test it", {"aaaa1111"}), ["bbbb2222"])
            self.assertEqual(server.picker_news("now deploy the widget to dev and test it",
                                                {"aaaa1111", "bbbb2222"}), [])


class Domains(unittest.TestCase):
    """A domain session (Globex work) gets only its domain's memories plus global ones; others see everything."""

    def setUp(self):
        self.p = [mock.patch.object(server, "DOMAINS", {"globex": {"orgs": ["org:globex"]}}),
                  mock.patch.object(server, "_SCOPE_ORGS", {"repo:portal": "org:globex",
                                                             "repo:hobby-app": "org:side-projects"})]
        for x in self.p:
            x.start()
        self.addCleanup(lambda: [x.stop() for x in self.p])

    def test_membership(self):
        self.assertEqual(server.memory_domain("repo:portal"), "globex")
        self.assertEqual(server.memory_domain("org:globex"), "globex")
        self.assertEqual(server.memory_domain("repo:hobby-app"), "")
        self.assertEqual(server.memory_domain("dir:never-seen"), "")

    def test_filter_is_one_way(self):
        rows = [{"scope": s, "id": s} for s in ("repo:portal", "global", "repo:hobby-app", "dir:sketches")]
        ids = lambda r: [l["scope"] for l in r]
        self.assertEqual(ids(server.domain_filter(rows, "globex")), ["repo:portal", "global"])
        self.assertEqual(ids(server.domain_filter(rows, "")), ids(rows), "outside every domain: unchanged")
        self.assertEqual(ids(server.domain_filter(rows, None)), ids(rows), "no header at all: unchanged")

    def test_lessons_get_refuses_another_domain(self):
        lesson = {"id": "aaaa1111-x", "scope": "repo:hobby-app", "kind": "finding", "times_recalled": 0}
        token = server.REQ_DOMAIN.set("globex")
        try:
            with mock.patch.object(server, "resolve_id", return_value="aaaa1111-x"), \
                    mock.patch.object(server, "current_version", side_effect=lambda x: x), \
                    mock.patch.object(server, "get_lesson", return_value=lesson):
                out = server.lessons_get(["aaaa1111"])
        finally:
            server.REQ_DOMAIN.reset(token)
        self.assertIn("belongs to another domain", out)


class ReviewBatch(unittest.TestCase):
    """Weekly review: due = never reviewed, or written / given feedback after its last review; notes never."""

    def test_due_and_order(self):
        def mem(i, created, evidence="", kind="finding"):
            return {"id": i * 4 + "-x", "kind": kind, "created_at": created, "evidence": evidence}
        rows = [mem("aa11", "2026-10-01T00:00:00"),
                mem("bb22", "2026-09-01T00:00:00", "[contradicted 2026-10-12, me] now wrong"),
                mem("cc33", "2026-09-01T00:00:00"),
                mem("dd44", "2026-10-12T00:00:00", kind="note")]
        reviewed = {"aa11aa11": "2026-10-05", "bb22bb22": "2026-10-05", "cc33cc33": "2026-10-05"}
        batch, total = server.select_review(rows, reviewed, 10)
        self.assertEqual([l["id"][:4] for l in batch], ["bb22"], "only the one with feedback after its review")
        batch, total = server.select_review(rows, {}, 2)
        self.assertEqual(([l["id"][:4] for l in batch], total), (["bb22", "aa11"], 3), "newest change first, capped")

    def test_a_failed_monday_is_retried_on_tuesday_and_a_done_week_is_skipped(self):
        import datetime as dt
        tue = dt.date(2026, 10, 20)
        self.assertFalse(server.done_this_week("2026-10-13T19:25:27+00:00", tue), "last week's run: due again")
        self.assertTrue(server.done_this_week("2026-10-19T07:20:00+00:00", tue), "Monday's run finished: skip")
        self.assertTrue(server.done_this_week("2026-10-20T07:20:00+00:00", dt.date(2026, 10, 25)), "through Sunday")
        self.assertFalse(server.done_this_week("2026-10-25T07:20:00+00:00", dt.date(2026, 10, 26)), "new week on Monday")
        self.assertFalse(server.done_this_week(None, tue))
        self.assertFalse(server.done_this_week("garbage", tue))

    def test_weekly_batch_says_not_due_without_opening_a_batch(self):
        st = {"reviewed": {}, "batches": {}, "last_run": server.now()}
        with mock.patch.object(server, "review_state", return_value=st), \
                mock.patch.object(server, "save_review_state") as save:
            out = json.loads(server.lessons_review_batch(cap=5, weekly=True))
        self.assertEqual(out["count"], 0)
        self.assertIn("not_due", out)
        save.assert_not_called()


class CleanupWorklist(unittest.TestCase):
    """The weekly cleanup routine reads a short list instead of every chat (2026-10-13)."""

    def test_recent_contradictions_and_retired_scope_leftovers_are_listed(self):
        def mem(i, scope="repo:x", evidence="", conf=0.5):
            return {"id": i * 4 + "-x", "kind": "finding", "scope": scope, "trigger": "when", "evidence": evidence,
                    "confidence": conf}
        today = server.now_dt().date().isoformat()
        rows = [mem("aa11", evidence=f"[contradicted {today}, me] wrong now"),
                mem("bb22", evidence="[contradicted 2020-01-01, me] long ago"),
                mem("cc33", scope="org:acme"), mem("dd44")]
        review = {"duplicates": [], "low_confidence": [], "stale_facts": [], "awaiting_approval": [], "total_active": 4}
        with mock.patch.object(server, "do_review", return_value=review), \
                mock.patch.object(server, "all_lessons", return_value=rows), \
                mock.patch.object(server, "RETIRED_SCOPES", {"org:acme"}):
            out = server.do_cleanup_worklist()
        self.assertEqual([x["id"] for x in out["contradicted_recently"]], ["aa11aa11"])
        self.assertIn("wrong now", out["contradicted_recently"][0]["report"])
        self.assertEqual([x["id"] for x in out["retired_scope_leftovers"]], ["cc33cc33"])
        self.assertEqual(out["counts"]["contradicted_recently"], 1)


class PromptFallbackCloseMatches(unittest.TestCase):
    """While the selector is down the prompt path delivers every hit within PROMPT_FALLBACK_GAP of the best, up to
    PROMPT_FALLBACK_MAX (2026-09-24 sweep), instead of a fixed three; other callers keep RECALL_MAX_GAP."""

    def fake(self, scores):
        return {"results": [{"id": f"{i:08x}-0000-0000-0000-000000000000", "score": s, "memory": "x",
                             "metadata": {"kind": "finding", "scope": "repo:test", "confidence": 0.5, "status": "active",
                                          "trigger": f"t{i}", "rule": "r"}} for i, s in enumerate(scores)]}

    def run_with(self, scores, **kw):
        with mock.patch.object(server.memory, "search", return_value=self.fake(scores)):
            return server.cosine_recall("q", ["repo:test"], count=False, kind=None, **kw)

    def test_the_gap_and_the_cap_decide(self):
        scores = [0.80, 0.78, 0.76, 0.74, 0.735, 0.73, 0.70]
        close = self.run_with(scores, limit=server.PROMPT_FALLBACK_MAX, max_gap=server.PROMPT_FALLBACK_GAP)
        self.assertEqual(len(close), 5, "six are within 0.07 of the best; the cap keeps five")
        tight = self.run_with([0.80, 0.70, 0.69], limit=server.PROMPT_FALLBACK_MAX, max_gap=server.PROMPT_FALLBACK_GAP)
        self.assertEqual(len(tight), 1, "a clear winner is delivered alone")
        old = self.run_with(scores, limit=3)
        self.assertEqual(len(old), 3, "other callers keep their own limit and RECALL_MAX_GAP")


class BuriedLead(unittest.TestCase):
    """A rule must open with what to do or what is true: the index and the shortlist show only its first chars."""

    def test_background_first_is_flagged_and_an_instruction_first_is_not(self):
        self.assertTrue(server.lead_problem("Measured 2026-09-18 over 16 days of transcripts. Nothing helped."))
        self.assertTrue(server.lead_problem("Since 2026-09-21 the fallback asks for a spawn."))
        self.assertTrue(server.lead_problem("2026-09-15, two tests. The anchor held."))
        self.assertTrue(server.lead_problem("x" * 400 + ". Short tail."))
        self.assertEqual(server.lead_problem("Run pnpm format, typecheck, test and lint before pushing. Detail follows."), "")
        self.assertEqual(server.lead_problem("Never push the memory repo with the work account.\nWhy: ..."), "")
