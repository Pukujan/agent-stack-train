"""Check long tasks without a live GitHub account, a browser or a model provider."""

import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import test_checkout_start
from stack_service import review_hook
from stack_service.bridge import Bridge


class Checkpoints(unittest.TestCase):
    def setUp(self):
        self.task = task = test_checkout_start.FromDefault()
        self.addCleanup(task.doCleanups)
        task.setUp()
        task.profile["checkpoints"] = True
        task.enroll()
        self.fx = task.fx
        self.status = task.case.work.coord
        self.event = task.event
        self.after = lambda: self.event("PostToolUse", tool_name="apply_patch")

    def assert_draft(self, count):
        self.assertEqual((self.fx.pushes, len(self.fx.pulls)), (count, 1))
        self.assertTrue(self.fx.pulls[0]["draft"])
        self.assertEqual(len(self.fx.comments[12]), count)
        self.assertEqual(len(self.fx.comments[5]), count)
        self.assertEqual(
            self.fx.git("rev-list", "--count", "main..HEAD"), str(2 * count)
        )
        self.assertEqual(self.fx.git("rev-parse", "main"), self.fx.start)
        status = self.status()
        self.assertEqual(
            status["draft_handoff"]["draft_head"], self.fx.git("rev-parse", "HEAD")
        )
        self.assertEqual(status["draft_handoff"]["comment_id"], count)
        self.assertEqual(self.fx.git("status", "--porcelain"), "")

    def test_long_task_repeated_verified_edits_no_duplicate_on_retry_or_stop(self):
        self.task.start()
        self.task.edit()
        self.after()
        self.assert_draft(1)
        self.assertEqual(self.status()["state"], "claimed")
        self.after()
        self.assert_draft(1)
        self.event("PreToolUse", tool_name="Edit")
        self.fx.source.write_text(
            self.fx.source.read_text().replace("s.to", "s.trim().to")
        )
        self.after()
        self.assert_draft(2)
        self.assertEqual(self.status()["state"], "claimed")
        self.assertIn("/pull/40", self.event("Stop")["systemMessage"])
        self.assertEqual(self.status()["state"], "released")
        self.assert_draft(2)
        self.assertEqual(self.event("Stop"), {})
        receipt = review_hook.current_receipt(
            self.fx.root, Path.home() / ".local/state/acs-review"
        )
        self.assertEqual(receipt["head"], self.fx.git("rev-parse", "HEAD"))

    def test_failure_to_verify_keeps_work_local_and_next_edit_can_fix_it(self):
        self.task.start()
        self.event("PreToolUse", tool_name="Edit")
        self.fx.source.write_text("unfinished")
        self.assertEqual(self.after(), {})
        self.assertEqual(self.status()["state"], "claimed")
        self.assertEqual(
            (self.fx.pushes, self.fx.git("rev-parse", "HEAD")), (0, self.fx.start)
        )
        with self.assertRaises(RuntimeError):
            self.event("Stop")
        self.task.edit()
        self.after()
        self.assert_draft(1)
        self.event("Stop")

    def test_original_enrollment_keeps_stop_only_behavior(self):
        self.task.profile.pop("checkpoints")
        self.task.enroll()
        self.task.start()
        self.task.edit()
        self.after()
        self.assertEqual(self.fx.pushes, 0)
        self.event("Stop")
        self.assert_draft(1)

    def test_lost_checkpoint_reply_replays_before_next_edit(self):
        send = Bridge.send
        requests = []

        def unreliable(bridge, message, **kw):
            result = send(bridge, message, **kw)
            args = message["params"]["arguments"]
            if args.get("action") == "checkpoint":
                requests.append(args)
                if len(requests) == 1:
                    raise TimeoutError
            return result

        self.task.start()
        self.task.edit()
        with patch.object(Bridge, "send", unreliable):
            with self.assertRaises(TimeoutError):
                self.after()
            self.assert_draft(1)
            self.event("PreToolUse", tool_name="Edit")
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0], requests[1])
        self.assertEqual(self.status()["revision"], 2)
        self.event("Stop")
        self.assert_draft(1)

    def test_stop_resumes_an_interrupted_checkpoint_without_an_extra_push(self):
        self.task.start()
        self.task.edit()
        call = review_hook.GitHubDelivery.__call__

        def interrupt(sink, kind, payload, key):
            result = call(sink, kind, payload, key)
            if kind == "push":
                raise TimeoutError
            return result

        with (
            patch.object(review_hook.GitHubDelivery, "__call__", interrupt),
            self.assertRaises(TimeoutError),
        ):
            self.after()
        self.assertEqual((self.fx.pushes, self.fx.pulls), (1, []))
        self.assertIn("/pull/40", self.event("Stop")["systemMessage"])
        self.assertEqual(self.status()["state"], "released")
        self.assert_draft(1)

    def test_writer_disappears_no_stop_second_user_loads_last_good_revision(self):
        self.task.start()
        self.task.edit()
        self.after()
        self.assert_draft(1)
        prior = self.fx.git("rev-parse", "HEAD")
        self.event("PreToolUse", tool_name="Edit")
        self.fx.source.write_text("unfinished change left on the first machine")
        self.after()
        live = self.status()
        self.assertEqual(live["state"], "claimed")
        self.task.switch_to_maya(prior)
        self.assertIn("previous_review", self.task.start("next"))
        with self.assertRaises(PermissionError):
            self.event("PreToolUse", "next", tool_name="Read")
        with patch.object(
            self.task.case.db, "now", return_value=live["lease_expires_at"] + 1
        ):
            self.assertIn("previous_review", self.task.start("after-expiry"))
            self.event("PreToolUse", "after-expiry", tool_name="Read")
            self.assertEqual(self.fx.git("rev-parse", "HEAD"), prior)
            self.assertIn("toLowerCase", self.fx.source.read_text())
            self.assertNotIn("unfinished change", self.fx.source.read_text())
            self.event("PreToolUse", "after-expiry", tool_name="Edit")
            with self.fx.source.open("a") as f:
                f.write("// checked mixed-case searches\n")
            self.event("PostToolUse", "after-expiry", tool_name="Edit")
            self.assertEqual(self.status()["owner"], "maya")
            self.assertIn(
                "/pull/40", self.event("Stop", "after-expiry")["systemMessage"]
            )
            self.assert_draft(2)
            self.assertIn("maya using Codex", self.fx.pulls[0]["body"])


if __name__ == "__main__":
    unittest.main()
