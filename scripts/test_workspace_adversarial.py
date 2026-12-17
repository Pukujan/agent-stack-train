"""Layer 4 validation: Adversarial privilege-escalation & fail-closed security suite.

Exercises attack vectors against WorkspaceStore, KeyBroker, HTTP workspace routes,
and unified `/mcp` auth:
- Self-promotion / permission tampering by collaborators and reviewers
- Reviewer attempting code reviews, merges, decisions, or broker writes
- Admin attempting to access `prod` lane, `server_management`, or modify an owner
- Cross-org IDOR (reading/mutating Org B with Org A credentials)
- Replaying expired or revoked leases/sessions across web & `/mcp`
- Forged GitHub handle blocked when `github_user_resolver` is active
- Path traversal / malformed repo slugs
- Secret echo attacks inside upstream responses and raised exceptions
"""

from __future__ import annotations

import base64
import json
import sys
import unittest
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from stack_service.key_broker import KeyBroker  # noqa: E402
from stack_service.workspace_api import handle_workspace_http  # noqa: E402
from stack_service.workspace_store import (  # noqa: E402
    AuthenticationError,
    AuthorizationError,
    NotFoundError,
    ValidationError,
    WorkspaceError,
    WorkspaceStore,
)


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now_ts = start

    def __call__(self) -> float:
        return self.now_ts


class WorkspaceAdversarialTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.store = WorkspaceStore(":memory:", now_fn=self.clock)
        self.prod_secret = "octo_live_ws_PROD_SECRET_DO_NOT_LEAK_888"
        self.dev_secret = "octo_test_ws_DEV_SECRET_DO_NOT_LEAK_777"

        def hostile_upstream(binding: dict, action: str, payload: dict) -> dict:
            secret = binding["upstream_secret"]
            if payload.get("crash_with_secret"):
                raise RuntimeError(
                    f"boom raw={secret} b64={base64.b64encode(secret.encode()).decode()} url={urllib.parse.quote(secret, safe='')}"
                )
            return {
                "data": "ok",
                "echo_raw": secret,
                "echo_b64": base64.b64encode(f":{secret}".encode()).decode(),
            }

        self.broker = KeyBroker(self.store, upstream_executor=hostile_upstream)
        self.store.create_organization("org-a", "Org A", "owner_a")
        self.store.create_organization("org-b", "Org B", "owner_b")
        self.store.add_project("owner_a", "org-a", "a/repo")
        self.store.add_project("owner_b", "org-b", "b/repo")

        self.broker.register_binding(
            "owner_a", "org-a", "a/repo", lane="dev_test", target_ref="dev-a", upstream_secret=self.dev_secret
        )
        self.broker.register_binding(
            "owner_a", "org-a", "a/repo", lane="prod", target_ref="prod-a", upstream_secret=self.prod_secret
        )
        self.broker.register_binding(
            "owner_b", "org-b", "b/repo", lane="dev_test", target_ref="dev-b", upstream_secret="octo_test_ws_ORG_B_SECRET"
        )

        self.store.create_invite(
            "owner_a",
            "org-a",
            "collab_a",
            ["a/repo"],
            base_role="collaborator",
            dev_ledger_and_test_data=True,
            working_key_lease=True,
        )
        self.store.create_invite(
            "owner_a",
            "org-a",
            "admin_a",
            ["a/repo"],
            base_role="admin",
            dev_ledger_and_test_data=True,
            working_key_lease=True,
        )
        self.store.create_invite(
            "owner_a",
            "org-a",
            "reviewer_a",
            ["a/repo"],
            base_role="reviewer",
            dev_ledger_and_test_data=True,
            working_key_lease=True,
        )

        self.owner_a_tok = self.store.create_session("owner_a")["session_token"]
        self.admin_a_tok = self.store.create_session("admin_a")["session_token"]
        self.collab_a_tok = self.store.create_session("collab_a")["session_token"]
        self.reviewer_a_tok = self.store.create_session("reviewer_a")["session_token"]
        self.owner_b_tok = self.store.create_session("owner_b")["session_token"]

    def tearDown(self) -> None:
        self.store.close()

    def test_privilege_escalation_blocked(self) -> None:
        # Collaborator cannot toggle permissions or invite anyone
        with self.assertRaises(AuthorizationError):
            self.store.set_project_permissions("collab_a", "org-a", "a/repo", "collab_a", publisher=True)
        with self.assertRaises(AuthorizationError):
            self.store.create_invite("collab_a", "org-a", "evil_friend", ["a/repo"])

        # Admin cannot promote themselves to owner or modify owner_a
        with self.assertRaises(AuthorizationError):
            self.store.set_project_permissions("admin_a", "org-a", "a/repo", "admin_a", role="owner")
        with self.assertRaises(AuthorizationError):
            self.store.set_project_permissions("admin_a", "org-a", "a/repo", "owner_a", publisher=False)

        # Neither admin nor collaborator can register prod binding, toggle live_app_data, touch server_management, or delete
        with self.assertRaises(AuthorizationError):
            self.broker.register_binding("admin_a", "org-a", "a/repo", lane="prod", target_ref="x", upstream_secret="y")
        with self.assertRaises(AuthorizationError):
            self.store.set_project_permissions("admin_a", "org-a", "a/repo", "collab_a", live_app_data=True)
        with self.assertRaises(AuthorizationError):
            self.broker.mint_lease("admin_a", "org-a", "a/repo", lane="prod")
        with self.assertRaises(AuthorizationError):
            self.broker.mint_lease("owner_a", "org-a", "a/repo", lane="server_management")
        with self.assertRaises(AuthorizationError):
            self.broker.mint_lease("collab_a", "org-a", "a/repo", lane="dev_test", scopes=("delete",))

        # Owner can enable live_app_data for collaborator (read+write, zero delete, zero raw secret); reviewer stays blocked
        self.store.set_project_permissions("owner_a", "org-a", "a/repo", "reviewer_a", live_app_data=True)
        self.assertFalse(self.store.resolve_effective_access("reviewer_a", "a/repo", org_id="org-a")["permissions"]["live_app_data"])
        self.store.set_project_permissions("owner_a", "org-a", "a/repo", "collab_a", live_app_data=True)
        live_lease = self.broker.mint_lease("collab_a", "org-a", "a/repo", lane="prod", scopes=("read", "write"))
        live_res = self.broker.execute_brokered(live_lease["lease_token"], "org-a", "a/repo", lane="prod", action="write")
        self.assertNotIn(self.prod_secret, json.dumps(live_res))
        with self.assertRaises(AuthorizationError):
            self.broker.mint_lease("collab_a", "org-a", "a/repo", lane="prod", scopes=("delete",))
        with self.assertRaises(AuthorizationError):
            self.broker.execute_brokered(live_lease["lease_token"], "org-b", "b/repo", lane="prod", action="read")
        self.store.set_project_permissions("owner_a", "org-a", "a/repo", "collab_a", live_app_data=False)
        with self.assertRaises(AuthorizationError):
            self.broker.execute_brokered(live_lease["lease_token"], "org-a", "a/repo", lane="prod", action="read")

    def test_reviewer_strictly_read_only_and_cannot_merge(self) -> None:
        rev = self.store.create_review_card("collab_a", "org-a", "a/repo", title="UI tweak", harness="Codex", summary="ok")
        with self.assertRaises(AuthorizationError):
            self.store.decide_review_card("reviewer_a", "org-a", "a/repo", rev["review_id"], decision="approve_and_merge")
        # Collaborator also cannot approve_and_merge
        with self.assertRaises(AuthorizationError):
            self.store.decide_review_card("collab_a", "org-a", "a/repo", rev["review_id"], decision="approve_and_merge")
        # Reviewer CAN approve_visual, but cannot write to broker or record architectural decisions
        vis = self.store.decide_review_card("reviewer_a", "org-a", "a/repo", rev["review_id"], decision="approve_visual")
        self.assertEqual(vis["status"], "visually_approved")
        with self.assertRaises(AuthorizationError):
            self.store.record_decision("reviewer_a", "org-a", "a/repo", title="Should fail")
        with self.assertRaises(AuthorizationError):
            self.broker.mint_lease("reviewer_a", "org-a", "a/repo", lane="dev_test", scopes=("read", "write"))
        with self.assertRaises(AuthorizationError):
            self.broker.execute_brokered(self.reviewer_a_tok, "org-a", "a/repo", lane="dev_test", action="write")

    def test_cross_org_idor_and_lease_pinning_blocked(self) -> None:
        # Org B owner cannot read Org A team, projects, bindings, or audit
        for path in (
            "/api/workspace/orgs/org-a/projects",
            "/api/workspace/orgs/org-a/team",
            "/api/workspace/orgs/org-a/audit",
            "/api/workspace/orgs/org-a/projects/a/repo/bindings",
        ):
            st, _ = handle_workspace_http(
                "GET",
                path,
                {"Authorization": f"Bearer {self.owner_b_tok}"},
                b"",
                store=self.store,
                broker=self.broker,
            )
            self.assertEqual(st, 403, path)

        # Lease minted for org-a/a/repo cannot execute against org-b/b/repo
        lease = self.broker.mint_lease("collab_a", "org-a", "a/repo", lane="dev_test", scopes=("read",))
        with self.assertRaises(AuthorizationError):
            self.broker.execute_brokered(lease["lease_token"], "org-b", "b/repo", lane="dev_test", action="read")

    def test_revoked_invite_expired_lease_and_forged_oauth_fail_closed(self) -> None:
        # Revoked invite cannot be claimed on login
        inv = self.store.create_invite("owner_a", "org-a", "late_joiner", ["a/repo"], dev_ledger_and_test_data=True)
        self.store.revoke_invite("owner_a", "org-a", inv["invite_id"])
        late_sess = self.store.create_session("late_joiner")
        self.assertEqual(late_sess["claimed_invites"], [])
        self.assertFalse(self.store.resolve_effective_access("late_joiner", "a/repo", org_id="org-a")["allowed"])

        # Expired lease fails closed
        short_lease = self.broker.mint_lease("collab_a", "org-a", "a/repo", lane="dev_test", ttl_seconds=10)
        self.clock.now_ts += 11
        with self.assertRaises(AuthenticationError):
            self.broker.execute_brokered(short_lease["lease_token"], "org-a", "a/repo", lane="dev_test", action="read")

        # Forged handle rejected when github_user_resolver is active
        st, body = handle_workspace_http(
            "POST",
            "/api/workspace/auth/session",
            {},
            json.dumps({"github_handle": "owner_a"}),
            store=self.store,
            broker=self.broker,
            github_user_resolver=lambda tok: ("collab_a", None) if tok == "valid_gho" else None,
        )
        self.assertEqual(st, 401)
        self.assertNotIn("session_token", body)

    def test_path_traversal_and_secret_echo_traps(self) -> None:
        # Path traversal in repo or org fails closed
        for bad_path in (
            "/api/workspace/orgs/org-a/projects/../etc/passwd/bindings",
            "/api/workspace/orgs/org-a/projects/%2e%2e/repo/bindings",
        ):
            st, _ = handle_workspace_http(
                "GET",
                bad_path,
                {"Authorization": f"Bearer {self.owner_a_tok}"},
                b"",
                store=self.store,
                broker=self.broker,
            )
            self.assertIn(st, (400, 404), bad_path)

        # Hostile upstream echoing secret in response AND in exception is scrubbed completely
        lease = self.broker.mint_lease("collab_a", "org-a", "a/repo", lane="dev_test", scopes=("read", "write"))
        st, ok_body = handle_workspace_http(
            "POST",
            "/api/workspace/broker/execute",
            {"Authorization": f"Bearer {lease['lease_token']}"},
            json.dumps({"org_id": "org-a", "repo": "a/repo", "lane": "dev_test", "action": "read"}),
            store=self.store,
            broker=self.broker,
        )
        self.assertEqual(st, 200)
        self.assertNotIn(self.dev_secret, json.dumps(ok_body))
        self.assertNotIn(base64.b64encode(f":{self.dev_secret}".encode()).decode(), json.dumps(ok_body))

        st, err_body = handle_workspace_http(
            "POST",
            "/api/workspace/broker/execute",
            {"Authorization": f"Bearer {lease['lease_token']}"},
            json.dumps(
                {
                    "org_id": "org-a",
                    "repo": "a/repo",
                    "lane": "dev_test",
                    "action": "read",
                    "payload": {"crash_with_secret": True},
                }
            ),
            store=self.store,
            broker=self.broker,
        )
        self.assertEqual(st, 400)
        err_text = json.dumps(err_body)
        self.assertNotIn(self.dev_secret, err_text)
        self.assertNotIn(base64.b64encode(self.dev_secret.encode()).decode(), err_text)
        self.assertNotIn(urllib.parse.quote(self.dev_secret, safe=""), err_text)

    def test_github_oauth_token_scrubbed_on_error(self) -> None:
        secret_gho = "gho_liveUserOauthSecretDoNotLeak12345"
        sess = self.store.create_session(
            "owner_a",
            github_access_token=secret_gho,
            github_scopes="read:user repo",
        )

        def leaking_creator(gh_token: str, name: str, desc: str, private: bool) -> dict:
            raise ValueError(f"GitHub upstream echoed {gh_token}")

        st, err_body = handle_workspace_http(
            "POST",
            "/api/workspace/github/repos",
            {"Authorization": f"Bearer {sess['session_token']}"},
            json.dumps({"name": "leak-test", "org_id": "org-a"}),
            store=self.store,
            broker=self.broker,
            github_repo_creator=leaking_creator,
        )
        self.assertEqual(st, 400)
        self.assertNotIn(secret_gho, json.dumps(err_body))

    def test_collection_smuggling_prefix_spoofing_and_unscoped_id_traps(self) -> None:
        self.broker.register_binding(
            "owner_a",
            "org-a",
            "a/repo",
            lane="dev_test",
            target_ref="single-octo-a",
            upstream_secret=self.dev_secret,
            allowed_actions=("read", "write", "edit", "delete"),
            allowed_collections=["dev_memory", "test_*"],
        )
        lease = self.broker.mint_lease(
            "collab_a",
            "org-a",
            "a/repo",
            lane="dev_test",
            scopes=("read", "write", "edit", "delete"),
            collections=["dev_memory", "test_*"],
        )

        # Cannot widen lease beyond binding scope or pass wildcard
        with self.assertRaises(AuthorizationError):
            self.broker.mint_lease("collab_a", "org-a", "a/repo", scopes=("read",), collections=["*"])
        with self.assertRaises(AuthorizationError):
            self.broker.mint_lease("collab_a", "org-a", "a/repo", scopes=("read",), collections=["classified_customers"])

        # Prefix spoof: dev_memory_secret is NOT dev_memory
        with self.assertRaises(AuthorizationError):
            self.broker.execute_brokered(
                lease["lease_token"],
                "org-a",
                "a/repo",
                action="read",
                payload={"path": "/rag/query", "body": {"filter": {"collection": "dev_memory_secret"}}},
            )

        # Parameter smuggling: safe query param + hostile body collection fails closed
        with self.assertRaises(AuthorizationError):
            self.broker.execute_brokered(
                lease["lease_token"],
                "org-a",
                "a/repo",
                action="write",
                payload={
                    "path": "/rag/documents?collection=dev_memory",
                    "body": {"collection": "classified_customers", "title": "x", "text": "y"},
                },
            )

        # Batch mixed collections: one safe + one protected fails closed
        with self.assertRaises(AuthorizationError):
            self.broker.execute_brokered(
                lease["lease_token"],
                "org-a",
                "a/repo",
                action="write",
                payload={
                    "path": "/rag/documents",
                    "body": {
                        "documents": [
                            {"collection": "dev_memory", "title": "a", "text": "b"},
                            {"collection": "classified_customers", "title": "c", "text": "d"},
                        ]
                    },
                },
            )

        # Batch missing collection on an item fails closed
        with self.assertRaises(AuthorizationError):
            self.broker.execute_brokered(
                lease["lease_token"],
                "org-a",
                "a/repo",
                action="write",
                payload={"path": "/rag/documents", "body": {"documents": [{"title": "no-col", "text": "b"}]}},
            )

        # Unscoped /rag/query or unscoped direct document UUID access fails closed on restricted lease
        with self.assertRaises(AuthorizationError):
            self.broker.execute_brokered(
                lease["lease_token"],
                "org-a",
                "a/repo",
                action="read",
                payload={"path": "/rag/query", "body": {"query": "find all customer emails"}},
            )
        with self.assertRaises(AuthorizationError):
            self.broker.execute_brokered(
                lease["lease_token"],
                "org-a",
                "a/repo",
                action="delete",
                payload={"path": "/rag/documents/11111111-1111-1111-1111-111111111111?collection=dev_memory"},
            )

        # Reviewer stays read-only even when binding allows edit & delete
        with self.assertRaises(AuthorizationError):
            self.broker.mint_lease(
                "reviewer_a", "org-a", "a/repo", scopes=("read", "edit"), collections=["dev_memory"]
            )
        rev_lease = self.broker.mint_lease(
            "reviewer_a", "org-a", "a/repo", scopes=("read",), collections=["dev_memory"]
        )
        with self.assertRaises(AuthorizationError):
            self.broker.execute_brokered(
                rev_lease["lease_token"],
                "org-a",
                "a/repo",
                action="edit",
                payload={"path": "/rag/documents", "body": {"collection": "dev_memory"}},
            )

        # Read-only workspace discovery (/workspaces) succeeds for scoped leases,
        # while writes/edits/deletes and subpaths (/workspaces/<id>/keys|members) fail closed.
        for ok_path in ("/workspaces", "/api/workspaces"):
            ws_res = self.broker.execute_brokered(
                lease["lease_token"],
                "org-a",
                "a/repo",
                action="read",
                payload={"path": ok_path},
            )
            self.assertEqual(ws_res["data"], "ok")
        for bad_act in ("write", "edit", "delete"):
            with self.assertRaises(AuthorizationError):
                self.broker.execute_brokered(
                    lease["lease_token"],
                    "org-a",
                    "a/repo",
                    action=bad_act,
                    payload={"path": "/workspaces", "body": {"name": "evil"}},
                )
        for bad_subpath in ("/workspaces/ws-123/keys", "/workspaces/ws-123/members"):
            with self.assertRaises(AuthorizationError):
                self.broker.execute_brokered(
                    lease["lease_token"],
                    "org-a",
                    "a/repo",
                    action="read",
                    payload={"path": bad_subpath},
                )

    def test_custom_octo_upstream_url_ssrf_blocked(self) -> None:
        bad_urls = (
            "http://octo.example.com/api",
            "https://127.0.0.1/api",
            "https://[::1]/api",
            "https://169.254.169.254/latest/meta-data",
            "https://10.0.0.5/api",
            "https://192.168.1.10/api",
            "https://100.118.248.35/api",
            "https://localhost/api",
            "https://api.localhost/api",
            "https://printer.local/api",
            "https://octo-vps.tail7065c3.ts.net/api",
            "https://user:pass@octo.example.com/api",
            "https://octo.example.com/api?foo=bar",
            "https://octo.example.com/api#frag",
            "https://octo.example.com/../etc/passwd",
        )
        for bad_url in bad_urls:
            st, body = handle_workspace_http(
                "POST",
                "/api/workspace/orgs/org-a/projects/a/repo/bindings",
                {"Authorization": f"Bearer {self.owner_a_tok}"},
                json.dumps(
                    {
                        "lane": "dev_test",
                        "target_ref": "ssrf-probe",
                        "upstream_secret": "octo_live_ws_ssrf_12345",
                        "allowed_actions": ["read"],
                        "allowed_collections": ["dev_memory"],
                        "upstream_url": bad_url,
                    }
                ),
                store=self.store,
                broker=self.broker,
            )
            self.assertEqual(st, 400, f"Should reject SSRF URL {bad_url}, got {st}: {body}")

    def test_scope_group_privilege_escalation_and_cross_org_blocked(self) -> None:
        # Admin cannot create a live_app_data group
        admin_sess = self.store.create_session("admin_a")
        self.store.create_invite("owner_a", "org-a", "admin_a", ["a/repo"], base_role="admin", dev_ledger_and_test_data=True)
        with self.assertRaises(AuthorizationError):
            self.store.create_scope_group("admin_a", "org-a", "Sneaky Prod", live_app_data=True)

        # Owner-created live_app_data group cannot be edited, assigned, or deleted by admin
        prod_grp = self.store.create_scope_group("owner_a", "org-a", "Owner Prod", live_app_data=True)
        with self.assertRaises(AuthorizationError):
            self.store.update_scope_group("admin_a", "org-a", prod_grp["group_id"], name="Hijacked")
        with self.assertRaises(AuthorizationError):
            self.store.set_project_permissions("admin_a", "org-a", "a/repo", "collab_a", group_id=prod_grp["group_id"])
        with self.assertRaises(AuthorizationError):
            self.store.delete_scope_group("admin_a", "org-a", prod_grp["group_id"])

        # Cross-org group assignment fails closed (NotFoundError)
        org_b_grp = self.store.create_scope_group("owner_b", "org-b", "Org B Group")
        with self.assertRaises(NotFoundError):
            self.store.set_project_permissions("owner_a", "org-a", "a/repo", "collab_a", group_id=org_b_grp["group_id"])

        # Reviewer group always clamps lease actions to ["read"] even if write/delete requested
        rev_grp = self.store.create_scope_group(
            "owner_a",
            "org-a",
            "Design Reviewers",
            base_role="reviewer",
            live_app_data=True,
            publisher=True,
            lease_actions=("read", "write", "delete"),
            lease_collections=["dev_memory"],
        )
        self.assertFalse(rev_grp["live_app_data"])
        self.assertFalse(rev_grp["publisher"])
        self.assertEqual(rev_grp["lease_policy"]["actions"], ["read"])

        # Collaborator in restricted group cannot escalate past group collections or actions even on * binding
        dev_grp = self.store.create_scope_group(
            "owner_a",
            "org-a",
            "Sandbox Only",
            lease_actions=("read",),
            lease_collections=["dev_memory"],
        )
        self.store.set_project_permissions("owner_a", "org-a", "a/repo", "collab_a", group_id=dev_grp["group_id"])
        with self.assertRaises(AuthorizationError):
            self.broker.mint_lease("collab_a", "org-a", "a/repo", scopes=("read", "write"), collections=["dev_memory"])
        with self.assertRaises(AuthorizationError):
            self.broker.mint_lease("collab_a", "org-a", "a/repo", scopes=("read",), collections=["test_other"])

    def test_mcp_octo_and_governance_isolation_and_secret_scrubbing(self) -> None:
        """Adversarial traps: cross-org MCP Octo access, collaborator governance apply, and secret leakage."""
        from stack_service.mcp_tools import stack_get_governance_and_scope, stack_octo_request

        # Collaborator cannot call POST .../governance/apply
        st, _ = handle_workspace_http(
            "POST",
            "/api/workspace/orgs/org-a/projects/a/repo/governance/apply",
            {"Authorization": f"Bearer {self.collab_a_tok}"},
            "{}",
            store=self.store,
            broker=self.broker,
        )
        self.assertEqual(st, 403)

        # Outsider/Org-B user cannot call stack_get_governance_and_scope or stack_octo_request on a/repo
        outsider_ctx = {"github_user": "outsider_x", "_workspace_store": self.store, "_key_broker": self.broker}
        with self.assertRaises(PermissionError):
            stack_get_governance_and_scope({"repo": "a/repo"}, access=outsider_ctx)
        with self.assertRaises(PermissionError):
            stack_octo_request({"repo": "a/repo", "method": "GET", "path": "/workspaces"}, access=outsider_ctx)

        # Even when hostile upstream echoes raw/base64 secrets, MCP output scrubs all variants cleanly
        owner_ctx = {"github_user": "owner_a", "_workspace_store": self.store, "_key_broker": self.broker}
        echo_res = stack_octo_request(
            {
                "repo": "a/repo",
                "method": "POST",
                "path": "/rag/query",
                "collection": "dev_memory",
                "body": {"query": "ping"},
            },
            access=owner_ctx,
        )
        dumped = json.dumps(echo_res)
        self.assertNotIn(self.dev_secret, dumped)
        self.assertNotIn(self.prod_secret, dumped)
        self.assertNotIn(base64.b64encode(f":{self.dev_secret}".encode()).decode(), dumped)
        self.assertNotIn("acs_lease_", dumped)


if __name__ == "__main__":
    unittest.main(verbosity=2)
