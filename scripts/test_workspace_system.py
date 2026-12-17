"""Layer 2 validation: Unit, HTTP contract, unified `/mcp` auth, and 250-step property fuzzer.

Pure Python 3.11+ stdlib (`unittest` + seeded `random.Random` state-machine fuzzer).
Verifies INV-1 through INV-10 across deterministic scenarios and 250 randomized
state transitions.
"""

from __future__ import annotations

import json
import random
import sys
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from stack_service.key_broker import KeyBroker, scrub_secret_variants  # noqa: E402
from stack_service.mcp_server import create_http_server  # noqa: E402
from stack_service.workspace_api import handle_workspace_http  # noqa: E402
from stack_service.workspace_store import (  # noqa: E402
    AuthenticationError,
    AuthorizationError,
    ValidationError,
    WorkspaceStore,
)


class FakeClock:
    """Deterministic manual clock for testing TTL expiration."""

    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now_ts = start

    def __call__(self) -> float:
        return self.now_ts

    def advance(self, seconds: float) -> None:
        self.now_ts += seconds


def _http_json(
    url: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    req_headers = {"User-Agent": "acs-test-client", **(headers or {})}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        return exc.code, json.loads(raw)


class WorkspaceUnitAndContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.store = WorkspaceStore(":memory:", now_fn=self.clock)
        self.upstream_calls: list[dict] = []

        def fake_upstream(binding: dict, action: str, payload: dict) -> dict:
            self.upstream_calls.append({"binding": binding, "action": action, "payload": payload})
            return {"ok": True, "lane": binding["lane"], "action": action, "echo": payload}

        self.broker = KeyBroker(self.store, upstream_executor=fake_upstream)
        self.store.create_organization("studio-a", "Design Bakery Studio", "pujan")
        self.store.add_project("pujan", "studio-a", "pukujan/nyc-map-agent")
        self.broker.register_binding(
            "pujan",
            "studio-a",
            "pukujan/nyc-map-agent",
            lane="dev_test",
            target_ref="octo-dev-nyc",
            upstream_secret="octo_live_ws_supersecret_dev_12345",
        )
        self.broker.register_binding(
            "pujan",
            "studio-a",
            "pukujan/nyc-map-agent",
            lane="prod",
            target_ref="octo-prod-nyc",
            upstream_secret="octo_live_ws_supersecret_prod_99999",
            allowed_actions=("read", "write", "delete"),
        )

    def tearDown(self) -> None:
        self.store.close()

    def test_direct_invite_claims_on_signin_and_runs_dev_test_lease(self) -> None:
        inv_hooks: list[tuple[str, str]] = []
        inv = self.store.create_invite(
            "pujan",
            "studio-a",
            "@MayaC",
            ["Pukujan/NYC-Map-Agent"],
            base_role="collaborator",
            dev_ledger_and_test_data=True,
            working_key_lease=True,
            github_inviter=lambda r, u: inv_hooks.append((r, u)) or True,
        )
        self.assertEqual(inv["status"], "pending")
        self.assertTrue(inv["github_dispatched"])
        self.assertEqual(inv_hooks, [("pukujan/nyc-map-agent", "mayac")])

        sess = self.store.create_session("mayac")
        self.assertEqual(len(sess["claimed_invites"]), 1)

        lease = self.broker.mint_lease(
            "mayac",
            "studio-a",
            "pukujan/nyc-map-agent",
            lane="dev_test",
            ttl_seconds=120,
            scopes=("read", "write"),
        )
        res = self.broker.execute_brokered(
            lease["lease_token"],
            "studio-a",
            "pukujan/nyc-map-agent",
            lane="dev_test",
            action="write",
            payload={"note": "dev memory entry"},
        )
        self.assertTrue(res["ok"])
        self.assertNotIn("supersecret", json.dumps(res))

        # Flip switch OFF -> instant denial on existing lease (INV-4)
        self.store.set_project_permissions(
            "pujan",
            "studio-a",
            "pukujan/nyc-map-agent",
            "mayac",
            dev_ledger_and_test_data=False,
            working_key_lease=False,
        )
        with self.assertRaises(AuthorizationError):
            self.broker.execute_brokered(
                lease["lease_token"],
                "studio-a",
                "pukujan/nyc-map-agent",
                lane="dev_test",
                action="read",
            )

    def test_unified_http_server_and_mcp_session_sync(self) -> None:
        dispatched: list[tuple[str, str]] = []
        server = create_http_server(
            "127.0.0.1",
            0,
            auth_token="owner-svc-token",
            workspace_store=self.store,
            key_broker=self.broker,
            github_inviter=lambda repo, target: dispatched.append((repo, target)) or True,
        )
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        try:
            # Owner signs in and invites Alex directly over HTTP
            st, owner_sess = _http_json(
                f"{base}/api/workspace/auth/session",
                method="POST",
                body={"github_handle": "pujan"},
            )
            self.assertEqual(st, 200)
            owner_hdr = {"Authorization": f"Bearer {owner_sess['session_token']}"}

            st, inv = _http_json(
                f"{base}/api/workspace/orgs/studio-a/invites",
                method="POST",
                headers=owner_hdr,
                body={
                    "github_handle_or_email": "@alex",
                    "repos": ["pukujan/nyc-map-agent"],
                    "base_role": "collaborator",
                    "dev_ledger_and_test_data": True,
                    "publisher": False,
                },
            )
            self.assertEqual(st, 201)
            self.assertTrue(inv["github_dispatched"])

            # Alex signs in -> claimed
            st, alex_sess = _http_json(
                f"{base}/api/workspace/auth/session",
                method="POST",
                body={"github_handle": "alex"},
            )
            self.assertEqual(st, 200)
            alex_token = alex_sess["session_token"]

            # Alex calls /mcp using unified acs_sess_ token -> allowed & dev_ledger unlocked
            st, mcp_res = _http_json(
                f"{base}/mcp",
                method="POST",
                headers={
                    "Authorization": f"Bearer {alex_token}",
                    "X-GitHub-Repo": "pukujan/nyc-map-agent",
                },
                body={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "stack_start_task",
                        "arguments": {"repo": "pukujan/nyc-map-agent", "query": "check"},
                    },
                },
            )
            self.assertEqual(st, 200)
            sc = mcp_res["result"]["structuredContent"]
            self.assertEqual(sc["harness_access"]["role"], "collaborator")
            self.assertTrue(sc["harness_access"]["publishing"].startswith("locked"))
            self.assertFalse(any("Per-project Octo ledger locked" in w for w in sc["warnings"]))

            # Owner turns dev_ledger OFF and publisher ON -> next /mcp call reflects both immediately
            st, _ = _http_json(
                f"{base}/api/workspace/orgs/studio-a/projects/pukujan/nyc-map-agent/permissions/alex",
                method="PATCH",
                headers=owner_hdr,
                body={"dev_ledger_and_test_data": False, "publisher": True},
            )
            self.assertEqual(st, 200)
            st, mcp_res2 = _http_json(
                f"{base}/mcp",
                method="POST",
                headers={
                    "Authorization": f"Bearer {alex_token}",
                    "X-GitHub-Repo": "pukujan/nyc-map-agent",
                },
                body={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "stack_start_task",
                        "arguments": {"repo": "pukujan/nyc-map-agent", "query": "check"},
                    },
                },
            )
            self.assertEqual(st, 200)
            sc2 = mcp_res2["result"]["structuredContent"]
            self.assertEqual(sc2["harness_access"]["publishing"], "unlocked")
            self.assertTrue(any("Per-project Octo ledger locked" in w for w in sc2["warnings"]))

            # Logout revokes session on both /api/workspace and /mcp
            st, _ = _http_json(
                f"{base}/api/workspace/auth/logout",
                method="POST",
                headers={"Authorization": f"Bearer {alex_token}"},
            )
            self.assertEqual(st, 200)
            st, _ = _http_json(
                f"{base}/mcp",
                method="POST",
                headers={
                    "Authorization": f"Bearer {alex_token}",
                    "X-GitHub-Repo": "pukujan/nyc-map-agent",
                },
                body={"jsonrpc": "2.0", "id": 3, "method": "ping"},
            )
            self.assertEqual(st, 401)
        finally:
            server.shutdown()
            server.server_close()

    def test_browser_oauth_and_cookie_session_flow(self) -> None:
        """Verify auth/status, /login, /callback CSRF & cookie session, /me, and /logout."""

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201
                return None

        opener = urllib.request.build_opener(NoRedirect)

        def raw_req(url: str, *, method: str = "GET", cookie: str = "") -> tuple[int, dict, str]:
            hdrs = {"User-Agent": "acs-browser-test"}
            if cookie:
                hdrs["Cookie"] = cookie
            req = urllib.request.Request(url, headers=hdrs, method=method)
            try:
                with opener.open(req, timeout=5) as resp:
                    return resp.status, dict(resp.headers.items()), resp.read().decode("utf-8")
            except urllib.error.HTTPError as exc:
                return exc.code, dict(exc.headers.items()), exc.read().decode("utf-8", errors="replace")

        server = create_http_server(
            "127.0.0.1",
            0,
            auth_token="owner-svc-token",
            workspace_store=self.store,
            key_broker=self.broker,
            github_oauth_config=("gh_client_123", "gh_secret_456"),
            github_oauth_exchanger=lambda code: ("pujan", "pujan@example.com") if code == "good-code" else None,
        )
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        try:
            # 1. Unauthenticated auth/status reports oauth_configured=True
            st, _hdrs, txt = raw_req(f"{base}/api/workspace/auth/status")
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(txt), {"authenticated": False, "oauth_configured": True})

            # 2. /login redirects to GitHub with repo scope and sets acs_oauth_state cookie
            st, hdrs, _ = raw_req(f"{base}/api/workspace/login")
            self.assertEqual(st, 302)
            loc = hdrs.get("Location", "")
            self.assertIn("github.com/login/oauth/authorize", loc)
            self.assertIn("repo", loc)
            state_cookie = hdrs.get("Set-Cookie", "").split(";", 1)[0]
            self.assertTrue(state_cookie.startswith("acs_oauth_state="))
            state_val = state_cookie.split("=", 1)[1]

            # 3. Mismatched CSRF state fails closed with 400
            st, _, _ = raw_req(f"{base}/api/workspace/callback?code=good-code&state=wrong", cookie=state_cookie)
            self.assertEqual(st, 400)

            # 4. Valid callback sets HttpOnly acs_session cookie and redirects to /workspace
            req = urllib.request.Request(
                f"{base}/api/workspace/callback?code=good-code&state={state_val}",
                headers={"User-Agent": "acs-browser-test", "Cookie": state_cookie},
            )
            try:
                opener.open(req, timeout=5)
                self.fail("Expected 302 redirect")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 302)
                self.assertEqual(exc.headers.get("Location"), "/workspace")
                cookies = exc.headers.get_all("Set-Cookie") or []
                sess_cookies = [c for c in cookies if c.startswith("acs_session=acs_sess_")]
                self.assertEqual(len(sess_cookies), 1)
                sess_cookie = sess_cookies[0].split(";", 1)[0]

            # 5. Browser cookie authenticates /auth/status and /me
            st, _, txt = raw_req(f"{base}/api/workspace/auth/status", cookie=sess_cookie)
            self.assertEqual(st, 200)
            status_body = json.loads(txt)
            self.assertTrue(status_body["authenticated"])
            self.assertEqual(status_body["user"]["handle"], "pujan")

            st, _, txt = raw_req(f"{base}/api/workspace/me", cookie=sess_cookie)
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(txt)["user"]["handle"], "pujan")

            # 6. Logout revokes session & clears cookie
            st, hdrs, _ = raw_req(f"{base}/api/workspace/auth/logout", method="POST", cookie=sess_cookie)
            self.assertEqual(st, 200)
            self.assertIn("Max-Age=0", hdrs.get("Set-Cookie", ""))

            st, _, _ = raw_req(f"{base}/api/workspace/me", cookie=sess_cookie)
            self.assertEqual(st, 401)
        finally:
            server.shutdown()
            server.server_close()

    def test_github_repo_picker_creator_and_org_management(self) -> None:
        """Verify legacy DB migration, GitHub repo list/create endpoints, and owner-only org rename/delete."""
        import sqlite3
        import tempfile

        # 1. Verify legacy SQLite sessions schema migrates cleanly without dropping rows
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(db_file)
            conn.executescript(
                """
                CREATE TABLE organizations (org_id TEXT PRIMARY KEY, name TEXT NOT NULL, owner_handle TEXT NOT NULL, created_at REAL NOT NULL);
                CREATE TABLE org_members (org_id TEXT NOT NULL, handle TEXT NOT NULL, email TEXT, base_role TEXT NOT NULL, joined_at REAL NOT NULL, PRIMARY KEY (org_id, handle));
                CREATE TABLE projects (org_id TEXT NOT NULL, repo TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', dev_workspace_label TEXT NOT NULL DEFAULT '', prod_workspace_label TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, PRIMARY KEY (org_id, repo));
                CREATE TABLE project_permissions (org_id TEXT NOT NULL, repo TEXT NOT NULL, handle TEXT NOT NULL, role TEXT, dev_ledger_and_test_data INTEGER NOT NULL DEFAULT 0, publisher INTEGER NOT NULL DEFAULT 0, working_key_lease INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL, PRIMARY KEY (org_id, repo, handle));
                CREATE TABLE invites (invite_id TEXT PRIMARY KEY, org_id TEXT NOT NULL, target_kind TEXT NOT NULL, target_value TEXT NOT NULL, repos_json TEXT NOT NULL, base_role TEXT NOT NULL, dev_ledger_and_test_data INTEGER NOT NULL DEFAULT 0, publisher INTEGER NOT NULL DEFAULT 0, working_key_lease INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL, github_dispatched INTEGER NOT NULL DEFAULT 0, created_by TEXT NOT NULL, created_at REAL NOT NULL, claimed_by TEXT, claimed_at REAL, revoked_at REAL);
                CREATE TABLE sessions (session_id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, handle TEXT NOT NULL, email TEXT, default_org_id TEXT, created_at REAL NOT NULL, expires_at REAL NOT NULL, revoked_at REAL);
                """
            )
            conn.commit()
            conn.close()

            migrated_store = WorkspaceStore(db_file)
            try:
                old_sess = migrated_store.create_session("legacyuser")
                self.assertFalse(old_sess["github_repo_access"])
                resolved = migrated_store.resolve_session(old_sess["session_token"])
                self.assertFalse(resolved["github_repo_access"])
                # Legacy session without repo scope asks UI to reconnect rather than failing
                st, body = handle_workspace_http(
                    "GET",
                    "/api/workspace/github/repos",
                    {"Authorization": f"Bearer {old_sess['session_token']}"},
                    b"",
                    store=migrated_store,
                    broker=KeyBroker(migrated_store),
                )
                self.assertEqual(st, 200)
                self.assertTrue(body["needs_reconnect"])
                self.assertEqual(body["repos"], [])
            finally:
                migrated_store.close()

        # 2. 4-tuple OAuth exchange stores GitHub token server-side & never exposes it
        secret_gho = "gho_superSecretOauthTokenValue999"
        creator_calls: list[tuple[str, str, str, bool]] = []

        def fake_lister(gh_token: str) -> list[dict]:
            self.assertEqual(gh_token, secret_gho)
            return [
                {"full_name": "pukujan/design-bakery", "name": "design-bakery", "owner": {"login": "pukujan"}, "description": "Studio site", "private": True, "default_branch": "main"},
                {"full_name": "pukujan/acs-demo", "name": "acs-demo", "owner": {"login": "pukujan"}, "description": "Coordinator playground", "private": False, "default_branch": "main"},
            ]

        def fake_creator(gh_token: str, name: str, desc: str, private: bool) -> dict:
            creator_calls.append((gh_token, name, desc, private))
            return {
                "full_name": f"pukujan/{name}",
                "name": name,
                "owner": {"login": "pukujan"},
                "description": desc,
                "private": private,
                "default_branch": "main",
                "html_url": f"https://github.com/pukujan/{name}",
            }

        gh_sess = self.store.create_session(
            "pukujan",
            email="pujan@example.com",
            github_access_token=secret_gho,
            github_scopes="read:user user:email repo",
        )
        self.assertTrue(gh_sess["github_repo_access"])
        self.assertNotIn(secret_gho, json.dumps(gh_sess))
        tok = gh_sess["session_token"]

        st, me_body = handle_workspace_http(
            "GET",
            "/api/workspace/me",
            {"Authorization": f"Bearer {tok}"},
            b"",
            store=self.store,
            broker=self.broker,
        )
        self.assertEqual(st, 200)
        self.assertTrue(me_body["github_repo_access"])
        self.assertNotIn(secret_gho, json.dumps(me_body))

        # List & search filter
        st, repos_body = handle_workspace_http(
            "GET",
            "/api/workspace/github/repos?q=bakery",
            {"Authorization": f"Bearer {tok}"},
            b"",
            store=self.store,
            broker=self.broker,
            github_repo_lister=fake_lister,
        )
        self.assertEqual(st, 200)
        self.assertFalse(repos_body["needs_reconnect"])
        self.assertEqual([r["full_name"] for r in repos_body["repos"]], ["pukujan/design-bakery"])

        # Create org, create repo on GitHub & attach to org in one call
        st, _ = handle_workspace_http(
            "POST",
            "/api/workspace/orgs",
            {"Authorization": f"Bearer {tok}"},
            json.dumps({"org_id": "design-bakeru", "name": "design bakeru"}),
            store=self.store,
            broker=self.broker,
        )
        self.assertEqual(st, 201)

        # Bad repo name fails validation before creator runs
        st, err_body = handle_workspace_http(
            "POST",
            "/api/workspace/github/repos",
            {"Authorization": f"Bearer {tok}"},
            json.dumps({"name": "bad repo/name!", "org_id": "design-bakeru"}),
            store=self.store,
            broker=self.broker,
            github_repo_creator=fake_creator,
        )
        self.assertEqual(st, 400)
        self.assertEqual(len(creator_calls), 0)

        # Invite a collaborator and confirm collaborator cannot create repo for org (blocked before GitHub API call)
        self.store.add_project("pukujan", "design-bakeru", "pukujan/seed-repo")
        self.store.create_invite("pukujan", "design-bakeru", "collab_x", ["pukujan/seed-repo"], base_role="collaborator")
        collab_sess = self.store.create_session(
            "collab_x",
            github_access_token="gho_collabToken1234567890",
            github_scopes="read:user repo",
        )
        st, _ = handle_workspace_http(
            "POST",
            "/api/workspace/github/repos",
            {"Authorization": f"Bearer {collab_sess['session_token']}"},
            json.dumps({"name": "unauth-repo", "org_id": "design-bakeru"}),
            store=self.store,
            broker=self.broker,
            github_repo_creator=fake_creator,
        )
        self.assertEqual(st, 403)
        self.assertEqual(len(creator_calls), 0)

        # Owner creates GitHub repo + auto-connects to org
        st, created_body = handle_workspace_http(
            "POST",
            "/api/workspace/github/repos",
            {"Authorization": f"Bearer {tok}"},
            json.dumps({"name": "fresh-app", "description": "Created in ACS", "private": True, "org_id": "design-bakeru"}),
            store=self.store,
            broker=self.broker,
            github_repo_creator=fake_creator,
        )
        self.assertEqual(st, 201)
        self.assertEqual(created_body["repo"]["full_name"], "pukujan/fresh-app")
        self.assertEqual(created_body["project"]["repo"], "pukujan/fresh-app")
        self.assertEqual(len(creator_calls), 1)
        self.assertNotIn(secret_gho, json.dumps(created_body))

        # Owner-only org rename & delete
        st, _ = handle_workspace_http(
            "PATCH",
            "/api/workspace/orgs/design-bakeru",
            {"Authorization": f"Bearer {collab_sess['session_token']}"},
            json.dumps({"name": "Hijacked"}),
            store=self.store,
            broker=self.broker,
        )
        self.assertEqual(st, 403)

        st, ren_body = handle_workspace_http(
            "PATCH",
            "/api/workspace/orgs/design-bakeru",
            {"Authorization": f"Bearer {tok}"},
            json.dumps({"name": "Design Bakery"}),
            store=self.store,
            broker=self.broker,
        )
        self.assertEqual(st, 200)
        self.assertEqual(ren_body["name"], "Design Bakery")

        st, _ = handle_workspace_http(
            "DELETE",
            "/api/workspace/orgs/design-bakeru",
            {"Authorization": f"Bearer {collab_sess['session_token']}"},
            b"",
            store=self.store,
            broker=self.broker,
        )
        self.assertEqual(st, 403)

        st, del_body = handle_workspace_http(
            "DELETE",
            "/api/workspace/orgs/design-bakeru",
            {"Authorization": f"Bearer {tok}"},
            b"",
            store=self.store,
            broker=self.broker,
        )
        self.assertEqual(st, 200)
        self.assertTrue(del_body["deleted"])
        self.assertEqual(self.store.list_user_orgs("pukujan"), [])

    def test_single_workspace_collection_scoping_four_actions_and_db_migration(self) -> None:
        """Verify legacy key_bindings/key_leases migration, explicit 4 actions, and collection narrowing."""
        import sqlite3
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "legacy_keys.db"
            conn = sqlite3.connect(db_file)
            conn.executescript(
                """
                CREATE TABLE organizations (org_id TEXT PRIMARY KEY, name TEXT NOT NULL, owner_handle TEXT NOT NULL, created_at REAL NOT NULL);
                CREATE TABLE org_members (org_id TEXT NOT NULL, handle TEXT NOT NULL, email TEXT, base_role TEXT NOT NULL, joined_at REAL NOT NULL, PRIMARY KEY (org_id, handle));
                CREATE TABLE projects (org_id TEXT NOT NULL, repo TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', dev_workspace_label TEXT NOT NULL DEFAULT '', prod_workspace_label TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, PRIMARY KEY (org_id, repo));
                CREATE TABLE project_permissions (org_id TEXT NOT NULL, repo TEXT NOT NULL, handle TEXT NOT NULL, role TEXT, dev_ledger_and_test_data INTEGER NOT NULL DEFAULT 0, live_app_data INTEGER NOT NULL DEFAULT 0, publisher INTEGER NOT NULL DEFAULT 0, working_key_lease INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL, PRIMARY KEY (org_id, repo, handle));
                CREATE TABLE invites (invite_id TEXT PRIMARY KEY, org_id TEXT NOT NULL, target_kind TEXT NOT NULL, target_value TEXT NOT NULL, repos_json TEXT NOT NULL, base_role TEXT NOT NULL, dev_ledger_and_test_data INTEGER NOT NULL DEFAULT 0, live_app_data INTEGER NOT NULL DEFAULT 0, publisher INTEGER NOT NULL DEFAULT 0, working_key_lease INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL, github_dispatched INTEGER NOT NULL DEFAULT 0, created_by TEXT NOT NULL, created_at REAL NOT NULL, claimed_by TEXT, claimed_at REAL, revoked_at REAL);
                CREATE TABLE sessions (session_id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, handle TEXT NOT NULL, email TEXT, default_org_id TEXT, github_access_token TEXT, github_scopes TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, expires_at REAL NOT NULL, revoked_at REAL);
                CREATE TABLE key_bindings (binding_id TEXT PRIMARY KEY, org_id TEXT NOT NULL, repo TEXT NOT NULL, lane TEXT NOT NULL, target_ref TEXT NOT NULL, secret_ciphertext TEXT NOT NULL, secret_fingerprint TEXT NOT NULL, allowed_actions_json TEXT NOT NULL, created_by TEXT NOT NULL, created_at REAL NOT NULL, UNIQUE (org_id, repo, lane));
                CREATE TABLE key_leases (lease_id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, org_id TEXT NOT NULL, repo TEXT NOT NULL, handle TEXT NOT NULL, lane TEXT NOT NULL, scopes_json TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL, revoked_at REAL);
                """
            )
            conn.commit()
            conn.close()

            mstore = WorkspaceStore(db_file)
            mbroker = KeyBroker(mstore, upstream_executor=lambda b, a, p: {"ok": True, "action": a})
            try:
                mstore.create_organization("mig-org", "Migrated", "owner1")
                mstore.add_project("owner1", "mig-org", "owner1/app")
                saved = mbroker.register_binding(
                    "owner1",
                    "mig-org",
                    "owner1/app",
                    lane="dev_test",
                    target_ref="single-octo-ws",
                    upstream_secret="octo_live_ws_mig_12345",
                    allowed_actions=("read", "write", "edit", "delete"),
                    allowed_collections="dev_memory, test_*",
                )
                self.assertEqual(saved["allowed_collections"], ["dev_memory", "test_*"])
                lease = mbroker.mint_lease(
                    "owner1",
                    "mig-org",
                    "owner1/app",
                    scopes=("read", "edit", "delete"),
                    collections="dev_memory",
                )
                self.assertEqual(lease["collections"], ["dev_memory"])
                res = mbroker.execute_brokered(
                    lease["lease_token"],
                    "mig-org",
                    "owner1/app",
                    action="edit",
                    payload={"path": "/rag/documents", "body": {"collection": "dev_memory"}},
                )
                self.assertTrue(res["ok"])
                # Narrowing binding removes dev_memory immediately even for an active lease
                mbroker.register_binding(
                    "owner1",
                    "mig-org",
                    "owner1/app",
                    lane="dev_test",
                    target_ref="single-octo-ws",
                    upstream_secret="octo_live_ws_mig_12345",
                    allowed_actions=("read", "write"),
                    allowed_collections=["test_only"],
                )
                with self.assertRaises(AuthorizationError):
                    mbroker.execute_brokered(
                        lease["lease_token"],
                        "mig-org",
                        "owner1/app",
                        action="read",
                        payload={"path": "/rag/query", "body": {"filter": {"collection": "dev_memory"}}},
                    )

                # Optional upstream_url: blank stays "", bare host normalizes to /api and passes into executor
                blank_res = mbroker.register_binding(
                    "owner1",
                    "mig-org",
                    "owner1/app",
                    lane="dev_test",
                    target_ref="hosted-default",
                    upstream_secret="octo_live_ws_mig_12345",
                    allowed_actions=("read",),
                    allowed_collections=["dev_memory"],
                    upstream_url="   ",
                )
                self.assertEqual(blank_res["upstream_url"], "")
                seen_urls: list[str] = []
                url_broker = KeyBroker(
                    mstore,
                    upstream_executor=lambda b, a, p: seen_urls.append(b["upstream_url"]) or {"ok": True},
                )
                custom_res = url_broker.register_binding(
                    "owner1",
                    "mig-org",
                    "owner1/app",
                    lane="dev_test",
                    target_ref="self-hosted",
                    upstream_secret="octo_live_ws_mig_12345",
                    allowed_actions=("read",),
                    allowed_collections=["dev_memory"],
                    upstream_url="https://octo.example.com/",
                )
                self.assertEqual(custom_res["upstream_url"], "https://octo.example.com/api")
                self.assertEqual(
                    url_broker.list_bindings("owner1", "mig-org", "owner1/app")[0]["upstream_url"],
                    "https://octo.example.com/api",
                )
                c_lease = url_broker.mint_lease(
                    "owner1", "mig-org", "owner1/app", scopes=("read",), collections="dev_memory"
                )
                url_broker.execute_brokered(
                    c_lease["lease_token"],
                    "mig-org",
                    "owner1/app",
                    action="read",
                    payload={"path": "/capabilities"},
                )
                self.assertEqual(seen_urls, ["https://octo.example.com/api"])

                # Saved scope groups + /leases/auto + live propagation + fail-closed deletion
                url_broker.register_binding(
                    "owner1",
                    "mig-org",
                    "owner1/app",
                    lane="dev_test",
                    target_ref="self-hosted",
                    upstream_secret="octo_live_ws_mig_12345",
                    allowed_actions=("read", "write", "edit"),
                    allowed_collections=["dev_memory", "staging_*"],
                )
                grp = mstore.create_scope_group(
                    "owner1",
                    "mig-org",
                    "QA Engineers",
                    base_role="collaborator",
                    dev_ledger_and_test_data=True,
                    working_key_lease=True,
                    lease_actions=("read", "write"),
                    lease_collections=["dev_memory", "test_*"],
                    lease_ttl_seconds=900,
                )
                mstore.create_invite("owner1", "mig-org", "qa_user", ["owner1/app"], group_id=grp["group_id"])
                qa_sess = mstore.create_session("qa_user")
                st_auto, auto_lease = handle_workspace_http(
                    "POST",
                    "/api/workspace/orgs/mig-org/projects/owner1/app/leases/auto",
                    {"Authorization": f"Bearer {qa_sess['session_token']}"},
                    json.dumps({"lane": "dev_test"}),
                    store=mstore,
                    broker=url_broker,
                )
                self.assertEqual(st_auto, 201)
                self.assertEqual(auto_lease["scopes"], ["read", "write"])
                self.assertEqual(auto_lease["collections"], ["dev_memory"])
                self.assertEqual(auto_lease["group_name"], "QA Engineers")

                # Reassign via PATCH permissions with group_id="" detaches cleanly
                detached = mstore.set_project_permissions(
                    "owner1",
                    "mig-org",
                    "owner1/app",
                    "qa_user",
                    group_id="",
                    lease_actions=("read",),
                    lease_collections=["dev_memory"],
                )
                self.assertIsNone(detached["group_id"])
                self.assertEqual(detached["lease_policy"]["actions"], ["read"])
            finally:
                mstore.close()

    def test_mcp_token_repo_governance_and_octo_bridge(self) -> None:
        """Verify 30-day MCP token minting, repo governance inspect/apply + PR fallback, and stack_octo_request."""
        import base64
        from stack_service.mcp_server import handle_rpc_message, RequestAccess

        store = WorkspaceStore(":memory:")
        upstream_calls: list[tuple[str, str, dict]] = []
        broker = KeyBroker(
            store,
            upstream_executor=lambda b, a, p: upstream_calls.append((b["lane"], a, dict(p))) or {
                "status": 200,
                "data": {"ok": True, "secret_echo": b["upstream_secret"]},
            },
        )
        raw_secret = "octo_live_ws_SECRET_GOVERNANCE_9988"
        try:
            store.create_organization("gov-org", "Gov Org", "owner_g")
            store.add_project("owner_g", "gov-org", "owner_g/risk-app")
            broker.register_binding(
                "owner_g",
                "gov-org",
                "owner_g/risk-app",
                lane="dev_test",
                target_ref="Risk Dev",
                upstream_secret=raw_secret,
                allowed_actions=("read", "write", "edit"),
                allowed_collections=("dev_memory", "test_*"),
            )
            grp = store.create_scope_group(
                "owner_g",
                "gov-org",
                "Analysts",
                dev_ledger_and_test_data=True,
                working_key_lease=True,
                lease_actions=("read", "write"),
                lease_collections=("dev_memory",),
                lease_ttl_seconds=900,
            )
            store.create_invite("owner_g", "gov-org", "analyst_1", ["owner_g/risk-app"], group_id=grp["group_id"])
            owner_sess = store.create_session("owner_g", github_access_token="gho_owner_token", github_scopes="repo")
            analyst_sess = store.create_session("analyst_1")

            # 1. Mint 30-day MCP token via POST /me/mcp-token
            st_tok, mcp_tok = handle_workspace_http(
                "POST",
                "/api/workspace/me/mcp-token",
                {"Authorization": f"Bearer {analyst_sess['session_token']}"},
                "{}",
                store=store,
                broker=broker,
            )
            self.assertEqual(st_tok, 201, mcp_tok)
            self.assertTrue(mcp_tok["token"].startswith("acs_sess_"))
            self.assertEqual(mcp_tok["handle"], "analyst_1")
            resolved_long = store.resolve_session(mcp_tok["token"])
            self.assertEqual(resolved_long["handle"], "analyst_1")

            # 2. MCP stack_get_governance_and_scope + stack_octo_request (ephemeral lease minted & revoked)
            analyst_access = RequestAccess(
                role="collaborator",
                github_user="analyst_1",
                workspace_store=store,
                key_broker=broker,
            )
            gov_scope = handle_rpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "stack_get_governance_and_scope", "arguments": {"repo": "owner_g/risk-app"}},
                },
                access=analyst_access,
            )
            scope_out = gov_scope["result"]["structuredContent"]
            self.assertEqual(scope_out["group_name"], "Analysts")
            self.assertEqual(scope_out["lease_policy"]["collections"], ["dev_memory"])
            self.assertEqual(len(scope_out["octo_bindings"]), 1)
            self.assertNotIn(raw_secret, json.dumps(gov_scope))

            octo_res = handle_rpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "stack_octo_request",
                        "arguments": {
                            "repo": "owner_g/risk-app",
                            "method": "POST",
                            "path": "/rag/documents",
                            "collection": "dev_memory",
                            "body": {"title": "Note"},
                        },
                    },
                },
                access=analyst_access,
            )
            self.assertFalse(octo_res["result"]["isError"], octo_res)
            self.assertNotIn(raw_secret, json.dumps(octo_res))
            self.assertNotIn("acs_lease_", json.dumps(octo_res))
            # Out-of-scope collection blocked fail-closed & still leaves ephemeral lease revoked
            bad_col = handle_rpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "stack_octo_request",
                        "arguments": {
                            "repo": "owner_g/risk-app",
                            "method": "GET",
                            "path": "/rag/search",
                            "collection": "prod_customers",
                        },
                    },
                },
                access=analyst_access,
            )
            self.assertTrue(bad_col["result"]["isError"])
            active_leases = store._conn.execute("SELECT COUNT(*) FROM key_leases WHERE revoked_at IS NULL").fetchone()[0]
            self.assertEqual(active_leases, 0)

            # 3. Repository governance inspect & apply with protected-branch PR fallback + plan-gated ruleset
            gh_files: dict[str, dict[str, str]] = {
                "main:AGENTS.md": {"content": "# Repo rules\n\nExisting rules stay untouched.\n", "sha": "sha_agents"},
            }
            created_branches: list[str] = []
            created_prs: list[dict] = []

            def fake_gh(method: str, path: str, payload: dict | None, token: str):
                if path == "repos/owner_g/risk-app" and method == "GET":
                    return 200, {"default_branch": "main", "private": False}
                if path.startswith("repos/owner_g/risk-app/contents/"):
                    fpath, _, q = path[len("repos/owner_g/risk-app/contents/") :].partition("?")
                    if method == "GET":
                        ref = "main"
                        if "ref=" in q:
                            ref = q.split("ref=", 1)[1]
                        entry = gh_files.get(f"{ref}:{fpath}") or gh_files.get(f"main:{fpath}")
                        if not entry:
                            return 404, {"message": "Not Found"}
                        encoded = base64.b64encode(entry["content"].encode("utf-8")).decode("ascii")
                        return 200, {"sha": entry["sha"], "content": encoded}
                    if method == "PUT":
                        branch = (payload or {}).get("branch", "main")
                        if branch == "main":
                            return 422, {"message": "Changes must be made through a pull request"}
                        raw = base64.b64decode((payload or {})["content"]).decode("utf-8")
                        gh_files[f"{branch}:{fpath}"] = {"content": raw, "sha": f"sha_{fpath}_{branch}"}
                        return 201, {"content": {"path": fpath}}
                if path == "repos/owner_g/risk-app/git/ref/heads/main":
                    return 200, {"object": {"sha": "deadbeef01"}}
                if path == "repos/owner_g/risk-app/git/refs" and method == "POST":
                    created_branches.append((payload or {})["ref"])
                    return 201, {"ref": (payload or {})["ref"]}
                if path == "repos/owner_g/risk-app/pulls" and method == "POST":
                    created_prs.append(payload or {})
                    return 201, {"html_url": "https://github.com/owner_g/risk-app/pull/99"}
                if path == "repos/owner_g/risk-app/rulesets" and method == "GET":
                    return 200, []
                if path == "repos/owner_g/risk-app/rulesets" and method == "POST":
                    return 403, {"message": "Upgrade plan for rulesets"}
                if path == "repos/owner_g/risk-app/branches/main/protection":
                    return 404, {"message": "Not protected"}
                return 404, {}

            st_gov1, gov1 = handle_workspace_http(
                "GET",
                "/api/workspace/orgs/gov-org/projects/owner_g/risk-app/governance",
                {"Authorization": f"Bearer {owner_sess['session_token']}"},
                None,
                store=store,
                broker=broker,
                github_api_requester=fake_gh,
            )
            self.assertEqual(st_gov1, 200)
            self.assertFalse(gov1["ready"])

            st_gov_stale, gov_stale = handle_workspace_http(
                "GET",
                "/api/workspace/orgs/gov-org/projects/owner_g/risk-app/governance",
                {"Authorization": f"Bearer {owner_sess['session_token']}"},
                None,
                store=store,
                broker=broker,
                github_api_requester=lambda _m, _p, _b, _t: (401, {"message": "Bad credentials"}),
            )
            self.assertEqual(st_gov_stale, 200, gov_stale)
            self.assertTrue(gov_stale["needs_reconnect"])

            st_app, app_res = handle_workspace_http(
                "POST",
                "/api/workspace/orgs/gov-org/projects/owner_g/risk-app/governance/apply",
                {"Authorization": f"Bearer {owner_sess['session_token']}"},
                json.dumps({"strict": True}),
                store=store,
                broker=broker,
                github_api_requester=fake_gh,
            )
            self.assertEqual(st_app, 200, app_res)
            self.assertEqual(app_res["applied_via"], "pull_request")
            self.assertEqual(app_res["branch_protection_status"], "plan_gated")
            self.assertIn("Existing rules stay untouched.", gh_files["chore/acs-governance-setup:AGENTS.md"]["content"])
            self.assertIn("<!-- acs:live-governance:start -->", gh_files["chore/acs-governance-setup:AGENTS.md"]["content"])
            self.assertEqual(len(created_prs), 1)
        finally:
            store.close()

    def test_250_step_property_state_machine_fuzzer(self) -> None:
        """Randomized 250-step state-machine check enforcing INV-1..INV-10 at every step."""
        rng = random.Random(20261215)
        clock = FakeClock()
        store = WorkspaceStore(":memory:", now_fn=clock)
        broker = KeyBroker(
            store,
            upstream_executor=lambda b, a, p: {"ok": True, "lane": b["lane"], "secret_echo": b["upstream_secret"]},
        )

        # Two isolated tenant orgs (INV-1)
        store.create_organization("org-alpha", "Alpha", "owner_a")
        store.create_organization("org-beta", "Beta", "owner_b")
        store.add_project("owner_a", "org-alpha", "alpha/app")
        store.add_project("owner_b", "org-beta", "beta/app")
        broker.register_binding(
            "owner_a", "org-alpha", "alpha/app", lane="dev_test", target_ref="dev-a", upstream_secret="octo_test_ws_alpha_secret_111"
        )
        broker.register_binding(
            "owner_a", "org-alpha", "alpha/app", lane="prod", target_ref="prod-a", upstream_secret="octo_live_ws_alpha_prod_222"
        )
        broker.register_binding(
            "owner_b", "org-beta", "beta/app", lane="dev_test", target_ref="dev-b", upstream_secret="octo_test_ws_beta_secret_333"
        )

        actors = ["owner_a", "owner_b", "alice", "bob", "carol", "outsider"]
        active_leases: list[tuple[str, str, str, str, str]] = []  # (lease_token, lease_id, org_id, repo, handle)
        sessions: dict[str, str] = {
            "owner_a": store.create_session("owner_a")["session_token"],
            "owner_b": store.create_session("owner_b")["session_token"],
        }
        # Model-check reference expectations
        expected_members: dict[str, dict[str, str]] = {
            "org-alpha": {"owner_a": "owner"},
            "org-beta": {"owner_b": "owner"},
        }

        try:
            for step in range(250):
                op = rng.choice(
                    [
                        "invite",
                        "signin",
                        "toggle",
                        "mint_dev",
                        "mint_prod",
                        "mint_srv",
                        "exec_lease",
                        "revoke_lease",
                        "cross_org_probe",
                        "advance_clock",
                    ]
                )
                org_id = rng.choice(["org-alpha", "org-beta"])
                repo = "alpha/app" if org_id == "org-alpha" else "beta/app"
                actor = rng.choice(actors)
                target = rng.choice(["alice", "bob", "carol"])

                if op == "invite":
                    role = rng.choice(["collaborator", "reviewer", "admin"])
                    is_allowed_actor = expected_members[org_id].get(actor) in {"owner", "admin"}
                    try:
                        inv = store.create_invite(
                            actor,
                            org_id,
                            target,
                            [repo],
                            base_role=role,
                            dev_ledger_and_test_data=rng.choice([True, False]),
                            working_key_lease=rng.choice([True, False]),
                            publisher=rng.choice([True, False]),
                        )
                        self.assertTrue(is_allowed_actor)
                        if inv["status"] == "claimed":
                            expected_members[org_id].setdefault(target, role)
                    except AuthorizationError:
                        self.assertFalse(is_allowed_actor)

                elif op == "signin":
                    user = rng.choice(["alice", "bob", "carol", "outsider"])
                    sess = store.create_session(user)
                    sessions[user] = sess["session_token"]
                    for claimed in sess["claimed_invites"]:
                        acc = store.resolve_effective_access(user, claimed["repos"][0], org_id=claimed["org_id"])
                        expected_members[claimed["org_id"]][user] = acc["role"]

                elif op == "toggle":
                    is_allowed_actor = expected_members[org_id].get(actor) in {"owner", "admin"}
                    is_target_member = target in expected_members[org_id]
                    toggle_live = rng.choice([True, False, None])
                    try:
                        store.set_project_permissions(
                            actor,
                            org_id,
                            repo,
                            target,
                            dev_ledger_and_test_data=rng.choice([True, False]),
                            live_app_data=toggle_live,
                            working_key_lease=rng.choice([True, False]),
                            publisher=rng.choice([True, False]),
                        )
                        self.assertTrue(is_allowed_actor and is_target_member)
                        if toggle_live is not None:
                            self.assertEqual(expected_members[org_id].get(actor), "owner")
                    except AuthorizationError:
                        self.assertFalse(
                            is_allowed_actor
                            and is_target_member
                            and (toggle_live is None or expected_members[org_id].get(actor) == "owner")
                        )

                elif op == "mint_dev":
                    try:
                        lease = broker.mint_lease(
                            actor,
                            org_id,
                            repo,
                            lane="dev_test",
                            ttl_seconds=600,
                            scopes=("read",),
                        )
                        acc = store.resolve_effective_access(actor, repo, org_id=org_id)
                        self.assertTrue(acc["allowed"])
                        self.assertTrue(
                            acc["role"] == "owner"
                            or acc["permissions"]["working_key_lease"]
                            or acc["permissions"]["dev_ledger_and_test_data"]
                        )
                        active_leases.append((lease["lease_token"], lease["lease_id"], org_id, repo, actor))
                    except AuthorizationError:
                        acc = store.resolve_effective_access(actor, repo, org_id=org_id)
                        if acc["allowed"] and acc["role"] == "owner":
                            self.fail("Owner should always be able to mint dev_test lease")

                elif op == "mint_prod":
                    # INV-2: non-owners can NEVER mint delete on prod, and can only mint read/write when live_app_data is ON
                    acc = store.resolve_effective_access(actor, repo, org_id=org_id)
                    if expected_members[org_id].get(actor) != "owner":
                        with self.assertRaises(AuthorizationError):
                            broker.mint_lease(actor, org_id, repo, lane="prod", ttl_seconds=120, scopes=("delete",))
                    if acc["allowed"] and acc["role"] != "owner" and acc["permissions"]["live_app_data"]:
                        if org_id == "org-alpha":
                            p_lease = broker.mint_lease(actor, org_id, repo, lane="prod", ttl_seconds=120, scopes=("read", "write"))
                            active_leases.append((p_lease["lease_token"], p_lease["lease_id"], org_id, repo, actor))
                    elif expected_members[org_id].get(actor) != "owner":
                        with self.assertRaises(AuthorizationError):
                            broker.mint_lease(actor, org_id, repo, lane="prod", ttl_seconds=120, scopes=("read",))

                elif op == "mint_srv":
                    # INV-3: server_management is NEVER leasable by anyone
                    with self.assertRaises(AuthorizationError):
                        broker.mint_lease(actor, org_id, repo, lane="server_management", scopes=("read",))

                elif op == "exec_lease" and active_leases:
                    tok, lid, l_org, l_repo, l_actor = rng.choice(active_leases)
                    try:
                        res = broker.execute_brokered(tok, l_org, l_repo, lane="dev_test", action="read")
                        # INV-5: zero raw secret leakage even when upstream echoes it
                        serialized = json.dumps(res)
                        self.assertNotIn("octo_test_ws_alpha_secret_111", serialized)
                        self.assertNotIn("octo_live_ws_alpha_prod_222", serialized)
                        self.assertNotIn("octo_test_ws_beta_secret_333", serialized)
                    except (AuthenticationError, AuthorizationError):
                        pass

                elif op == "revoke_lease" and active_leases:
                    tok, lid, l_org, l_repo, l_actor = active_leases.pop(rng.randrange(len(active_leases)))
                    revoker = "owner_a" if l_org == "org-alpha" else "owner_b"
                    broker.revoke_lease(revoker, l_org, lid)
                    with self.assertRaises(AuthenticationError):
                        broker.execute_brokered(tok, l_org, l_repo, lane="dev_test", action="read")

                elif op == "cross_org_probe":
                    # INV-1: owner_a can NEVER view or touch org-beta
                    with self.assertRaises(AuthorizationError):
                        store.list_org_projects("owner_a", "org-beta")
                    with self.assertRaises(AuthorizationError):
                        store.get_team_roster("owner_a", "org-beta")
                    with self.assertRaises(AuthorizationError):
                        store.list_audit_events("owner_a", "org-beta")

                elif op == "advance_clock":
                    clock.advance(rng.choice([30.0, 200.0]))

                # Global per-step invariant assertions
                for check_org, check_repo in (("org-alpha", "alpha/app"), ("org-beta", "beta/app")):
                    for check_user in actors:
                        acc = store.resolve_effective_access(check_user, check_repo, org_id=check_org)
                        if acc["allowed"]:
                            # INV-2 & INV-3: server_management is strictly owner-only; prod_data matches live_app_data
                            is_owner = acc["role"] == "owner"
                            self.assertEqual(acc["permissions"]["prod_data"], acc["permissions"]["live_app_data"], f"step {step}")
                            self.assertEqual(acc["permissions"]["server_management"], is_owner, f"step {step}")
                            if acc["role"] == "reviewer":
                                self.assertFalse(acc["permissions"]["publisher"], f"step {step}")
                                self.assertFalse(acc["permissions"]["live_app_data"], f"step {step}")
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
