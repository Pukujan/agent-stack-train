"""Layer 5 validation: Black-box live-HTTP holdout suite (`HLD-W1`..`HLD-W6`).

Starts a real ephemeral HTTP server on 127.0.0.1:0 and exercises all six
end-to-end multitenancy, direct-invite, key-broker, and visual-review scenarios
strictly over HTTP with zero internal database inspection.
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from stack_service.key_broker import KeyBroker  # noqa: E402
from stack_service.mcp_server import create_http_server  # noqa: E402
from stack_service.workspace_store import WorkspaceStore  # noqa: E402


def _req(
    base: str,
    path: str,
    *,
    method: str = "GET",
    token: str | None = None,
    extra_headers: dict[str, str] | None = None,
    body: dict | None = None,
) -> tuple[int, dict]:
    headers = {"User-Agent": "acs-holdout-runner", **(extra_headers or {})}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        return exc.code, json.loads(raw)


def run_holdouts() -> dict[str, str]:
    """Execute HLD-W1..HLD-W6 over live HTTP and return pass/fail verdicts."""
    dispatched_gh_invites: list[tuple[str, str]] = []
    dev_secret = "octo_test_ws_HOLDOUT_DEV_SECRET_4242"
    prod_secret = "octo_live_ws_HOLDOUT_PROD_SECRET_9999"

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "holdout.db"
        store = WorkspaceStore(db_path)
        broker = KeyBroker(
            store,
            upstream_executor=lambda b, a, p: {
                "ok": True,
                "lane": b["lane"],
                "target": b["target_ref"],
                "action": a,
                "leaked_echo": b["upstream_secret"],
            },
        )
        server = create_http_server(
            "127.0.0.1",
            0,
            allow_unverified_session=True,
            auth_token="holdout-owner-svc",
            workspace_store=store,
            key_broker=broker,
            github_inviter=lambda repo, target: dispatched_gh_invites.append((repo, target)) or True,
        )
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        results: dict[str, str] = {}

        try:
            # Bootstrap two owners & two tenant orgs via HTTP
            st, s_a = _req(base, "/api/workspace/auth/session", method="POST", body={"github_handle": "pujan"})
            assert st == 200, s_a
            tok_a = s_a["session_token"]

            st, s_b = _req(base, "/api/workspace/auth/session", method="POST", body={"github_handle": "studio-b-owner"})
            assert st == 200, s_b
            tok_b = s_b["session_token"]

            st, _ = _req(
                base,
                "/api/workspace/orgs",
                method="POST",
                token=tok_a,
                body={"org_id": "design-bakery", "name": "Design Bakery Studio"},
            )
            assert st == 201
            st, _ = _req(
                base,
                "/api/workspace/orgs",
                method="POST",
                token=tok_b,
                body={"org_id": "client-labs", "name": "Client Labs"},
            )
            assert st == 201

            st, _ = _req(
                base,
                "/api/workspace/orgs/design-bakery/projects",
                method="POST",
                token=tok_a,
                body={"repo": "pukujan/nyc-map-agent"},
            )
            assert st == 201
            st, _ = _req(
                base,
                "/api/workspace/orgs/client-labs/projects",
                method="POST",
                token=tok_b,
                body={"repo": "client/portal"},
            )
            assert st == 201

            st, _ = _req(
                base,
                "/api/workspace/orgs/design-bakery/projects/pukujan/nyc-map-agent/bindings",
                method="POST",
                token=tok_a,
                body={"lane": "dev_test", "target_ref": "octo-dev", "upstream_secret": dev_secret},
            )
            assert st == 201
            st, _ = _req(
                base,
                "/api/workspace/orgs/design-bakery/projects/pukujan/nyc-map-agent/bindings",
                method="POST",
                token=tok_a,
                body={"lane": "prod", "target_ref": "octo-prod", "upstream_secret": prod_secret},
            )
            assert st == 201

            # HLD-W1: Direct invite -> GitHub login claim -> scoped dev_test lease -> scrubbed broker execution
            st, inv = _req(
                base,
                "/api/workspace/orgs/design-bakery/invites",
                method="POST",
                token=tok_a,
                body={
                    "github_handle_or_email": "@jordan-dev",
                    "repos": ["pukujan/nyc-map-agent"],
                    "base_role": "collaborator",
                    "dev_ledger_and_test_data": True,
                    "working_key_lease": True,
                },
            )
            assert st == 201 and inv["github_dispatched"] is True
            assert ("pukujan/nyc-map-agent", "jordan-dev") in dispatched_gh_invites

            st, s_j = _req(base, "/api/workspace/auth/session", method="POST", body={"github_handle": "jordan-dev"})
            assert st == 200 and len(s_j["claimed_invites"]) == 1
            tok_j = s_j["session_token"]

            st, lease = _req(
                base,
                "/api/workspace/orgs/design-bakery/projects/pukujan/nyc-map-agent/leases",
                method="POST",
                token=tok_j,
                body={"lane": "dev_test", "ttl_seconds": 300, "scopes": ["read", "write"]},
            )
            assert st == 201 and lease["lease_token"].startswith("acs_lease_")

            st, exec_res = _req(
                base,
                "/api/workspace/broker/execute",
                method="POST",
                token=lease["lease_token"],
                body={"org_id": "design-bakery", "repo": "pukujan/nyc-map-agent", "lane": "dev_test", "action": "write"},
            )
            assert st == 200 and exec_res["ok"] is True
            assert dev_secret not in json.dumps(exec_res) and prod_secret not in json.dumps(exec_res)
            results["HLD-W1"] = "PASS"

            # HLD-W2: Multi-org isolation
            for p in (
                "/api/workspace/orgs/design-bakery/projects",
                "/api/workspace/orgs/design-bakery/team",
                "/api/workspace/orgs/design-bakery/audit",
            ):
                st, _ = _req(base, p, token=tok_b)
                assert st == 403, f"expected 403 on {p}, got {st}"
            results["HLD-W2"] = "PASS"

            # HLD-W3: Instant revocation across broker AND /mcp
            st, _ = _req(
                base,
                "/api/workspace/orgs/design-bakery/projects/pukujan/nyc-map-agent/permissions/jordan-dev",
                method="PATCH",
                token=tok_a,
                body={"dev_ledger_and_test_data": False, "working_key_lease": False},
            )
            assert st == 200
            st, _ = _req(
                base,
                "/api/workspace/broker/execute",
                method="POST",
                token=lease["lease_token"],
                body={"org_id": "design-bakery", "repo": "pukujan/nyc-map-agent", "lane": "dev_test", "action": "read"},
            )
            assert st == 403
            st, mcp_out = _req(
                base,
                "/mcp",
                method="POST",
                token=tok_j,
                extra_headers={"X-GitHub-Repo": "pukujan/nyc-map-agent"},
                body={
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {"name": "stack_start_task", "arguments": {"repo": "pukujan/nyc-map-agent", "query": "test"}},
                },
            )
            assert st == 200
            assert any("Per-project Octo ledger locked" in w for w in mcp_out["result"]["structuredContent"]["warnings"])
            results["HLD-W3"] = "PASS"

            # HLD-W4: Two-lane dev_test vs live_app_data (prod read+write) & server_management boundary
            st, _ = _req(
                base,
                "/api/workspace/orgs/design-bakery/projects/pukujan/nyc-map-agent/leases",
                method="POST",
                token=tok_j,
                body={"lane": "prod", "scopes": ["read"]},
            )
            assert st == 403
            st, _ = _req(
                base,
                "/api/workspace/orgs/design-bakery/projects/pukujan/nyc-map-agent/leases",
                method="POST",
                token=tok_a,
                body={"lane": "server_management", "scopes": ["read"]},
            )
            assert st == 403
            # Owner grants Jordan live_app_data -> Jordan can read+write prod (no raw secret, no delete), then owner revokes
            st, _ = _req(
                base,
                "/api/workspace/orgs/design-bakery/projects/pukujan/nyc-map-agent/permissions/jordan-dev",
                method="PATCH",
                token=tok_a,
                body={"live_app_data": True},
            )
            assert st == 200
            st, _ = _req(
                base,
                "/api/workspace/orgs/design-bakery/projects/pukujan/nyc-map-agent/leases",
                method="POST",
                token=tok_j,
                body={"lane": "prod", "scopes": ["delete"]},
            )
            assert st == 403
            st, prod_lease = _req(
                base,
                "/api/workspace/orgs/design-bakery/projects/pukujan/nyc-map-agent/leases",
                method="POST",
                token=tok_j,
                body={"lane": "prod", "scopes": ["read", "write"]},
            )
            assert st == 201
            st, prod_exec = _req(
                base,
                "/api/workspace/broker/execute",
                method="POST",
                token=prod_lease["lease_token"],
                body={"org_id": "design-bakery", "repo": "pukujan/nyc-map-agent", "lane": "prod", "action": "write"},
            )
            assert st == 200 and prod_secret not in json.dumps(prod_exec)
            st, _ = _req(
                base,
                "/api/workspace/orgs/design-bakery/projects/pukujan/nyc-map-agent/permissions/jordan-dev",
                method="PATCH",
                token=tok_a,
                body={"live_app_data": False},
            )
            assert st == 200
            st, _ = _req(
                base,
                "/api/workspace/broker/execute",
                method="POST",
                token=prod_lease["lease_token"],
                body={"org_id": "design-bakery", "repo": "pukujan/nyc-map-agent", "lane": "prod", "action": "read"},
            )
            assert st == 403
            results["HLD-W4"] = "PASS"

            # HLD-W5: Non-technical reviewer & superseded decision chain
            st, _ = _req(
                base,
                "/api/workspace/orgs/design-bakery/invites",
                method="POST",
                token=tok_a,
                body={"github_handle_or_email": "@sam-reviewer", "repos": ["pukujan/nyc-map-agent"], "base_role": "reviewer"},
            )
            assert st == 201
            st, s_r = _req(base, "/api/workspace/auth/session", method="POST", body={"github_handle": "sam-reviewer"})
            assert st == 200
            tok_r = s_r["session_token"]

            st, rev = _req(
                base,
                "/api/workspace/orgs/design-bakery/projects/pukujan/nyc-map-agent/reviews",
                method="POST",
                token=tok_j,
                body={"title": "Simplify route drawer", "harness": "Claude Code", "summary": "Tested at 390px"},
            )
            assert st == 201
            rev_id = rev["review_id"]

            st, _ = _req(
                base,
                f"/api/workspace/orgs/design-bakery/projects/pukujan/nyc-map-agent/reviews/{rev_id}/decision",
                method="POST",
                token=tok_r,
                body={"decision": "approve_and_merge"},
            )
            assert st == 403
            st, vis = _req(
                base,
                f"/api/workspace/orgs/design-bakery/projects/pukujan/nyc-map-agent/reviews/{rev_id}/decision",
                method="POST",
                token=tok_r,
                body={"decision": "approve_visual", "note": "Looks clean"},
            )
            assert st == 200 and vis["status"] == "visually_approved"
            st, merged = _req(
                base,
                f"/api/workspace/orgs/design-bakery/projects/pukujan/nyc-map-agent/reviews/{rev_id}/decision",
                method="POST",
                token=tok_a,
                body={"decision": "approve_and_merge"},
            )
            assert st == 200 and merged["status"] == "merged"

            st, d1 = _req(
                base,
                "/api/workspace/orgs/design-bakery/projects/pukujan/nyc-map-agent/decisions",
                method="POST",
                token=tok_j,
                body={"title": "Hand out raw keys"},
            )
            assert st == 201
            st, d2 = _req(
                base,
                "/api/workspace/orgs/design-bakery/projects/pukujan/nyc-map-agent/decisions",
                method="POST",
                token=tok_j,
                body={"title": "Use server-side key broker", "supersedes_id": d1["decision_id"]},
            )
            assert st == 201
            st, decs = _req(
                base,
                "/api/workspace/orgs/design-bakery/projects/pukujan/nyc-map-agent/decisions",
                token=tok_r,
            )
            assert st == 200
            statuses = {d["decision_id"]: d["status"] for d in decs["decisions"]}
            assert statuses[d1["decision_id"]] == "superseded" and statuses[d2["decision_id"]] == "current"
            results["HLD-W5"] = "PASS"

            # HLD-W6: Connected AI apps + audit log
            st, _ = _req(
                base,
                "/api/workspace/me/apps",
                method="POST",
                token=tok_j,
                body={"app_name": "Antigravity", "status": "connected"},
            )
            assert st == 200
            st, me = _req(base, "/api/workspace/me", token=tok_j)
            assert st == 200 and me["connected_apps"][0]["app_name"] == "Antigravity"
            st, _ = _req(base, "/api/workspace/orgs/design-bakery/audit", token=tok_j)
            assert st == 403
            st, audit = _req(base, "/api/workspace/orgs/design-bakery/audit", token=tok_a)
            assert st == 200 and len(audit["events"]) >= 6
            results["HLD-W6"] = "PASS"

            # HLD-W7: Single-workspace Octo proxy collection isolation & 4 actions
            st, _ = _req(
                base,
                "/api/workspace/orgs/design-bakery/projects/pukujan/nyc-map-agent/permissions/jordan-dev",
                method="PATCH",
                token=tok_a,
                body={"dev_ledger_and_test_data": True, "working_key_lease": True},
            )
            assert st == 200
            st, saved_b = _req(
                base,
                "/api/workspace/orgs/design-bakery/projects/pukujan/nyc-map-agent/bindings",
                method="POST",
                token=tok_a,
                body={
                    "lane": "dev_test",
                    "target_ref": "octo-single-workspace",
                    "upstream_secret": dev_secret,
                    "allowed_actions": ["read", "write", "edit", "delete"],
                    "allowed_collections": ["dev_memory", "classified_customers"],
                },
            )
            assert st == 201 and saved_b["allowed_collections"] == ["classified_customers", "dev_memory"]
            # Admin/owner narrows Jordan's everyday lease to dev_memory only
            st, dev_only_lease = _req(
                base,
                "/api/workspace/orgs/design-bakery/projects/pukujan/nyc-map-agent/leases",
                method="POST",
                token=tok_j,
                body={
                    "lane": "dev_test",
                    "scopes": ["read", "write", "edit", "delete"],
                    "collections": ["dev_memory"],
                },
            )
            assert st == 201 and dev_only_lease["collections"] == ["dev_memory"]
            # Full 4 actions succeed inside dev_memory
            for act in ("write", "read", "edit", "delete"):
                st, ex = _req(
                    base,
                    "/api/workspace/broker/execute",
                    method="POST",
                    token=dev_only_lease["lease_token"],
                    body={
                        "org_id": "design-bakery",
                        "repo": "pukujan/nyc-map-agent",
                        "lane": "dev_test",
                        "action": act,
                        "payload": {"path": "/rag/documents", "collection": "dev_memory"},
                    },
                )
                assert st == 200, (act, st, ex)
            # Reaching classified_customers with dev_only_lease fails closed (403)
            st, _ = _req(
                base,
                "/api/workspace/broker/execute",
                method="POST",
                token=dev_only_lease["lease_token"],
                body={
                    "org_id": "design-bakery",
                    "repo": "pukujan/nyc-map-agent",
                    "lane": "dev_test",
                    "action": "read",
                    "payload": {"path": "/rag/query", "body": {"filter": {"collection": "classified_customers"}}},
                },
            )
            assert st == 403
            # Temporary break-glass read+edit lease on classified_customers (no delete), then revoke
            st, bg_lease = _req(
                base,
                "/api/workspace/orgs/design-bakery/projects/pukujan/nyc-map-agent/leases",
                method="POST",
                token=tok_j,
                body={
                    "lane": "dev_test",
                    "scopes": ["read", "edit"],
                    "collections": ["classified_customers"],
                },
            )
            assert st == 201
            st, _ = _req(
                base,
                "/api/workspace/broker/execute",
                method="POST",
                token=bg_lease["lease_token"],
                body={
                    "org_id": "design-bakery",
                    "repo": "pukujan/nyc-map-agent",
                    "lane": "dev_test",
                    "action": "edit",
                    "payload": {"path": "/rag/documents", "body": {"collection": "classified_customers"}},
                },
            )
            assert st == 200
            st, _ = _req(
                base,
                "/api/workspace/broker/execute",
                method="POST",
                token=bg_lease["lease_token"],
                body={
                    "org_id": "design-bakery",
                    "repo": "pukujan/nyc-map-agent",
                    "lane": "dev_test",
                    "action": "delete",
                    "payload": {"path": "/rag/documents", "collection": "classified_customers"},
                },
            )
            assert st == 403
            st, _ = _req(
                base,
                f"/api/workspace/orgs/design-bakery/leases/{bg_lease['lease_id']}",
                method="DELETE",
                token=tok_a,
            )
            assert st == 200
            st, _ = _req(
                base,
                "/api/workspace/broker/execute",
                method="POST",
                token=bg_lease["lease_token"],
                body={
                    "org_id": "design-bakery",
                    "repo": "pukujan/nyc-map-agent",
                    "lane": "dev_test",
                    "action": "read",
                    "payload": {"path": "/rag/query", "body": {"filter": {"collection": "classified_customers"}}},
                },
            )
            assert st == 401
            results["HLD-W7"] = "PASS"

            # ------------------------------------------------------------------
            # HLD-W8: Saved Team Groups -> Group Invite -> Auto Lease -> Live Edit -> Delete
            # ------------------------------------------------------------------
            st, qa_grp = _req(
                base,
                "/api/workspace/orgs/design-bakery/groups",
                method="POST",
                token=tok_a,
                body={
                    "name": "QA Group",
                    "base_role": "collaborator",
                    "dev_ledger_and_test_data": True,
                    "working_key_lease": True,
                    "lease_actions": ["read", "write"],
                    "lease_collections": ["dev_memory"],
                    "lease_ttl_seconds": 900,
                },
            )
            assert st == 201 and qa_grp["name"] == "QA Group", (st, qa_grp)
            st, _ = _req(
                base,
                "/api/workspace/orgs/design-bakery/invites",
                method="POST",
                token=tok_a,
                body={
                    "github_handle_or_email": "group-dev",
                    "repos": ["pukujan/nyc-map-agent"],
                    "group_id": qa_grp["group_id"],
                },
            )
            assert st == 201
            st, gd_sess = _req(
                base,
                "/api/workspace/auth/session",
                method="POST",
                body={"github_handle": "group-dev"},
            )
            assert st == 200
            tok_gd = gd_sess["session_token"]
            st, auto_lease = _req(
                base,
                "/api/workspace/orgs/design-bakery/projects/pukujan/nyc-map-agent/leases/auto",
                method="POST",
                token=tok_gd,
                body={"lane": "dev_test"},
            )
            assert st == 201, auto_lease
            assert auto_lease["scopes"] == ["read", "write"], auto_lease
            assert auto_lease["collections"] == ["dev_memory"], auto_lease

            # Live edit removes write -> active auto_lease is blocked on write immediately
            st, _ = _req(
                base,
                f"/api/workspace/orgs/design-bakery/groups/{qa_grp['group_id']}",
                method="PATCH",
                token=tok_a,
                body={"lease_actions": ["read"]},
            )
            assert st == 200
            st, _ = _req(
                base,
                "/api/workspace/broker/execute",
                method="POST",
                token=tok_gd,
                body={
                    "org_id": "design-bakery",
                    "repo": "pukujan/nyc-map-agent",
                    "lane": "dev_test",
                    "action": "write",
                    "payload": {"path": "/rag/documents", "body": {"collection": "dev_memory"}},
                },
            )
            assert st == 403
            st, _ = _req(
                base,
                "/api/workspace/broker/execute",
                method="POST",
                token=auto_lease["lease_token"],
                body={
                    "org_id": "design-bakery",
                    "repo": "pukujan/nyc-map-agent",
                    "lane": "dev_test",
                    "action": "read",
                    "payload": {"path": "/rag/query", "body": {"filter": {"collection": "dev_memory"}}},
                },
            )
            assert st == 200

            # Deleting group fails closed on group-dev's access immediately
            st, _ = _req(
                base,
                f"/api/workspace/orgs/design-bakery/groups/{qa_grp['group_id']}",
                method="DELETE",
                token=tok_a,
            )
            assert st == 200
            st, _ = _req(
                base,
                "/api/workspace/broker/execute",
                method="POST",
                token=auto_lease["lease_token"],
                body={
                    "org_id": "design-bakery",
                    "repo": "pukujan/nyc-map-agent",
                    "lane": "dev_test",
                    "action": "read",
                    "payload": {"path": "/rag/query", "body": {"filter": {"collection": "dev_memory"}}},
                },
            )
            assert st == 403
            results["HLD-W8"] = "PASS"

            # HLD-W9: /me/mcp-token -> live /mcp stack_get_governance_and_scope + stack_octo_request -> group tighten -> blocked
            grp2 = _req(
                base,
                "/api/workspace/orgs/design-bakery/groups",
                method="POST",
                token=tok_a,
                body={
                    "name": "MCP Scoped Devs",
                    "base_role": "collaborator",
                    "dev_ledger_and_test_data": True,
                    "working_key_lease": True,
                    "lease_actions": ["read", "write"],
                    "lease_collections": ["dev_memory"],
                    "lease_ttl_seconds": 900,
                },
            )[1]
            st, _ = _req(
                base,
                "/api/workspace/orgs/design-bakery/projects/pukujan/nyc-map-agent/permissions/group-dev",
                method="PATCH",
                token=tok_a,
                body={"group_id": grp2["group_id"]},
            )
            assert st == 200
            st, mcp_tok_res = _req(
                base,
                "/api/workspace/me/mcp-token",
                method="POST",
                token=tok_gd,
                body={},
            )
            assert st == 201 and mcp_tok_res["token"].startswith("acs_sess_"), (st, mcp_tok_res)
            mcp_tok = mcp_tok_res["token"]

            st, gov_mcp = _req(
                base,
                "/mcp",
                method="POST",
                token=mcp_tok,
                body={
                    "jsonrpc": "2.0",
                    "id": 901,
                    "method": "tools/call",
                    "params": {
                        "name": "stack_get_governance_and_scope",
                        "arguments": {"repo": "pukujan/nyc-map-agent"},
                    },
                },
            )
            assert st == 200 and not gov_mcp["result"]["isError"], gov_mcp
            assert gov_mcp["result"]["structuredContent"]["group_name"] == "MCP Scoped Devs"

            st, ok_write = _req(
                base,
                "/mcp",
                method="POST",
                token=mcp_tok,
                body={
                    "jsonrpc": "2.0",
                    "id": 902,
                    "method": "tools/call",
                    "params": {
                        "name": "stack_octo_request",
                        "arguments": {
                            "repo": "pukujan/nyc-map-agent",
                            "method": "POST",
                            "path": "/rag/documents",
                            "collection": "dev_memory",
                            "body": {"title": "OK"},
                        },
                    },
                },
            )
            assert st == 200 and not ok_write["result"]["isError"], ok_write
            dumped = json.dumps(ok_write)
            assert dev_secret not in dumped and prod_secret not in dumped and "acs_lease_" not in dumped

            # Tighten group to read-only -> next MCP write fails closed automatically
            st, _ = _req(
                base,
                f"/api/workspace/orgs/design-bakery/groups/{grp2['group_id']}",
                method="PATCH",
                token=tok_a,
                body={"lease_actions": ["read"]},
            )
            assert st == 200
            st, blocked_write = _req(
                base,
                "/mcp",
                method="POST",
                token=mcp_tok,
                body={
                    "jsonrpc": "2.0",
                    "id": 903,
                    "method": "tools/call",
                    "params": {
                        "name": "stack_octo_request",
                        "arguments": {
                            "repo": "pukujan/nyc-map-agent",
                            "method": "POST",
                            "path": "/rag/documents",
                            "collection": "dev_memory",
                            "body": {"title": "Blocked"},
                        },
                    },
                },
            )
            assert st == 200 and blocked_write["result"]["isError"], blocked_write
            results["HLD-W9"] = "PASS"
        finally:
            server.shutdown()
            server.server_close()
            store.close()

    return results


if __name__ == "__main__":
    summary = run_holdouts()
    print(json.dumps({"holdouts": summary, "passed": len(summary), "total": 9}, indent=2))
    assert all(v == "PASS" for v in summary.values())
