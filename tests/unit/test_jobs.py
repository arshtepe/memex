"""hooks/jobs.py: background jobs go on the session board and a session starting one hears what else runs, once per
change; a completion notice ends the job. Every failure is silent."""
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["LESSONS_HOOK_STATE_DIR"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.join(ROOT, "hooks"))
import jobs  # noqa: E402
import user_prompt  # noqa: E402

BG = {"command": "node comic_reel_v.js lena --full", "description": "Render Lena reel", "run_in_background": True}


def payload(sess="s-1", tid="toolu_1"):
    return {"session_id": sess, "tool_use_id": tid, "cwd": "/d/llm/face-gen"}


class Started(unittest.TestCase):
    def setUp(self):
        jobs.STATE = tempfile.mkdtemp()

    def reply(self, ids):
        return {"others": [f"other in x: job {i} (running 3m)" for i in ids], "ids": ids, "more": 0, "heading": "H:"}

    def test_foreground_commands_are_not_jobs(self):
        with mock.patch.object(jobs, "_post") as post:
            self.assertEqual(jobs.started(payload(), {"command": "ls"}), "")
            post.assert_not_called()

    def test_the_first_sight_of_other_jobs_is_shown(self):
        with mock.patch.object(jobs, "_post", return_value=self.reply(["a"])) as post:
            note = jobs.started(payload(), BG)
        self.assertIn("H:", note)
        self.assertIn("job a", note)
        sent = post.call_args[0][1]
        self.assertEqual(sent["id"], "toolu_1")
        self.assertIn("Render Lena reel", sent["what"])

    def test_the_same_jobs_are_not_shown_twice(self):
        with mock.patch.object(jobs, "_post", return_value=self.reply(["a"])):
            jobs.started(payload(tid="t1"), BG)
            self.assertEqual(jobs.started(payload(tid="t2"), BG), "", "nothing new: no tokens spent")
        with mock.patch.object(jobs, "_post", return_value=self.reply(["a", "b"])):
            self.assertIn("job b", jobs.started(payload(tid="t3"), BG), "a new job is news again")

    def test_nothing_else_running_says_nothing(self):
        with mock.patch.object(jobs, "_post", return_value=self.reply([])):
            self.assertEqual(jobs.started(payload(), BG), "")

    def test_a_server_error_is_silent(self):
        with mock.patch.object(jobs, "_post", side_effect=OSError("down")):
            self.assertEqual(jobs.started(payload(), BG), "")


class Ended(unittest.TestCase):
    NOTICE = ("<task-notification>\n<task-id>b1</task-id>\n<tool-use-id>toolu_9</tool-use-id>\n"
              "<output-file>/tmp/x</output-file>\n<status>{}</status>\n<summary>Background command done</summary>")

    def test_a_final_status_ends_the_job(self):
        for status in ("completed", "failed", "killed"):
            with mock.patch.object(jobs, "_post") as post:
                self.assertTrue(jobs.ended("s", self.NOTICE.format(status)), status)
                self.assertEqual(post.call_args[0][1]["id"], "toolu_9")

    def test_other_notices_leave_jobs_alone(self):
        with mock.patch.object(jobs, "_post") as post:
            self.assertFalse(jobs.ended("s", "<task-notification><summary>Monitor event: x</summary>"))
            self.assertFalse(jobs.ended("s", self.NOTICE.format("running")))
            post.assert_not_called()


class AgentMessages(unittest.TestCase):
    def test_a_subagent_report_is_not_a_new_task(self):
        # 2026-09-28: the picker's own answer arrived as a prompt and asked for another picker spawn
        self.assertTrue(user_prompt.MACHINE.match('<agent-message from="a44d736b"> [Subagent hand-back] ...'))


if __name__ == "__main__":
    unittest.main()
