"""Offline ACS access contracts using an isolated store, clock and upstream."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from stack_service.key_broker import DECISION_CONTEXT_QUERY, PROJECT_DECISION_QUERY, KeyBroker
from stack_service.workspace_api import handle_workspace_http
from stack_service.workspace_store import (
    AuthenticationError,
    AuthorizationError,
    ValidationError,
    WorkspaceStore,
)


class AccessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 1_700_000_000
        self.store = WorkspaceStore(":memory:", now_fn=lambda: self.now)
        self.addCleanup(self.store.close)
        self.forwarded = []

        def upstream(binding, action, payload):
            self.forwarded.append((binding["org_id"], action, payload))
            return {"ok": True}

        self.broker = KeyBroker(self.store, upstream_executor=upstream)
        for org, owner in (("north", "anna"), ("south", "ben")):
            self.store.create_organization(org, org.title(), owner)
            self.store.add_project(owner, org, "demo/app")
            for lane in ("dev_test", "prod"):
                self.broker.register_binding(
                    owner, org, "demo/app", lane=lane, target_ref=f"{org}-{lane}",
                    upstream_secret=f"fixture-{org}-{lane}-value",
                    allowed_actions=("read", "write", "edit", "delete"),
                )
        self.store.add_project("anna", "north", "demo/second")
        self.store.create_invite("anna", "north", "admin", ["demo/app"], base_role="admin")
        self.store.create_invite(
            "anna", "north", "sam", ["demo/app", "demo/second"],
            dev_ledger_and_test_data=True, live_app_data=True,
        )
        self.store.create_invite("ben", "south", "sam", ["demo/app"], working_key_lease=True)
        self.tokens = {
            handle: self.store.create_session(handle, default_org_id="north")["session_token"]
            for handle in ("anna", "ben", "admin", "sam")
        }

    def api(self, actor, method, path, body=None, **kwargs):
        headers = {"Authorization": "Bearer " + self.tokens[actor]} if actor else {}
        return handle_workspace_http(
            method, "/api/workspace" + path, headers, json.dumps(body) if body is not None else None,
            store=self.store, broker=self.broker, **kwargs,
        )

    def test_session_creation_requires_verified_identity_by_default(self):
        forged = {"github_handle": "anna", "allow_unverified_session": True}
        status, body = self.api(None, "POST", "/auth/session", forged)
        self.assertEqual(status, 401)
        self.assertNotIn("session_token", body)
        status, body = self.api(
            None, "POST", "/auth/session", {**forged, "github_token": "fixture"},
            github_user_resolver=lambda token: ("sam", None),
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["user"]["handle"], "sam")
        status, body = self.api(None, "POST", "/auth/session", forged, allow_unverified_session=True)
        self.assertEqual(status, 200)
        self.assertEqual(body["user"]["handle"], "anna")

    def test_removal_is_tenant_scoped_and_reinvite_needs_new_leases(self):
        self.assertFalse(self.store.resolve_effective_access("sam", "demo/app")["allowed"])
        north = [self.broker.mint_auto_lease("sam", "north", "demo/app", lane=lane)
                 for lane in ("dev_test", "prod")]
        south = self.broker.mint_auto_lease("sam", "south", "demo/app")
        other_session = self.store.create_session("sam", default_org_id="south")["session_token"]
        with self.assertRaises(AuthorizationError):
            self.broker.execute_brokered(south["lease_token"], "north", "demo/app")

        status, result = self.api("admin", "DELETE", "/orgs/north/members/@Sam")
        self.assertEqual(status, 200)
        self.assertEqual(result, {"org_id": "north", "handle": "sam", "removed": True,
                                  "removed_projects": 2, "revoked_leases": 2, "revoked_invites": 0})
        self.assertEqual(self.api("anna", "DELETE", "/orgs/north/members/sam")[0], 404)
        self.assertIsNone(self.store.resolve_session(self.tokens["sam"])["default_org_id"])
        self.assertEqual(self.store.resolve_session(other_session)["default_org_id"], "south")
        self.assertEqual(self.store.resolve_effective_access("sam", "demo/app")["org_id"], "south")
        for path in ("projects", "team", "audit", "projects/demo/app/reviews"):
            self.assertEqual(self.api("sam", "GET", f"/orgs/north/{path}")[0], 403)
        with self.assertRaises(AuthorizationError):
            self.broker.execute_brokered(self.tokens["sam"], "north", "demo/app")
        with self.assertRaises(AuthorizationError):
            self.broker.mint_auto_lease("sam", "north", "demo/app")
        self.assertFalse(self.forwarded)
        for token in (self.tokens["sam"], south["lease_token"]):
            self.assertTrue(self.broker.execute_brokered(token, "south", "demo/app")["ok"])

        events = self.store.list_audit_events("anna", "north")
        self.assertEqual(events[0]["action"], "member.removed")
        self.assertEqual((events[0]["actor_handle"], events[0]["target"]), ("admin", "sam"))
        self.assertEqual(sum(e["action"] == "lease.revoked" for e in events), 2)
        self.assertNotIn("acs_lease_", json.dumps(events))
        self.assertNotIn("member.removed", json.dumps(self.store.list_audit_events("ben", "south")))

        self.store.create_invite("anna", "north", "sam", ["demo/app"],
                                 dev_ledger_and_test_data=True, live_app_data=True)
        for old in north:
            with self.assertRaises(AuthenticationError):
                self.broker.execute_brokered(old["lease_token"], "north", "demo/app", lane=old["lane"])
        fresh = self.broker.mint_auto_lease("sam", "north", "demo/app")
        self.assertTrue(self.broker.execute_brokered(fresh["lease_token"], "north", "demo/app")["ok"])
        self.assertEqual(self.api("sam", "GET", "/orgs/north/projects/demo/second/decisions")[0], 403)
        self.assertEqual(self.api("sam", "GET", "/orgs/north/team?repo=demo/second")[0], 403)
        self.assertNotIn("demo/second", json.dumps(self.api("sam", "GET", "/orgs/north/team")[1]))

    def test_owner_admin_and_cross_tenant_boundaries(self):
        for actor, target, status in (
            (None, "sam", 401), ("sam", "admin", 403), ("ben", "sam", 403),
            ("admin", "anna", 403), ("anna", "anna", 403), ("admin", "admin", 403),
            ("anna", "ben", 404),
        ):
            with self.subTest(actor=actor, target=target):
                self.assertEqual(self.api(actor, "DELETE", f"/orgs/north/members/{target}")[0], status)
        self.store.create_invite("admin", "north", "pending", ["demo/app"])
        self.store.create_invite("anna", "north", "unrelated", ["demo/app"])
        self.assertEqual(self.api("anna", "DELETE", "/orgs/north/members/admin")[0], 200)
        self.assertFalse(self.store.create_session("pending")["claimed_invites"])
        self.assertEqual(len(self.store.create_session("unrelated")["claimed_invites"]), 1)

    def test_pending_email_invite_cannot_restore_removed_access(self):
        # An old signed-in address can still have an outstanding invitation.
        self.store.create_session("sam", email="sam@example.test", ttl_seconds=1)
        self.now += 1
        for owner, org in (("anna", "north"), ("ben", "south")):
            invitation = self.store.create_invite(owner, org, "sam@example.test", ["demo/app"])
            self.assertEqual(invitation["status"], "pending")
        result = self.store.remove_org_member("anna", "north", "sam")
        self.assertEqual(result["revoked_invites"], 1)
        signin = self.store.create_session("sam", email="sam@example.test")
        self.assertEqual([i["org_id"] for i in signin["claimed_invites"]], ["south"])
        self.assertFalse(self.store.resolve_effective_access("sam", "demo/app", org_id="north")["allowed"])

    def test_audit_failure_rolls_back_entire_removal(self):
        lease = self.broker.mint_auto_lease("sam", "north", "demo/app")
        with patch.object(self.store, "_audit", side_effect=RuntimeError("fixture")), self.assertRaises(RuntimeError):
            self.store.remove_org_member("anna", "north", "sam")
        self.assertEqual(self.store.resolve_session(self.tokens["sam"])["default_org_id"], "north")
        self.assertTrue(self.broker.execute_brokered(lease["lease_token"], "north", "demo/app")["ok"])

    def test_expiry_revocation_and_narrowing_are_permanent(self):
        def update(**opts):
            self.store.set_project_permissions("anna", "north", "demo/app", "sam", **opts)

        def execute(lease, **opts):
            return self.broker.execute_brokered(lease["lease_token"], "north", "demo/app", **opts)

        wide = self.broker.mint_auto_lease("sam", "north", "demo/app")
        update(lease_ttl_seconds=60, lease_actions=["read"], lease_collections=["public"])
        with self.assertRaises(AuthorizationError):
            self.broker.mint_lease("sam", "north", "demo/app", ttl_seconds=61)
        update(lease_ttl_seconds=600, lease_actions=["read", "write"], lease_collections=["*"])
        with self.assertRaises(AuthorizationError):
            execute(wide, action="write")
        with self.assertRaises(AuthorizationError):
            execute(wide, payload={"path": "/rag/documents", "collection": "private"})
        self.now += 59
        self.assertTrue(execute(wide)["ok"])
        self.now += 1
        with self.assertRaises(AuthenticationError):
            execute(wide)
        old = self.broker.mint_auto_lease("sam", "north", "demo/app")
        update(dev_ledger_and_test_data=False)
        update(dev_ledger_and_test_data=True)
        with self.assertRaises(AuthorizationError):
            execute(old)
        fresh = self.broker.mint_auto_lease("sam", "north", "demo/app")
        self.broker.revoke_lease("anna", "north", fresh["lease_id"])
        with self.assertRaises(AuthenticationError):
            execute(fresh)
        short = self.store.create_session("sam", ttl_seconds=1)["session_token"]
        self.now += 1
        with self.assertRaises(AuthenticationError):
            self.store.resolve_session(short)

    def test_deleted_group_cannot_be_claimed_later(self):
        group = self.store.create_scope_group("anna", "north", "Team")
        self.store.create_invite("anna", "north", "newcomer", ["demo/app"], group_id=group["group_id"])
        self.store.delete_scope_group("anna", "north", group["group_id"])
        self.assertEqual(self.store.create_session("newcomer")["claimed_invites"], [])

    def test_read_only_broker_checks_wire_method_and_enforces_real_filter(self):
        token = self.broker.mint_lease("sam", "north", "demo/app", scopes=["read"],
                                       collections=["public"])["lease_token"]

        def read(**payload):
            return self.broker.execute_brokered(token, "north", "demo/app", payload=payload)

        for payload in (
            {"path": "/rag/documents", "method": "POST", "body": {"collection": "public"}},
            {"path": "/rag/documents", "body": {"collection": "public", "title": "New"}},
            {"path": "/rag/documents", "method": "DELETE", "collection": "public"},
            {"path": "/workspaces", "body": {"name": "New"}},
            {"path": "/workspaces/some/keys", "collection": "public"},
            {"path": "/graph/query", "body": {"namespace": "public", "query": "other"}},
            {"path": "/rag/query", "collection": "public", "body": []},
            {"path": "/rag/query", "collection": "public", "body": {"filter": {"collection": "private"}}},
        ):
            with self.subTest(payload=payload), self.assertRaises((AuthorizationError, ValidationError)):
                read(**payload)
        self.assertFalse(self.forwarded)
        read(path="/rag/query", method="POST", collection="public", body={"query": "test"})
        self.assertEqual(self.forwarded[-1][2]["body"]["filter"], {"collection": "public"})
        read(path="/rag/documents", body={"collection": "public"})
        request = self.forwarded[-1][2]
        self.assertEqual((request["method"], request["path"]), ("GET", "/rag/documents?collection=public"))
        self.assertNotIn("body", request)
        read(path="/graph/query", method="POST",
             body={"namespace": "public", "language": "cypher", "query": DECISION_CONTEXT_QUERY})
        bound = self.forwarded[-1][2]["body"]
        self.assertEqual(bound, {
            "namespace": "public", "language": "cypher", "query": PROJECT_DECISION_QUERY,
            "params": {"repo": "demo/app"},
        })
        read(path="/graph/query", method="POST", body=bound)
        self.assertEqual(self.forwarded[-1][2]["body"], bound)
        count = len(self.forwarded)
        for changed in (
            {"params": {"repo": "demo/other"}},
            {"params": {"repo": "demo/app", "extra": "ignored"}},
            {"params": {}},
            {"query": DECISION_CONTEXT_QUERY},
        ):
            with self.subTest(changed=changed), self.assertRaises(AuthorizationError):
                read(path="/graph/query", method="POST", body={**bound, **changed})
        self.assertEqual(len(self.forwarded), count)


if __name__ == "__main__":
    unittest.main(verbosity=2)
