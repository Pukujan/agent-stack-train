"""Bridge, workspace HTTP boundary and automatic startup contracts. No outbound requests."""

from __future__ import annotations

import base64
import json
import tempfile
import threading
import unittest
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import patch
from urllib import request, error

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


class PrivateSignIn(unittest.TestCase):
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
