#!/usr/bin/env python3
"""Offline unit and localhost transport tests for ``stack_service`` (Slices 2 & 3)."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from stack_service import TOOL_NAMES  # noqa: E402
from stack_service.cli import main as cli_main  # noqa: E402
from stack_service.mcp_server import (  # noqa: E402
    create_http_server,
    handle_rpc_message,
    serve_stdio,
)
from stack_service.mcp_tools import (  # noqa: E402
    TOOL_DEFINITIONS,
    redact_secrets,
    stack_audit_health,
    stack_explain_failure,
    stack_file_goal,
    stack_prepare_pr,
    stack_record_decision,
    stack_start_task,
)


@dataclass
class _FakeResponse:
    status: int
    data: Any


class _FakeOctoClient:
    def __init__(self, *, graph_rows: list[dict[str, Any]] | None = None, echo_secret: bool = False) -> None:
        self.key = "sample-octo-token-for-test"
        self.base = "https://octo.invalid/api"
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []
        self._graph_rows = graph_rows or []
        self._echo_secret = echo_secret

    def request(self, method: str, path: str, *, body: dict[str, Any] | None = None, **_: Any) -> _FakeResponse:
        self.calls.append((method, path, body))
        if method == "GET" and path == "/capabilities":
            return _FakeResponse(200, {"token": {"workspaceId": "ws-test-1"}})
        if method == "POST" and path == "/rag/query":
            snippet = "Architectural rule: keep local machines clean after push."
            if self._echo_secret:
                snippet += f" debug={self.key}"
            return _FakeResponse(
                200,
                {
                    "matches": [
                        {
                            "documentId": "doc-dec-1",
                            "title": "decision/disposable-local",
                            "score": 0.94,
                            "text": snippet,
                        }
                    ]
                },
            )
        if method == "POST" and path == "/graph/query":
            return _FakeResponse(200, {"rows": self._graph_rows})
        if method == "POST" and path == "/rag/documents":
            return _FakeResponse(201, {"documentId": "doc-new-99"})
        if method == "POST" and path == "/graph/upsert":
            if (body or {}).get("namespace", "").lower() == "ledger":
                return _FakeResponse(400, {"error": "RESERVED_NAMESPACE"})
            return _FakeResponse(200, {"upserted": True})
        if method == "POST" and "/otel/v1/traces" in path:
            return _FakeResponse(200, {"accepted": 1})
        return _FakeResponse(404, {"error": "unexpected"})


class StackServiceTests(unittest.TestCase):
    def test_exact_six_tool_cap_enforced(self) -> None:
        names = tuple(t["name"] for t in TOOL_DEFINITIONS)
        self.assertEqual(len(TOOL_DEFINITIONS), 6)
        self.assertEqual(names, TOOL_NAMES)

    def test_start_task_enforces_collection_budget_and_redaction(self) -> None:
        fake_octo = _FakeOctoClient(
            graph_rows=[
                {
                    "decisionKey": "dec-1",
                    "decisionTitle": "Disposable local",
                    "taskKey": "task-42",
                    "taskTitle": "Clean cache safely",
                }
            ],
            echo_secret=True,
        )

        def fake_gh(args: list[str], **_: Any) -> tuple[bool, Any, str]:
            return (
                True,
                {
                    "title": "Refine cache cleanup",
                    "state": "open",
                    "body": "Ensure cache cleanup keeps unsaved work safe. " * 20,
                    "labels": [{"name": "enhancement"}],
                    "html_url": "https://github.com/Pukujan/agent-stack-train/issues/42",
                },
                "",
            )

        out = stack_start_task(
            {
                "repo": "Pukujan/agent-stack-train",
                "issue_number": 42,
                "collection": "dev_memory",
                "graph_namespace": "dev_decisions",
                "max_tokens": 350,
            },
            octo_client=fake_octo,
            gh_runner=fake_gh,
        )
        self.assertTrue(out["octo_connected"])
        self.assertTrue(out["github_connected"])
        self.assertTrue(out["within_budget"])
        self.assertLessEqual(out["estimated_tokens"], 350)
        self.assertEqual(out["affected_tasks"][0]["task_key"], "task-42")
        self.assertNotIn("sample-octo-token-for-test", json.dumps(out))

        rag_calls = [c for c in fake_octo.calls if c[1] == "/rag/query"]
        self.assertEqual(rag_calls[0][2]["filter"], {"collection": "dev_memory"})

    def test_start_task_degrades_gracefully_offline(self) -> None:
        def failing_gh(*_: Any, **__: Any) -> tuple[bool, Any, str]:
            return False, None, "offline"

        out = stack_start_task(
            {"repo": "Pukujan/agent-stack-train", "issue_number": 999},
            octo_client=None,
            gh_runner=failing_gh,
        )
        self.assertFalse(out["github_connected"])
        self.assertTrue(out["within_budget"])
        self.assertTrue(out["warnings"])

    def test_file_goal_dry_run_and_validation(self) -> None:
        with self.assertRaises(ValueError):
            stack_file_goal({"repo": "", "goal_title": "X", "goal_body": "Y"})

        out = stack_file_goal(
            {
                "repo": "Pukujan/agent-stack-train",
                "goal_title": "Ship thin CLI",
                "goal_body": "Move shared helpers into one package.",
                "sub_issues": [{"title": "Package CLI"}, {"title": "Add tests"}],
                "milestone": "1.0.15",
                "apply": False,
            }
        )
        self.assertFalse(out["applied"])
        self.assertEqual(out["mode"], "dry_run")
        self.assertEqual(out["plan"]["native_sub_issue_links"], 2)

    def test_prepare_pr_valid_and_invalid(self) -> None:
        good_body = (
            "Add one thin local tool and six hosted workflow assistants so project repos stay small.\n\n"
            "| Field | Notes |\n"
            "| --- | --- |\n"
            "| Opened by | @Pukujan (owner) |\n"
            "| Written by | Claude Code (Opus) |\n"
            "| Proven | Unit tests passed offline |\n"
            "| Assumed | Live server env stays unchanged |\n"
            "| Not done | Hosted rollout |\n"
            "| Feedback wanted | Review tool schemas |\n"
            "| Answers | Refs #52 |\n\n"
            "## Human outcome\nNew checkups take one command.\n\n"
            "## Before and after\n\n| Before | After |\n| --- | --- |\n| Copied files | Thin client |\n\n"
            "## Change and scope\nAdds package and tests.\n\n"
            "## What stays unchanged\nExisting validators stay intact.\n\n"
            "## Verification\nAll offline checks passed.\n\n"
            "<details><summary>Stack bookkeeping</summary>\n\nRefs #52\n\n</details>\n"
        )
        ok_res = stack_prepare_pr({"body": good_body, "branch": "feat/52-thin-cli", "author": "Pukujan"})
        self.assertTrue(ok_res["ok"], ok_res["errors"])

        bad_res = stack_prepare_pr({"body": "## Heading first\nMissing details\n", "branch": "feat/52-thin-cli"})
        self.assertFalse(bad_res["ok"])
        self.assertTrue(bad_res["errors"])

    def test_explain_failure_classifies_change_vs_hiccup(self) -> None:
        out = stack_explain_failure(
            {
                "changed_files": ["stack_service/cli.py"],
                "checks": [
                    {
                        "name": "unit-tests",
                        "conclusion": "failure",
                        "log_excerpt": "AssertionError in stack_service/cli.py line 44",
                    },
                    {
                        "name": "windows-matrix",
                        "conclusion": "timed_out",
                        "log_excerpt": "GitHub runner lost connection (503 service unavailable)",
                    },
                    {
                        "name": "lint",
                        "conclusion": "success",
                        "log_excerpt": "",
                    },
                ],
            }
        )
        self.assertEqual(out["action_required_count"], 1)
        self.assertEqual(out["runner_hiccup_count"], 1)
        by_name = {i["name"]: i for i in out["items"]}
        self.assertEqual(by_name["unit-tests"]["category"], "caused_by_change")
        self.assertEqual(by_name["windows-matrix"]["category"], "likely_runner_hiccup")
        self.assertEqual(by_name["lint"]["category"], "passed")

    def test_record_decision_rejects_reserved_ledger_and_supports_apply(self) -> None:
        with self.assertRaises(PermissionError):
            stack_record_decision(
                {
                    "decision_key": "dec-x",
                    "title": "Bad write",
                    "summary": "Must never touch reserved ledger namespace directly.",
                    "namespace": "ledger",
                    "apply": True,
                },
                octo_client=_FakeOctoClient(),
            )

        dry = stack_record_decision(
            {
                "decision_key": "dec-2",
                "title": "Use 6-tool cap",
                "summary": "Keep MCP tool count fixed at six.",
                "affected_tasks": [{"key": "task-1", "title": "Update client"}],
                "apply": False,
            }
        )
        self.assertFalse(dry["applied"])
        self.assertEqual(len(dry["plan"]["graph"]["edges"]), 1)

        fake_octo = _FakeOctoClient()
        applied = stack_record_decision(
            {
                "decision_key": "dec-2",
                "title": "Use 6-tool cap",
                "summary": "Keep MCP tool count fixed at six.",
                "affected_tasks": [{"key": "task-1", "title": "Update client"}],
                "apply": True,
            },
            octo_client=fake_octo,
        )
        self.assertTrue(applied["applied"])
        self.assertEqual(applied["document_id"], "doc-new-99")
        self.assertEqual(applied["affected_task_keys"], ["task-1"])

    def test_audit_health_local_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            (tmp_path / "AGENTS.md").write_text("Short instructions\n", encoding="utf-8")
            out = stack_audit_health({"mode": "local", "path": str(tmp_path), "include_cache": False})
            self.assertEqual(out["over_budget_count"], 0)
            self.assertEqual(out["audits"][0]["name"], tmp_path.name)

    def test_stdio_transport_roundtrip(self) -> None:
        requests = "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "stack_explain_failure",
                            "arguments": {"checks": [{"name": "ci", "conclusion": "success"}]},
                        },
                    }
                ),
            ]
        ) + "\n"
        out_buf = io.StringIO()
        code = serve_stdio(io.StringIO(requests), out_buf)
        self.assertEqual(code, 0)
        lines = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
        self.assertEqual([r["id"] for r in lines], [1, 2, 3])
        self.assertEqual(len(lines[1]["result"]["tools"]), 6)
        self.assertFalse(lines[2]["result"]["isError"])

    def test_http_transport_auth_health_and_tool_call(self) -> None:
        server = create_http_server("127.0.0.1", 0, auth_token="bearer-secret-for-test")
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["tools"], 6)

            unauth_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/mcp",
                data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(unauth_req, timeout=5)
            self.assertEqual(ctx.exception.code, 401)

            auth_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/mcp",
                data=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer bearer-secret-for-test",
                },
                method="POST",
            )
            with urllib.request.urlopen(auth_req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                rpc = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(len(rpc["result"]["tools"]), 6)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_cli_status_and_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_buf = io.StringIO()
            old_stdout = sys.stdout
            try:
                sys.stdout = out_buf
                rc = cli_main(["status", "--path", tmp, "--json"])
            finally:
                sys.stdout = old_stdout
            self.assertEqual(rc, 0)
            parsed = json.loads(out_buf.getvalue())
            self.assertFalse(parsed["startup_budget"]["over_budget"])

            rc_budget = cli_main(["budget", "local", tmp])
            self.assertEqual(rc_budget, 0)

    def test_redact_secrets_scrubs_octo_patterns(self) -> None:
        raw = {"msg": "failed using octo_live_ws_abcdef1234567890"}
        cleaned = redact_secrets(raw)
        self.assertEqual(cleaned["msg"], "failed using [REDACTED_OCTO_KEY]")

    def test_unknown_tool_returns_jsonrpc_error(self) -> None:
        resp = handle_rpc_message(
            {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "extra_tool"}}
        )
        assert resp is not None
        self.assertIn("error", resp)


if __name__ == "__main__":
    unittest.main()
