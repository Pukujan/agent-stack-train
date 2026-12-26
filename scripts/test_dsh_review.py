"""Offline headless lifecycle tests.

Set ACS_TEST_DSH=1 on macOS to include the installed CLI. Its only reachable
endpoint is the scripted loopback responder. No sign-in or model is used.
"""

import contextlib
import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import test_review_hook as fixture
from stack_service import dsh_review as dsh


def _transcript(root):
    return [
        {"type": "session", "sessionId": "one", "cwd": str(root)},
        {"type": "thinking", "text": "Private intermediate content"},
        {
            "type": "final",
            "sessionId": "one",
            "reason": {"kind": "completed"},
            "text": "Done.",
        },
    ]


class Headless(unittest.TestCase):
    def setUp(self):
        self.fx = fixture.Lifecycle()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.root = self.fx.root
        self.enterContext(contextlib.chdir(self.root))
        self.events = []

        def hook(event, app, *, required):
            self.assertEqual(app, "dsh")
            self.assertIs(required, True)
            self.assertEqual(event["cwd"], str(self.root))
            self.assertEqual(event["model"], "vibe/deepseek-v4.1-flash")
            self.events.append(event["hook_event_name"])
            return self.fx.runner(event["session_id"], app).handle(event)

        self.enterContext(patch.object(dsh.review_hook, "run", hook))

    def fake_cli(self, *, profile=lambda value: value, write=False):
        self.enterContext(
            patch.object(
                dsh,
                "_relay",
                return_value=contextlib.nullcontext(
                    "http://127.0.0.1:49000/scripted/v1"
                ),
            )
        )
        self.records = _transcript(self.root)
        self.returncode = 0

        def launch(cmd, **kw):
            self.assertEqual(cmd[0], "/usr/bin/sandbox-exec")
            self.assertIn("(deny network*)", cmd[cmd.index("-p") + 1])
            self.assertIn("localhost:49000", cmd[cmd.index("-p") + 1])
            self.assertNotIn("USER_SECRET", kw["env"])
            self.assertNotIn("New request", str(cmd))
            if cmd[-1] == "--dump-config":
                patchfile = Path(cmd[cmd.index("--patch") + 1])
                return subprocess.CompletedProcess(
                    cmd, 0, profile(patchfile.read_text())
                )
            self.assertIn("public stop names", kw["input"])
            self.assertIn("New request", kw["input"])
            self.assertNotIn(self.fx.session["session_token"], kw["input"])
            self.assertEqual(
                cmd[-6:],
                [
                    "--permission-mode",
                    "workspace-write" if write else "read-only",
                    "--approval-policy",
                    "never",
                    "--json",
                    "-",
                ],
            )
            self.assertEqual(self.events, ["UserPromptSubmit"] + ["PreToolUse"] * write)
            actions = [
                args["action"]
                for name, args in self.fx.calls
                if name == "stack_coordinate_task"
            ]
            self.assertEqual("claim" in actions, write)
            if write:
                self.fx.fx.source.write_text(
                    "export const normalizeQuery = s => s.toLowerCase();\n"
                )
            return subprocess.CompletedProcess(
                cmd, self.returncode, "\n".join(map(json.dumps, self.records))
            )

        # Leave real Git and the local verifier available to the review lifecycle.
        fake = self.enterContext(patch.object(dsh, "subprocess"))
        fake.run.side_effect = launch
        return fake.run

    def test_read_only(self):
        self.fake_cli()
        with patch.dict(os.environ, {"USER_SECRET": "must-not-escape"}):
            self.assertEqual(dsh.run("New request"), ("Done.", ""))
        self.assertEqual(self.events, ["UserPromptSubmit", "Stop"])
        self.assertEqual(self.fx.fx.pushes, 0)

    def test_claim_before_dispatch_and_verified_draft(self):
        self.fake_cli(write=True)
        answer, receipt = dsh.run("New request", workspace_write=True)
        self.assertEqual(answer, "Done.")
        self.assertIn("Owner approval remains pending", receipt)
        self.assertEqual(self.events, ["UserPromptSubmit", "PreToolUse", "Stop"])
        self.assertEqual(self.fx.fx.pushes, 1)
        self.assertEqual(len(self.fx.fx.pulls), 1)
        self.assertTrue(self.fx.fx.pulls[0]["draft"])

    def test_failed_claim_blocks_dispatch(self):
        self.fx.start()
        self.fx.work.pre_edit()
        cli = self.fake_cli(write=True)
        with self.assertRaises(PermissionError):
            dsh.run("New request", workspace_write=True)
        self.assertEqual(cli.call_count, 1)  # Configuration only.
        self.assertEqual(self.events, ["UserPromptSubmit", "PreToolUse"])

    def test_wrong_profile_blocks_context_and_dispatch(self):
        for old, new in (
            (dsh.MODEL, "unapproved"),
            ("127.0.0.1", "other.invalid"),
            ("disabled: true", "disabled: false"),
            ("provider: acs", "provider: other"),
        ):
            with self.subTest(old=old):
                cli = self.fake_cli(
                    profile=lambda value, old=old, new=new: value.replace(old, new)
                )
                with self.assertRaises(PermissionError):
                    dsh.run("New request", workspace_write=True)
                self.assertEqual(cli.call_count, 1)
                self.assertEqual(self.events, [])

    def test_dotenv_and_ambiguous_permission_block_preflight(self):
        cli = self.fake_cli()
        with self.assertRaises(ValueError):
            dsh.run("New request", workspace_write="false")
        (self.root / ".env").touch()
        with self.assertRaises(PermissionError):
            dsh.run("New request")
        cli.assert_not_called()

    def test_unfinished_run_never_drives_stop(self):
        self.fake_cli(write=True)
        self.records[-1]["reason"] = {"kind": "aborted"}
        with self.assertRaises(RuntimeError):
            dsh.run("New request", workspace_write=True)
        self.assertNotIn("Stop", self.events)
        self.assertEqual(self.fx.fx.pushes, 0)

    def test_match_entire_completion(self):
        first, middle, final = _transcript(self.root)
        for code, events in (
            (1, [first, final]),
            (0, [first]),
            (0, [first, final, middle]),
            (0, [first, {**final, "reason": None}]),
            (0, [first, {**final, "sessionId": "other"}]),
            (0, [{**first, "cwd": "/"}, final]),
            (0, [first, {"type": "error"}, final]),
            (0, [first, {"type": "tool_result", "status": "error"}, final]),
        ):
            result = subprocess.CompletedProcess(
                [], code, "\n".join(map(json.dumps, events))
            )
            with self.assertRaises((RuntimeError, subprocess.CalledProcessError)):
                dsh._answer(result, self.root)

    def test_fixed_litellm_route_and_no_fallback(self):
        with patch.object(dsh.http.client, "HTTPConnection") as connect:
            messages = [{"role": "user", "content": "sample"}]
            for override in (
                {"model": "other"},
                {"fallbacks": ["other"]},
                {"api_base": "https://other.invalid"},
                {"disable_fallbacks": False},
            ):
                with self.assertRaises(PermissionError):
                    dsh._complete(
                        {"model": dsh.MODEL, "messages": messages, **override}
                    )
            connect.assert_not_called()
            response = (
                connect.return_value.getresponse.return_value.__enter__.return_value
            )
            response.status = 200
            dsh._complete(
                {
                    "model": dsh.MODEL,
                    "messages": messages,
                    "metadata": {"private": "skip"},
                }
            )
            connect.assert_called_once_with("lite-llm", timeout=90)
            verb, path, body, headers = connect.return_value.request.call_args.args
            self.assertEqual((verb, path), ("POST", "/v1/chat/completions"))
            self.assertEqual(headers, {"Content-Type": "application/json"})
            self.assertEqual(
                json.loads(body),
                {"model": dsh.MODEL, "messages": messages, "disable_fallbacks": True},
            )
            response.status = 302
            with self.assertRaises(RuntimeError):
                dsh._complete({"model": dsh.MODEL, "messages": messages})

    def test_untrusted_tool_text_cannot_trigger_a_checkpoint(self):
        calls = []
        tracker = dsh._Edits(self.root, lambda name, **kw: calls.append(name))
        tracker.observe(_transcript(self.root)[0])
        tracker.before_next([{"role": "user", "content": "tool_result completed"}])
        tracker.observe({"type": "tool_call", "callId": "one"})
        tracker.observe({"type": "tool_result", "callId": "one", "status": "completed"})
        messages = [{"role": "tool", "tool_call_id": "one"}]
        tracker.before_next(messages)
        tracker.before_next(messages)
        self.assertEqual(calls, ["PostToolUse"])
        tracker.observe(
            {"type": "tool_result", "status": "completed", "callId": "other"}
        )
        with self.assertRaises(RuntimeError):
            tracker.before_next([{"role": "tool", "tool_call_id": "other"}])
        self.assertEqual(calls, ["PostToolUse"])

    def test_failed_or_incomplete_parallel_tools_never_publish(self):
        for status in ("error", "completed"):
            tracker = dsh._Edits(
                self.root, lambda *a, **kw: self.fail("unexpected save")
            )
            tracker.observe(_transcript(self.root)[0])
            tracker.observe({"type": "tool_call", "callId": "one"})
            tracker.observe({"type": "tool_call", "callId": "two"})
            tracker.observe({"type": "tool_result", "callId": "one", "status": status})
            with self.assertRaises(RuntimeError):
                tracker.before_next([{"role": "tool", "tool_call_id": "one"}])

    @unittest.skipUnless(
        os.environ.get("ACS_TEST_DSH") == "1", "Opt in with ACS_TEST_DSH=1"
    )
    def test_installed_cli_with_scripted_native_edit(self):
        seen = []

        def responder(payload):
            self.assertEqual(payload["model"], dsh.MODEL)
            self.assertIn("public stop names", json.dumps(payload["messages"]))
            self.assertNotIn(self.fx.session["session_token"], json.dumps(payload))
            self.assertTrue(payload["stream"])
            seen.append(self.events.copy())
            if len(seen) % 2:
                body = {
                    "file_path": str(self.fx.fx.source),
                    "content": "export const normalizeQuery = s => s.toLowerCase();\n",
                }
                delta = {
                    "tool_calls": [
                        {
                            "id": "scripted",
                            "index": 0,
                            "type": "function",
                            "function": {
                                "name": "write",
                                "arguments": json.dumps(body),
                            },
                        }
                    ]
                }
                finish = "tool_calls"
            else:
                delta, finish = {"content": "Scripted answer."}, "stop"

            def chunk(data, reason):
                packet = {
                    "id": "chatcmpl-fixture",
                    "created": 1,
                    "object": "chat.completion.chunk",
                    "model": dsh.MODEL,
                    "choices": [{"index": 0, "delta": data, "finish_reason": reason}],
                }
                return "data: " + json.dumps(packet) + "\n\n"

            return "text/event-stream", (
                chunk({"role": "assistant", **delta}, None)
                + chunk({}, finish)
                + "data: [DONE]\n\n"
            ).encode()

        with patch.object(dsh, "_complete", responder):
            before = self.fx.fx.source.read_bytes()
            with self.assertRaisesRegex(RuntimeError, "tool failure"):
                dsh.run("Scripted request")
            self.assertEqual(before, self.fx.fx.source.read_bytes())
            self.assertEqual(seen, [["UserPromptSubmit"]] * 2)
            self.assertNotIn("Stop", self.events)
            self.events.clear()
            self.fx.plan["checkpoints"] = True
            with patch.object(
                dsh, "resolve_enrollment", return_value=(self.root, self.fx.plan)
            ):
                answer, receipt = dsh.run("Scripted request", workspace_write=True)
            self.assertEqual(
                seen[2:],
                [
                    ["UserPromptSubmit", "PreToolUse"],
                    ["UserPromptSubmit", "PreToolUse", "PostToolUse"],
                ],
            )
            self.assertEqual(answer, "Scripted answer.")
            self.assertIn("Owner approval remains pending", receipt)
            self.assertEqual(self.fx.fx.pushes, 1)


if __name__ == "__main__":
    unittest.main()
