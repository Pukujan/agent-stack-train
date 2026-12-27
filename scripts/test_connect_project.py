"""A trusted project setup and fresh clone with real Git, a loopback ACS and simulated GitHub."""

from __future__ import annotations

import base64
from contextlib import chdir, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from scripts import test_checkout_start, test_delivery
from stack_service import connect_project as connect, review_hook, review_plan as plan
from stack_service.bridge import Bridge


class ConnectProject(unittest.TestCase):
    def setUp(self):
        base = self.checkout = test_checkout_start.FromDefault()
        self.addCleanup(base.doCleanups)
        base.setUp()
        self.fx = base.fx
        self.home = Path.home()
        self.config = self.home / ".config/acs"
        self.local = self.config / "review.json"
        (self.config / "token").chmod(0o600)
        self.scope = connect.export(self.fx.root, self.home, "codex", "scope")
        self.wording = connect.export(self.fx.root, self.home, "codex", "wording")
        for doc in [self.scope, self.wording]:
            self.assertFalse({"root", "apps", "verifier", "github_user"} & doc.keys())
            self.assertNotIn(str(self.home), json.dumps(doc))
        self.local.unlink()
        self.tip = self.fx.git("rev-parse", "HEAD")
        self.protected = True
        self.clones = self.home / "projects"
        self.clones.mkdir()
        self.use_new_clone("one")
        self.options = [
            "--app",
            "codex",
            "--app",
            "vibe",
            "--reuse-clones",
            "--verifier",
            str(base.case.check),
        ]
        original = plan.checked

        def request(root, program, *args):
            if program == "gh":
                prefix = f"repos/{test_delivery.REPO}/"
                if args[1] == prefix + "branches/main":
                    return json.dumps(
                        {
                            "name": "main",
                            "protected": self.protected,
                            "commit": {"sha": self.tip},
                        }
                    )
                if args[1].startswith(prefix + "contents/"):
                    path = (
                        args[1]
                        .removeprefix(prefix + "contents/")
                        .removesuffix("?ref=" + self.tip)
                    )
                    data = {
                        plan._SCOPE_PATH: self.scope,
                        plan._TEMPLATE_PATH: self.wording,
                    }[path]
                    raw = json.dumps(data).encode()
                    return json.dumps(
                        {
                            "type": "file",
                            "path": path,
                            "encoding": "base64",
                            "size": len(raw),
                            "content": base64.b64encode(raw).decode(),
                        }
                    )
            return original(root, program, *args)

        for module in (plan, connect):
            self.enterContext(patch.object(module, "checked", request))

    def use_new_clone(self, name):
        fx = self.fx
        root = self.clones / name
        fx.git(
            "clone", "--single-branch", "--branch", "main", str(fx.remote), str(root)
        )
        self.checkout.case.root = fx.root = root
        fx.source = root / test_delivery.SOURCE
        fx.git(
            "remote",
            "set-url",
            "origin",
            f"https://github.com/{test_delivery.REPO}.git",
        )
        fx.git("config", "user.email", "reviewer@example.test")
        fx.git("config", "user.name", "Test collaborator")

    def cli(self, args, success=True):
        out, err = io.StringIO(), io.StringIO()
        with chdir(self.fx.root), redirect_stdout(out), redirect_stderr(err):
            code = connect.main(args)
        self.assertNotIn(
            self.checkout.case.session["session_token"], out.getvalue() + err.getvalue()
        )
        self.assertEqual(code, int(not success), err.getvalue())
        if success:
            return json.loads(out.getvalue())
        self.assertEqual(out.getvalue(), "")
        return err.getvalue()

    def enroll(self):
        preview = self.cli(self.options)
        self.assertFalse(self.local.exists())
        self.assertEqual(preview["profile"]["clone_parent"], str(self.clones))
        args = self.options + ["--accept", preview["confirmation"]]
        self.assertEqual(self.cli(args)["enrollment"], "connected")
        self.assertEqual(self.local.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.cli(args)["enrollment"], "already connected")
        self.assertEqual(len(json.loads(self.local.read_text())), 1)
        self.assertEqual(
            self.cli(["--app", "codex", "--check"])["enrollment"], "verified"
        )
        self.assertEqual(self.checkout.case.work.coord()["state"], "available")
        return self.local.read_bytes()

    def test_one_setup_second_clone_ordinary_prompt_from_subfolder_to_one_draft(self):
        self.scope["require"] = ["studio_kit"]
        stored = self.enroll()
        self.use_new_clone("two")

        def event(kind, **kw):
            return review_hook.run(
                {
                    "hook_event_name": kind,
                    "cwd": str(self.fx.source.parent),
                    "session_id": "fresh",
                    "model": "test",
                    **kw,
                },
                "codex",
                required=True,
            )

        brief = event(
            "UserPromptSubmit", prompt="Make station search ignore capitalization."
        )
        self.assertIn(
            "Use public stop names", brief["hookSpecificOutput"]["additionalContext"]
        )
        event("PreToolUse", tool_name="apply_patch")
        self.assertEqual(self.fx.git("branch", "--show-current"), "fix/12-work")
        self.fx.source.write_text(
            "export const normalizeQuery = (s: string) => s.toLowerCase();\n"
        )
        self.assertIn("/pull/40", event("Stop")["systemMessage"])
        self.assertEqual(self.fx.git("rev-parse", "main"), self.tip)
        self.assertEqual((self.fx.pushes, len(self.fx.pulls)), (1, 1))
        self.assertTrue(self.fx.pulls[0]["draft"])
        self.assertEqual(self.local.read_bytes(), stored)

    def test_verified_checkpoints_require_enrollment_and_server_support(self):
        self.scope["checkpoints"] = True
        with patch.dict(self.scope, checkpoints="true"):
            self.cli(self.options, False)
        self.assertIn(
            "dsh", self.cli(self.options + ["--app", "dsh"])["profile"]["apps"]
        )
        send = Bridge.send

        def older(bridge, msg, **kw):
            result = send(bridge, msg, **kw)
            if msg["method"] == "tools/list":
                for tool in result["result"]["tools"]:
                    if tool["name"] == "stack_coordinate_task":
                        tool["inputSchema"]["properties"]["action"]["enum"].remove(
                            "checkpoint"
                        )
            return result

        with patch.object(Bridge, "send", older):
            self.assertIn("cannot save work", self.cli(self.options, False))
        self.assertTrue(self.enroll())
        with patch.object(Bridge, "send", older):
            self.assertIn(
                "cannot save work", self.cli(["--app", "codex", "--check"], False)
            )
        self.scope.pop("checkpoints")
        self.cli(["--app", "codex", "--check"], False)

    def test_stale_preview_or_changed_scope_cannot_grant_more(self):
        confirmation = self.cli(self.options)["confirmation"]
        for override in [
            {"files": ["extra.py"]},
            {"apps": ["gemini"]},
            {"github_user": "sam"},
            {"verifier": "repo.py"},
            {"root": str(self.home)},
            {"command": "run"},
            {"org": "another"},
            {"auto_start": "single-open"},
        ]:
            with self.subTest(override=override), patch.dict(self.scope, override):
                self.cli(self.options + ["--accept", confirmation], False)
                self.assertFalse(self.local.exists())
        self.tip = "f" * 40
        self.cli(self.options + ["--accept", confirmation], False)
        self.assertFalse(self.local.exists())

    def test_changed_project_after_prompt_blocks_before_branch_or_push(self):
        stored = self.enroll()
        self.checkout.start()
        self.scope["files"].append("extra.py")
        with self.assertRaises(PermissionError):
            self.checkout.edit()
        self.assertEqual(self.local.read_bytes(), stored)
        self.assertEqual(self.fx.git("branch", "--show-current"), "main")
        self.assertEqual(self.fx.pushes, 0)
        self.assertEqual(self.checkout.case.work.coord()["state"], "available")

    def test_identity_tool_list_and_protected_branch_must_match(self):
        self.protected = False
        self.assertIn("protected default branch", self.cli(self.options, False))
        self.assertIn("protected default branch", self.cli(["--app", "codex", "--check"], False))
        self.protected = True
        with patch.object(
            Bridge,
            "send",
            return_value={"result": {"tools": [{"name": "stack_start_task"}]}},
        ):
            self.assertIn("claims", self.cli(self.options, False))
        with patch.object(self.fx, "actor", "somebody"):
            self.cli(self.options, False)
        with patch.dict(self.fx.meta, {"permissions": {"push": False}}):
            self.cli(self.options, False)
        self.assertFalse(self.local.exists())

    def test_transfer_and_missing_acs_grant_have_distinct_read_only_diagnostics(self):
        check = ["--app", "codex", "--check"]
        with patch.dict(self.fx.meta, full_name="another/stations"), patch.object(Bridge, "send") as rpc:
            self.assertIn("different repository name", self.cli(check, False))
            rpc.assert_not_called()
        with patch.object(Bridge, "send", return_value={"error": {"code": -32603}}):
            self.assertIn("current repository name", self.cli(check, False))
        with patch.object(Bridge, "project_scope", return_value={}):
            self.assertIn("could not confirm access", self.cli(check, False))
        self.assertIn("local enrollment", self.cli(check, False))
        self.assertEqual(self.fx.pushes, 0)
        self.assertFalse(self.local.exists())

    def test_existing_limits_cannot_be_overwritten(self):
        self.enroll()
        stored = self.local.read_bytes()
        self.scope["auto_start"] = "single-open"
        preview = self.cli(self.options)
        self.assertIn(
            "preserved",
            self.cli(self.options + ["--accept", preview["confirmation"]], False),
        )
        self.assertEqual(self.local.read_bytes(), stored)

    def test_verifier_and_local_policy_are_never_downloaded_or_executed_by_setup(self):
        self.checkout.case.check.write_text("raise SystemExit(42)")
        self.cli(self.options, False)
        self.assertFalse(self.local.exists())
        self.assertEqual(self.fx.pushes, 0)


if __name__ == "__main__":
    unittest.main()
