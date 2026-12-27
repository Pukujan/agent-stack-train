"""Bridge, workspace HTTP boundary and automatic startup contracts. No outbound requests."""

from __future__ import annotations

import base64
import copy
import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import patch
from urllib import request, error

from scripts import check_sandbox_isolation as sandbox
from stack_service.bridge import Bridge, save_sign_in
from stack_service.key_broker import KeyBroker
from stack_service.mcp_server import create_http_server
from stack_service.studio_kit import (
    match_studio_kit_rules,
    studio_kit_ready,
    workflow_routes,
)
from stack_service.workspace_api import handle_workspace_http
from stack_service.workspace_store import AuthorizationError, WorkspaceStore

REPO = "studio/fieldnotes"


def coordination(issue, action="status", revision=None):
    args = {"repo": REPO, "issue_number": issue, "action": action}
    if revision is not None:
        args.update(expected_revision=revision, request_id=f"{action}-{issue}-{revision}")
    return {
        "jsonrpc": "2.0",
        "id": "coordination",
        "method": "tools/call",
        "params": {"name": "stack_coordinate_task", "arguments": args},
    }


class Connection(unittest.TestCase):
    def setUp(self):
        self.store = WorkspaceStore(":memory:")
        self.addCleanup(self.store.close)
        self.store.create_organization("lab", "Lab", "sara")
        self.store.add_project("sara", "lab", REPO)
        self.parent = self.store.create_session(
            "sara", github_access_token="offline-actor", github_scopes="repo"
        )["session_token"]
        self.search = {
            "matches": [
                {
                    "collection": "dev_memory",
                    "content": "Weekly totals only",
                    "title": "decision/weekly",
                    "metadata": {"repo": REPO, "kind": "decision", "status": "current"},
                }
            ]
        }

        def upstream(binding, action, payload):
            self.assertEqual(action, "read")
            return {
                "status": 200,
                "data": {
                    "/capabilities": {"token": {"workspaceId": "test"}},
                    "/graph/query": {"rows": []},
                    "/rag/query": self.search,
                }[payload["path"]],
            }

        self.broker = KeyBroker(self.store, upstream_executor=upstream)
        self.broker.register_binding(
            "sara",
            "lab",
            REPO,
            lane="dev_test",
            target_ref="development",
            allowed_actions=("read",),
            allowed_collections=("dev_memory", "dev_decisions"),
            upstream_secret="offline-placeholder",
        )
        status, issued = handle_workspace_http(
            "POST",
            "/api/workspace/me/mcp-token",
            {"Authorization": "Bearer " + self.parent},
            "{}",
            store=self.store,
            broker=self.broker,
        )
        self.assertEqual(status, 201)
        self.session = issued["token"]
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.server = create_http_server(
            "127.0.0.1",
            0,
            workspace_store=self.store,
            key_broker=self.broker,
            auth_token="",
            studio_kit_dir=self.base,
        )
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = "http://127.0.0.1:" + str(self.server.server_address[1])

    def rpc(self, tool, args, runner="", token=True):
        headers = {"Content-Type": "application/json"}
        if runner:
            headers["X-ACS-Runner-Token"] = runner
        if token:
            headers["Authorization"] = "Bearer " + self.session
        msg = {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": tool, "arguments": {"repo": REPO, **args}},
        }
        req = request.Request(self.url + "/mcp", json.dumps(msg).encode(), headers)
        with request.urlopen(req, timeout=4) as resp:
            raw = resp.read().decode()
            for secret in (self.session, self.parent, "offline-actor", runner):
                if secret:
                    self.assertNotIn(secret, raw)
            return json.loads(raw)["result"]["structuredContent"]

    def test_signin_delegates_only_context_and_stops_on_signout(self):
        self.assertIsNone(self.store.get_session_github_credentials(self.session)[0])

        def github(path, token):
            self.assertEqual(token, "offline-actor")
            if "/issues/" in path:
                return True, {"number": 11, "title": "Review the dashboard"}, ""
            self.assertTrue(path.endswith("?ref=" + "f" * 40))
            return (
                True,
                {
                    "content": base64.b64encode(b"Weekly totals").decode(),
                    "encoding": "base64",
                },
                "",
            )

        with patch("stack_service.mcp_tools._fetch_github_api_json", github):
            out = self.rpc(
                "stack_start_task", {"issue_number": 11, "revision": "f" * 40}
            )
            self.assertEqual(out["project_goal"], "Weekly totals")
            self.assertEqual(out["decisions"][0]["excerpt"], "Weekly totals only")
            self.assertEqual(out["routes"]["design"], "unavailable")
            self.search["matches"][0]["metadata"].pop("status")
            untagged = self.rpc("stack_start_task", {"issue_number": 11, "revision": "f" * 40})
            self.assertEqual(untagged["decisions"], [])
            self.assertEqual(untagged["source_status"]["decisions"], "filtered")
            self.store.revoke_session(self.parent)
            self.assertIsNone(self.store.github_for_startup(self.session))
            self.assertEqual(
                self.rpc("stack_start_task", {})["source_status"]["project_goal"],
                "unconfigured",
            )

    def test_real_session_reconnect_uses_same_account_and_keeps_scoped_memory(self):
        self.store.revoke_session(self.parent)
        head = "b" * 40

        def github(path):
            if path == "user":
                return {"login": "Sara"}
            if path == "repos/" + REPO:
                return {"id": 23, "full_name": REPO, "permissions": {"pull": True}}
            if path == f"repos/{REPO}/issues/11":
                return {"number": 11, "state": "open", "title": "Check weekly totals"}
            self.assertTrue(path.endswith("?ref=" + head))
            text = b"Compare totals" if "PROJECT" in path else b"Test the mobile chart"
            return {"content": base64.b64encode(text).decode(), "encoding": "base64"}

        with (
            patch("stack_service.bridge.project", return_value=(REPO, 11)),
            patch("stack_service.bridge.subprocess.run") as run,
            patch("stack_service.bridge.ENDPOINT", self.url + "/mcp"),
            patch.dict(os.environ, GH_HOST="github.com"),
        ):
            run.return_value.stdout = head
            client = Bridge(self.session, self.base)
            msg = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "stack_start_task", "arguments": {"query": "Improve the chart", "max_tokens": 2500}
            }}
            with patch.object(client, "_github_read", side_effect=github):
                out = client.exchange(msg)["result"]["structuredContent"]
            self.assertEqual(out["source_status"]["github_auth"], "local_account")
            self.assertEqual(out["project_goal"], "Compare totals")
            self.assertEqual(out["pcm_current"], "Test the mobile chart")
            self.assertEqual(out["issue"]["number"], 11)
            self.assertEqual(out["decisions"][0]["excerpt"], "Weekly totals only")
            self.assertFalse(client._owned)
            self.store.revoke_session(self.session)
            with patch.object(client, "_github_read") as read:
                self.assertIn("error", client.exchange(msg))
                read.assert_not_called()

    def test_same_saved_account_one_winner_via_http(self):
        with self.assertRaises(error.HTTPError) as exc:
            self.rpc(
                "stack_coordinate_task",
                {"action": "status", "issue_number": 11},
                token=False,
            )
        self.assertEqual(exc.exception.code, 401)
        claim = {
            "issue_number": 11,
            "action": "claim",
            "expected_revision": 0,
            "request_id": "step",
        }
        replies = [self.rpc("stack_coordinate_task", claim, c * 64) for c in "aba"]
        self.assertEqual([r["owned_by_me"] for r in replies], [True, False, True])
        self.assertTrue(replies[-1]["replayed"])
        self.assertEqual([r["revision"] for r in replies], [1, 1, 1])

    def test_scoped_upstream_mismatch_denies_whole_response(self):
        self.search["matches"].append(
            {"collection": "customer_fixture", "content": "test"}
        )
        with self.assertRaises(AuthorizationError):
            self.broker.execute_brokered(
                self.session,
                "lab",
                REPO,
                payload={
                    "path": "/rag/query",
                    "body": {"query": "week", "filter": {"collection": "dev_memory"}},
                },
            )

    def test_workspace_checks_the_actual_tools_without_claiming_or_issuing_a_session(self):
        from stack_service.mcp_tools import TOOL_DEFINITIONS, TOOL_HANDLERS

        def inspect():
            req = request.Request(
                self.url + "/api/workspace/orgs/lab/projects/" + REPO + "/bindings",
                headers={"Authorization": "Bearer " + self.parent},
            )
            with request.urlopen(req, timeout=3) as response:
                data = json.load(response)
            self.assertNotIn(self.parent, str(data))
            self.assertEqual(data["repo"], REPO)
            return data["review_tools_available"]

        self.assertTrue(inspect())
        with patch.dict(TOOL_HANDLERS, {"stack_coordinate_task": None}):
            self.assertFalse(inspect())
        prior = TOOL_DEFINITIONS[:]
        try:
            TOOL_DEFINITIONS[:] = [d for d in prior if d["name"] != "stack_coordinate_task"]
            self.assertFalse(inspect())
        finally:
            TOOL_DEFINITIONS[:] = prior
        self.assertTrue(inspect())

    def test_routing_requires_readable_rules_and_keeps_editorial_in_draft(self):
        self.assertFalse(studio_kit_ready(self.base))
        with request.urlopen(self.url + "/health", timeout=3) as resp:
            self.assertFalse(json.load(resp)["studio_kit"])
        (self.base / "ux").mkdir()
        (self.base / "ux/SKILL.md").write_text("Make the comparison legible")
        rules = self.base / "ux/rules.json"
        rules.write_text("invalid")
        self.assertFalse(studio_kit_ready(self.base))
        rules.write_text('[{"id":"data","instead":"Label the chart"}]')
        self.assertTrue(studio_kit_ready(self.base))
        kit = match_studio_kit_rules("chart", base_dir=self.base)
        routes = workflow_routes("A blog article and dashboard chart", kit)
        self.assertEqual(routes["design"], "studio-ux")
        self.assertIn("draft only", routes["editorial"])
        self.assertEqual(routes["brand"], "unavailable")
        self.assertNotIn("editorial", workflow_routes("Update commit messages", kit))
        for name in ("octo", "nyc-map-agent"):
            location = self.base / "ux/exemplars" / name
            location.mkdir(parents=True)
            (location / "NOTES.md").write_text("Reference for " + name)
        result = match_studio_kit_rules("Design a transit map", base_dir=self.base)
        self.assertEqual(
            result["references"][0]["notes"], "Reference for nyc-map-agent"
        )
        self.assertNotIn(
            "references", match_studio_kit_rules("Fix backend", base_dir=self.base)
        )

    def test_bridge_renews_only_owned_claims_and_stops_after_loss(self):
        bridge = Bridge(self.session, self.base)
        self.addCleanup(bridge._stop.set)
        state = {
            "owned_by_me": True,
            "lease_expires_at": 1000,
            "revision": 4,
            "repo": REPO,
            "issue_number": 8,
        }
        bridge._track(state)
        with patch.object(
            bridge,
            "send",
            return_value={
                "result": {
                    "structuredContent": {"outcome": "conflict", "owned_by_me": False}
                }
            },
        ) as send:
            bridge._renew()
            bridge._renew()
            send.assert_called_once()
            args = send.call_args.args[0]["params"]["arguments"]
            self.assertEqual(args["expected_revision"], 4)
            self.assertEqual(args["action"], "heartbeat")
            self.assertNotIn("runner", str(args))

    def test_branch_switch_stops_old_renewals_and_reconnect_waits_for_expiry(self):
        def state(client, *args):
            return client.exchange(coordination(*args))["result"]["structuredContent"]

        with (
            patch("stack_service.bridge.ENDPOINT", self.url + "/mcp"),
            patch("stack_service.bridge.project", return_value=(REPO, 11)) as checkout,
            patch.object(self.store, "now", return_value=self.store.now()) as clock,
        ):
            first = Bridge(self.session, self.base)
            self.addCleanup(first._stop.set)
            initial = state(first, 11, "claim", 0)
            clock.return_value += 300
            first._renew()
            active = state(first, 11)
            self.assertEqual(active["lease_expires_at"], initial["lease_expires_at"] + 300)
            checkout.return_value = (REPO, 12)
            clock.return_value += 300
            first._renew()  # The client hasn't sent any foreground request since the switch.
            self.assertEqual(first.target, (REPO, 12))
            self.assertTrue(state(first, 11)["owned_by_me"])  # A read must not reactivate it.
            second = state(first, 12, "claim", 0)
            clock.return_value += 300
            first._renew()
            self.assertEqual(state(first, 12)["lease_expires_at"], second["lease_expires_at"] + 300)
            self.assertEqual(state(first, 11)["lease_expires_at"], active["lease_expires_at"])

            # A new runner using the same saved sign-in cannot inherit the first runner's proof.
            checkout.return_value = (REPO, 11)
            reconnected = Bridge(self.session, self.base)
            self.addCleanup(reconnected._stop.set)
            self.assertFalse(state(reconnected, 11)["owned_by_me"])
            self.assertEqual(state(reconnected, 11, "claim", 1)["outcome"], "conflict")
            clock.return_value = active["lease_expires_at"]
            self.assertTrue(state(reconnected, 11)["reclaimable"])
            retry = coordination(11, "claim", 1)
            retry["params"]["arguments"]["request_id"] = "after-expiry"
            taken = reconnected.exchange(retry)["result"]["structuredContent"]
            self.assertTrue(taken["owned_by_me"])
            self.assertEqual(taken["revision"], 2)
            self.assertFalse(state(first, 11)["owned_by_me"])

    def test_project_switch_stops_status_and_does_not_resume_on_return(self):
        for drift in (("studio/another", 11), None):
            with (
                self.subTest(drift=drift),
                patch("stack_service.bridge.project", return_value=(REPO, 11)) as checkout,
            ):
                bridge = Bridge(self.session, self.base)
                self.addCleanup(bridge._stop.set)
                bridge._track({
                    "repo": REPO, "issue_number": 11, "revision": 3,
                    "owned_by_me": True, "lease_expires_at": 1234,
                })
                with patch.object(bridge, "send") as send:
                    checkout.return_value = drift
                    result = bridge.exchange(coordination(11))
                    self.assertIn("Reconnect", result["error"]["message"])
                    checkout.return_value = (REPO, 11)
                    bridge._renew()
                    send.assert_not_called()
                    self.assertEqual(bridge.headers["X-GitHub-Repo"], REPO)

    def test_status_cannot_restart_an_unconfirmed_heartbeat(self):
        state = {
            "repo": REPO, "issue_number": 11, "revision": 1, "owned_by_me": True,
            "outcome": "renewed", "lease_expires_at": 1000,
        }
        with patch("stack_service.bridge.project", return_value=(REPO, 11)):
            bridge = Bridge(self.session, self.base)
            self.addCleanup(bridge._stop.set)
            for incorrect in (None, {**state, "issue_number": 8}, {**state, "revision": 2}):
                with self.subTest(receipt=incorrect), patch.object(bridge, "send") as send:
                    bridge._track(state)
                    send.return_value = {"result": {"structuredContent": incorrect}}
                    bridge._renew()
                    send.return_value = {"result": {"structuredContent": {**state, "outcome": "status"}}}
                    bridge.exchange(coordination(11))
                    bridge._renew()
                    self.assertEqual(send.call_count, 2)
                    send.return_value = {"result": {"structuredContent": state}}
                    bridge.exchange(coordination(11, "heartbeat", 1))
                    bridge._renew()
                    self.assertEqual(send.call_count, 4)
            with patch.object(bridge, "send", return_value={
                "result": {"structuredContent": {**state, "repo": "studio/other"}},
            }):
                reply = bridge.exchange(coordination(11))
                self.assertIn("error", reply)
                self.assertNotIn("studio/other", str(reply))

    def test_delayed_reply_cannot_reattach_an_old_checkout(self):
        with patch("stack_service.bridge.project", return_value=(REPO, 11)) as checkout:
            bridge = Bridge(self.session, self.base)
            self.addCleanup(bridge._stop.set)
            state = {
                "repo": REPO, "issue_number": 11, "revision": 1,
                "owned_by_me": True, "lease_expires_at": 1000, "outcome": "applied",
            }
            bridge._track(state)
            with patch.object(bridge.http, "open", side_effect=IncompleteRead(b"partial")):
                bridge._renew()
            self.assertFalse(bridge._owned)
            bridge._track(state)

            def delayed_claim(*args, **kwargs):
                checkout.return_value = (REPO, 12)
                bridge._renew()
                return {"result": {"structuredContent": state}}

            with patch.object(bridge, "send", side_effect=delayed_claim) as send:
                bridge.exchange(coordination(11, "claim", 0))
                self.assertFalse(bridge._owned)
                send.assert_called_once()

    def test_no_user_prompt_needed_on_initialize(self):
        revision = "f" * 40
        with (
            patch("stack_service.bridge.project", return_value=(REPO, 11)),
            patch("stack_service.bridge.subprocess.run") as run,
        ):
            run.return_value.stdout = revision
            bridge = Bridge(self.session, self.base)
            self.assertNotEqual(
                bridge.headers["X-ACS-Runner-Token"],
                Bridge(self.session, self.base).headers["X-ACS-Runner-Token"],
            )
            with patch.object(
                bridge,
                "send",
                side_effect=[
                    {"result": {}},
                    {
                        "result": {
                            "structuredContent": {
                                "issue": {"title": "Untrusted title"},
                                "source_status": {"issue": "ok"},
                            }
                        }
                    },
                ],
            ) as send:
                result = bridge.exchange({"method": "initialize"})
                auto = send.call_args_list[-1].args[0]["params"]
                self.assertEqual(
                    auto["arguments"],
                    {"issue_number": 11, "repo": REPO, "revision": revision},
                )
                self.assertEqual(auto["name"], "stack_start_task")
                self.assertNotIn("Untrusted title", str(result))
                self.assertIn("issue", result["result"]["instructions"])


