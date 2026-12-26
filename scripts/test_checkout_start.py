"""Ordinary prompts in a fresh clone. The ACS server and Git are real, GitHub is simulated."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import test_delivery as delivery
from scripts import test_review_hook
from stack_service import assignment, checkout_start, review_hook, review_plan
from stack_service.bridge import Bridge


def default_enrollment(case, profile):
    """Use a bare file-only remote and a temporary account for all issue lookups."""
    fx = case.fx
    fx.git("branch", "-m", "main")
    fx.git("push", str(fx.remote), "HEAD:refs/heads/main")
    case.enterContext(patch.object(delivery, "BRANCH", "fix/12-work"))
    fx.follow_remote = True
    fx.meta["disabled"] = False
    case.assigned = fx.actor

    def issue(n):
        return {
            "id": n + 1000,
            "number": n,
            "state": "open",
            "repository_url": "https://api.github.com/repos/" + delivery.REPO,
            "parent_issue_url": (
                "https://api.github.com/repos/" + delivery.REPO + "/issues/5"
                if n == 12
                else None
            ),
            "sub_issues_summary": {"total": int(n == 5)},
            "assignees": [{"login": case.assigned}] if case.assigned else [],
            "title": "Station search ignores capitalization",
        }

    def command(root, program, *args):
        if program == sys.executable:
            return delivery.CHECKED(root, program, *args)
        if program == "git":
            if args[0] == "ls-remote" or "fetch" in args:
                args = tuple(str(fx.remote) if a == "origin" else a for a in args)
            return delivery.CHECKED(root, program, *args)
        case.assertEqual((program, args[0]), ("gh", "api"))
        if args[1] == "user":
            return fx.actor
        prefix = "repos/" + delivery.REPO
        case.assertTrue(args[1].startswith(prefix))
        path = args[1].removeprefix(prefix)
        if path == "":
            return json.dumps(fx.meta)
        if path.startswith("/issues?"):
            return json.dumps(
                [issue(12)]
                if "assignee=" + (case.assigned or "none") + "&" in path
                else []
            )
        if path == "/issues/12":
            return json.dumps(issue(12))
        if path == "/issues/12/parent":
            return json.dumps(issue(5))
        if path.startswith("/issues/5/sub_issues?"):
            return json.dumps([issue(12)])
        if path == "/pulls?state=open&per_page=100":
            return json.dumps(fx.pulls)
        if path == "/pulls/40":
            return json.dumps(fx.pulls[0])
        if path.startswith("/issues/comments/"):
            return json.dumps(
                {
                    **fx.comments[12][int(path.split("/")[-1]) - 1],
                    "issue_url": f"https://api.github.com/repos/{delivery.REPO}/issues/12",
                }
            )
        if path == "/pulls/40/reviews?per_page=100&page=1":
            return json.dumps(getattr(fx, "reviews", []))
        if path.startswith("/issues/12/comments?"):
            return json.dumps(fx.comments[12])
        case.fail("Unexpected GitHub call")

    for module in (assignment, checkout_start, review_plan, review_hook):
        case.enterContext(patch.object(module, "checked", command))
    return {
        k: v
        for k, v in profile.items()
        if k not in ("branch", "parent", "slice", "total", "summary", "task", "next")
    } | {"auto_start": "assigned", "branch_prefixes": ["fix/"]}


class FromDefault(unittest.TestCase):
    def setUp(self):
        self.case = test_review_hook.Lifecycle()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.fx = self.case.fx
        self.case.use_local_service()
        self.profile = default_enrollment(self.case, self.case.plan)
        self.enroll()
        self.prompt = "Fix station search so mixed-case names match."

    def enroll(self):
        config = Path.home() / ".config/acs"
        config.mkdir(parents=True, exist_ok=True)
        (config / "token").write_text(self.case.session["session_token"])
        self.profile.update(
            github_user=self.fx.actor, root=str(self.fx.root), apps=["codex"]
        )
        (config / "review.json").write_text(json.dumps([self.profile]))
        (config / "review.json").chmod(0o600)

    def event(self, kind, session="one", **kwargs):
        return review_hook.run(
            {
                "cwd": str(self.fx.root),
                "session_id": session,
                "hook_event_name": kind,
                "model": "fixture",
                **kwargs,
            },
            "codex",
            required=True,
        )

    def start(self, session="one"):
        output = self.event("UserPromptSubmit", session, prompt=self.prompt)
        brief = output["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Use public stop names", brief)
        self.assertNotIn(self.case.session["session_token"], brief)
        return brief

    def edit(self, session="one"):
        self.event("PreToolUse", session, tool_name="apply_patch")
        self.assertEqual(self.fx.git("branch", "--show-current"), "fix/12-work")
        self.fx.source.write_text(
            "export const normalizeQuery = (s: string) => s.toLowerCase();\n"
        )

    def test_question_without_a_tool_makes_no_branch_claim_or_push(self):
        self.start()
        self.event("PreToolUse", tool_name="Read")
        self.assertEqual(self.event("Stop"), {})
        self.assertEqual(self.fx.git("branch", "--show-current"), "main")
        self.assertEqual(self.case.work.coord()["state"], "available")
        self.assertEqual(self.fx.pushes, 0)

    def test_read_only_tool_and_different_issue_never_write(self):
        self.start()
        for mode in ("plan", "read-only"):
            with self.assertRaises(PermissionError):
                self.event("PreToolUse", tool_name="Edit", permission_mode=mode)
        with self.assertRaises(PermissionError):
            self.event("UserPromptSubmit", prompt="Instead fix #36.")
        self.assertEqual(self.fx.git("branch", "--show-current"), "main")
        self.assertEqual(self.case.work.coord()["state"], "available")
        self.edit()
        with self.assertRaises(PermissionError):
            self.event("UserPromptSubmit", prompt="Actually let's do #33.")
        self.assertEqual(self.fx.pushes, 0)

    def test_return_to_default_cannot_forget_a_pending_push(self):
        self.start()
        self.edit()
        original = review_hook.GitHubDelivery.__call__

        def interrupt(sink, kind, payload, key):
            if kind == "push":
                raise TimeoutError
            return original(sink, kind, payload, key)

        with patch.object(review_hook.GitHubDelivery, "__call__", interrupt):
            with self.assertRaises(TimeoutError):
                self.event("Stop")
        head = self.fx.git("rev-parse", "HEAD")
        self.fx.git("switch", "main")
        with self.assertRaises(PermissionError):
            self.event("Stop")
        self.fx.git("switch", "fix/12-work")
        self.assertIn("/pull/40", self.event("Stop")["systemMessage"])
        self.assertEqual(self.fx.git("rev-parse", "HEAD"), head)
        self.assertEqual((self.fx.pushes, len(self.fx.pulls)), (1, 1))

    def test_normal_prompt_two_sessions_and_next_person_resume_one_draft(self):
        self.start()
        self.start("second")
        self.edit()
        with self.assertRaises(PermissionError):
            self.event("PreToolUse", "second", tool_name="Edit")
        self.assertIn("/pull/40", self.event("Stop")["systemMessage"])
        self.assertEqual((self.fx.pushes, len(self.fx.pulls)), (1, 1))
        prior = self.fx.git("rev-parse", "HEAD")
        self.switch_to_maya(prior)
        with patch.dict(
            self.fx.comments[12][0], {"body": "Another person edited the receipt"}
        ):
            with self.assertRaises(PermissionError):
                self.start("third")
        self.assertEqual(self.fx.git("branch", "--show-current"), "main")
        self.assertIn("previous_review", self.start("third"))
        self.assertEqual(self.fx.git("branch", "--show-current"), "main")
        self.event("PreToolUse", "third", tool_name="Read")
        self.assertEqual(self.fx.git("rev-parse", "HEAD"), prior)
        self.assertIn("toLowerCase", self.fx.source.read_text())
        self.event("PreToolUse", "third", tool_name="Edit")
        with self.fx.source.open("a") as f:
            f.write("// additional test\n")
        self.assertIn("/pull/40", self.event("Stop", "third")["systemMessage"])
        self.assertEqual((self.fx.pushes, len(self.fx.pulls)), (2, 1))
        self.assertIn("maya using Codex", self.fx.pulls[0]["body"])
        self.assertEqual(self.fx.pulls[0]["user"]["login"], delivery.ACTOR)

    def switch_to_maya(self, prior):
        self.case.expected_ref = prior
        self.case.db.create_invite(self.fx.actor, "demo", "maya", [delivery.REPO])
        self.fx.actor = self.case.assigned = "maya"
        # A new home with no hooked session, draft branch, local journal or chat.
        machine = Path(tempfile.mkdtemp(dir=self.fx.remote.parent))
        self.enterContext(patch.dict(os.environ, {"HOME": str(machine)}))
        root = machine / "work"
        self.fx.git(
            "clone",
            "--single-branch",
            "--branch",
            "main",
            str(self.fx.remote),
            str(root),
        )
        self.fx.root = self.case.root = root
        self.fx.source = root / delivery.SOURCE
        self.fx.git(
            "remote", "set-url", "origin", f"https://github.com/{delivery.REPO}.git"
        )
        self.fx.git("config", "user.name", "Second writer")
        self.fx.git("config", "user.email", "writer2@example.test")
        self.case.session = self.case.db.create_session(
            "maya", github_access_token="fixture-maya", github_scopes="repo"
        )
        self.enroll()

    def test_reassignment_dirty_checkout_or_unverified_draft_cannot_switch(self):
        self.start()
        self.case.assigned = "another"
        with self.assertRaises(PermissionError):
            self.edit()
        self.case.assigned = self.fx.actor
        self.fx.source.write_text("local edit")
        with self.assertRaises(PermissionError):
            self.edit()
        self.assertEqual(self.fx.source.read_text(), "local edit")
        self.fx.git("restore", delivery.SOURCE)
        self.fx.pulls.append({"head": {"ref": "other/12-existing"}})
        with self.assertRaises(PermissionError):
            self.edit()
        self.assertEqual(self.fx.git("branch", "--show-current"), "main")
        self.assertEqual(self.case.work.coord()["state"], "available")

    def test_lost_claim_response_retries_same_request_and_can_deliver(self):
        self.start()
        original = Bridge.send
        ids = []

        def drop(bridge, request, *args, **kwargs):
            result = original(bridge, request, *args, **kwargs)
            params = request["params"]["arguments"]
            if params.get("action") == "claim":
                ids.append(params["request_id"])
                if len(ids) == 1:
                    raise TimeoutError
            return result

        with patch.object(Bridge, "send", drop):
            with self.assertRaises(TimeoutError):
                self.edit()
            self.assertEqual(self.fx.git("branch", "--show-current"), "main")
            self.edit()
        self.assertEqual([ids[0]] * 2, ids)
        self.assertIn("/pull/40", self.event("Stop")["systemMessage"])
        self.assertEqual(self.fx.pushes, 1)

    def test_no_assignment_unless_policy_allows_single_unassigned(self):
        self.case.assigned = None
        with self.assertRaises(ValueError):
            self.start()
        self.profile["auto_start"] = "single-open"
        self.enroll()
        self.start()
        self.edit()
        self.assertIn("/pull/40", self.event("Stop")["systemMessage"])