class CheckoutRecovery(unittest.TestCase):
    """A coding app can recover missing context, never grant itself a new project."""

    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"GH_HOST": "github.com"}))
        self.origin = self.enterContext(patch("stack_service.bridge.project", return_value=(REPO, 11)))
        self.sha = "d" * 40
        self.run_git = self.enterContext(patch("stack_service.bridge.subprocess.run"))
        self.run_git.return_value.stdout = self.sha
        self.bridge = Bridge("acs_sess_example_test", Path("/offline"))
        self.actor = "sam"
        self.canonical = REPO
        self.grant = {"handle": "sam", "role": "reviewer", "allowed": True, "repo": REPO, "org_id": "studio"}
        self.ctx = {
            "repo": REPO, "context_revision": self.sha, "github_connected": False,
            "max_tokens": 1800, "harness_access": {"role": "reviewer"},
            "source_status": {"github_auth": "reconnect_required", "issue": "unconfigured",
                              "project_goal": "unconfigured", "pcm_current": "unconfigured", "decisions": "denied"},
            "project_goal": None, "pcm_current": None, "issue": None,
            "studio_kit": {"matched_rules": [], "resources": []},
            "decisions": [], "affected_tasks": [],
            "warnings": ["GitHub context unavailable. Reconnect.", "GitHub issue lookup skipped (unconfigured)",
                         "No memory access"],
        }
        self.reply = {"result": {"structuredContent": self.ctx, "content": []}}
        self.sent = []
        self.reads = []
        self.enterContext(patch.object(self.bridge, "send", side_effect=self.serve))
        self.enterContext(patch.object(self.bridge, "_github_read", side_effect=self.read))

    def serve(self, msg, **kw):
        self.sent.append(copy.deepcopy(msg))
        if msg["method"] == "initialize":
            return {"result": {}}
        if msg["params"]["name"] == "stack_get_governance_and_scope":
            return {"result": {"structuredContent": self.grant}}
        self.assertEqual(msg["params"]["name"], "stack_start_task")
        return self.reply

    def read(self, path):
        self.reads.append(path)
        if path == "user":
            return {"login": self.actor}
        if path == "repos/" + REPO:
            return {"id": 31, "full_name": self.canonical, "permissions": {"pull": True}}
        if path == f"repos/{REPO}/issues/11":
            return {"number": 11, "title": "Compare totals", "state": "open", "body": "acs_sess_example_test"}
        for name, text in (("PROJECT.md", "Fieldnotes"), ("checkpoints/CURRENT.md", "Review chart")):
            if path == f"repos/{REPO}/contents/{name}?ref={self.sha}":
                return {"encoding": "base64", "content": base64.b64encode(text.encode()).decode()}
        self.fail("A local read was outside the checkout")

    def start(self, **args):
        return self.bridge.exchange({"method": "tools/call", "params": {
            "name": "stack_start_task", "arguments": args,
        }})

    def test_automatic_start_and_call_share_scope_without_sending_content(self):
        result = self.bridge.exchange({"method": "initialize"})["result"]
        self.assertIn("project_goal, pcm_current, issue", result["instructions"])
        self.assertNotIn("Fieldnotes", str(result))
        reply = self.start()["result"]
        data = reply["structuredContent"]
        self.assertEqual(data, json.loads(reply["content"][0]["text"]))
        self.assertTrue(data["within_budget"])
        self.assertEqual(data["source_status"]["github_auth"], "local_account")
        self.assertEqual(data["source_status"]["decisions"], "denied")
        self.assertEqual(data["warnings"], ["No memory access"])
        self.assertEqual((data["project_goal"], data["pcm_current"], data["issue"]["number"]),
                         ("Fieldnotes", "Review chart", 11))
        self.assertNotIn("acs_sess_example_test", str(reply))
        self.assertNotIn("Fieldnotes", str(self.sent))
        self.assertFalse(self.ctx["github_connected"])

    def test_other_account_or_transferred_repository_never_supplies_content(self):
        self.actor = "somebody-else"
        self.assertIs(self.start(), self.reply)
        self.assertEqual(self.reads, ["user"])
        self.actor = "sam"
        self.canonical = "new-owner/fieldnotes"
        self.assertIs(self.start(), self.reply)
        self.assertEqual(self.reads, ["user", "user", "repos/" + REPO])

    def test_server_refusals_and_mismatched_requests_stay_unmodified(self):
        for state in ("denied", "not_found_or_inaccessible", "unavailable", "ok"):
            for source in ("project_goal", "pcm_current", "issue"):
                with patch.dict(self.ctx["source_status"], {source: state}):
                    self.assertIs(self.start(), self.reply)
        for args in ({"repo": "other/example"}, {"revision": "e" * 40}, {"issue_number": 3}):
            self.assertIs(self.start(**args), self.reply)
        for changes in ({"allowed": False}, {"role": "owner"}, {"repo": "other/example"}):
            with patch.dict(self.grant, changes):
                self.assertIs(self.start(), self.reply)
        with patch.dict(os.environ, GH_HOST="example.invalid"):
            self.assertIs(self.start(), self.reply)
        self.assertFalse(self.reads)

    def test_access_or_checkout_change_discards_in_flight_reads(self):
        for attr, replies in (
            ("project_scope", [self.grant, {**self.grant, "allowed": False}]),
            ("project_scope", [self.grant, {**self.grant, "org_id": "different"}]),
        ):
            with patch.object(self.bridge, attr, side_effect=replies):
                self.assertIs(self.start(), self.reply)
        self.origin.side_effect = [(REPO, 11), (REPO, 12)]
        self.assertIs(self.start(), self.reply)

    def test_identity_cannot_switch_during_lookup(self):
        for key, value in (("id", 32), ("full_name", "other/project"), ("permissions", {"pull": False})):
            def changed(path):
                data = self.read(path)
                if path == "repos/" + REPO and self.reads.count(path) == 2:
                    data[key] = value
                return data
            self.reads.clear()
            with patch.object(self.bridge, "_github_read", side_effect=changed):
                self.assertIs(self.start(), self.reply)

    def test_missing_checkpoint_preserves_other_facts(self):
        def missing(path):
            if "CURRENT.md" in path:
                raise subprocess.CalledProcessError(1, "gh")
            return self.read(path)
        with patch.object(self.bridge, "_github_read", side_effect=missing):
            data = self.start()["result"]["structuredContent"]
        self.assertEqual(data["source_status"]["pcm_current"], "unavailable")
        self.assertEqual(data["project_goal"], "Fieldnotes")
        self.assertEqual(data["issue"]["number"], 11)
        self.assertIsNone(data["pcm_current"])


class PrivateSignIn(unittest.TestCase):
    def test_sandbox_checks_current_repository_and_actual_user_before_access(self):
        repo = {"full_name": REPO, "private": True, "archived": False, "disabled": False}
        with patch.object(sandbox, "REPO", REPO), patch.object(sandbox.Sandbox, "tool") as tool:
            for info in ({**repo, "full_name": "another/fieldnotes"}, {**repo, "private": False}):
                with patch("subprocess.check_output", return_value=json.dumps(info)), self.assertRaises(RuntimeError):
                    sandbox.Sandbox()
            tool.assert_not_called()
            with patch("subprocess.check_output", side_effect=[json.dumps(repo), '{"login":"Sam"}']):
                self.assertEqual(sandbox.sandbox_actor(REPO), "sam")
            with (
                patch.object(sandbox, "sandbox_actor", return_value="sam"),
                patch.dict(os.environ, ACS_TEST_BINDING_LABEL="test", ACS_TEST_WORKSPACE_SLUG="lab",
                           ACS_TEST_WORKSPACE_NAME="Lab"),
                patch.object(Path, "read_text", return_value="acs_sess_example_test"),
                patch.object(sandbox.Sandbox, "proxy") as proxy,
            ):
                tool.return_value = {
                    "repo": REPO, "handle": "different", "allowed": True, "org_id": "lab",
                    "role": "owner", "octo_bindings": [{
                        "lane": "dev_test", "target_ref": "test",
                        "allowed_collections": ["dev_sandbox_acs_test", "test_*"],
                        "upstream_host": "octodb.design-bakery.com",
                    }],
                }
                with self.assertRaisesRegex(RuntimeError, "Unexpected project binding"):
                    sandbox.Sandbox()
                proxy.assert_not_called()

    def test_only_validated_sign_in_replaces_saved_session(self):
        with (
            tempfile.TemporaryDirectory() as d,
            patch("stack_service.bridge.request.build_opener") as factory,
        ):
            home = Path(d).resolve()
            path = home / ".config/acs/token"
            reply = factory.return_value.open.return_value.__enter__.return_value
            reply.status = 200
            reply.read.return_value = b'{"user":{"handle":"sara"}}'
            save_sign_in("acs_sess_fixture", home)
            self.assertEqual(0o600, path.stat().st_mode & 0o777)
            self.assertEqual(
                "https://acs.design-bakery.com/api/workspace/me",
                factory.return_value.open.call_args.args[0].full_url,
            )
            reply.status = 403
            for raw in ("acs_sess_expired", "invalid"):
                with self.assertRaises(ValueError):
                    save_sign_in(raw, home)
                self.assertEqual("acs_sess_fixture", path.read_text().strip())
            reply.status = 200
            path.unlink()
            target = home / "unrelated"
            target.write_text("unchanged")
            path.symlink_to(target)
            with self.assertRaises(PermissionError):
                save_sign_in("acs_sess_other", home)
            self.assertEqual("unchanged", target.read_text())


if __name__ == "__main__":
    unittest.main()
