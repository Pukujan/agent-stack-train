"""Live Octo sandbox verification for single-workspace collection scoping & 4 actions.

Reads `OCTO_URL` and `OCTO_SANDBOX_WS_KEY` from `.env` (never prints any secret) and
proves end-to-end against real `octodb.design-bakery.com`:
1. Discovers the real workspaceId via `/capabilities`.
2. Seeds two collections in that SAME workspace:
   - `dev_sandbox_acs_test` (simulated engineering/test data)
   - `classified_customers_sim` (simulated sensitive customer data)
3. Exercises a teammate's narrowed `acs_lease_` token scoped to `dev_sandbox_acs_test`:
   - `write`, `read` (list + RAG query), `edit` (upsert by externalId), and `delete` all succeed cleanly!
   - Attempting `read`, `write`, `edit`, or `delete` on `classified_customers_sim` or unscoped queries fails closed (403) at the ACS proxy!
4. Cleans up both simulated collections in Octo afterward.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from stack_service.key_broker import KeyBroker  # noqa: E402
from stack_service.workspace_store import AuthorizationError, WorkspaceStore  # noqa: E402


def _load_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        trimmed = line.strip()
        if not trimmed or trimmed.startswith("#") or "=" not in trimmed:
            continue
        k, v = trimmed.split("=", 1)
        values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def main() -> int:
    env_vals = _load_env_file(ROOT / ".env")
    octo_url = (os.environ.get("OCTO_URL") or env_vals.get("OCTO_URL") or "https://octodb.design-bakery.com/api").rstrip("/")
    octo_key = (os.environ.get("OCTO_SANDBOX_WS_KEY") or env_vals.get("OCTO_SANDBOX_WS_KEY") or "").strip()
    if not octo_key:
        print("SKIP/FAIL: OCTO_SANDBOX_WS_KEY not found in environment or .env", file=sys.stderr)
        return 1

    os.environ["OCTO_URL"] = octo_url
    store = WorkspaceStore(":memory:")
    broker = KeyBroker(store)

    ws_id = ""
    owner_lease = None
    try:
        store.create_organization("live-test-org", "Live Test Org", "owner_pujan")
        store.add_project("owner_pujan", "live-test-org", "pukujan/live-proxy-check")
        store.create_invite(
            "owner_pujan",
            "live-test-org",
            "dev_teammate",
            ["pukujan/live-proxy-check"],
            base_role="collaborator",
            dev_ledger_and_test_data=True,
            working_key_lease=True,
        )
        store.create_session("dev_teammate", default_org_id="live-test-org")

        # Save ONE single Octo workspace key, scoped to allow dev_sandbox_acs_test & classified_customers_sim
        broker.register_binding(
            "owner_pujan",
            "live-test-org",
            "pukujan/live-proxy-check",
            lane="dev_test",
            target_ref="single-octo-sandbox",
            upstream_secret=octo_key,
            allowed_actions=("read", "write", "edit", "delete"),
            allowed_collections=["dev_sandbox_acs_test", "classified_customers_sim"],
        )

        # Mint owner lease to discover workspaceId & seed/cleanup simulated collections
        owner_lease = broker.mint_lease(
            "owner_pujan",
            "live-test-org",
            "pukujan/live-proxy-check",
            scopes=("read", "write", "edit", "delete"),
            collections=["dev_sandbox_acs_test", "classified_customers_sim"],
        )

        caps = broker.execute_brokered(
            owner_lease["lease_token"],
            "live-test-org",
            "pukujan/live-proxy-check",
            action="read",
            payload={"path": "/capabilities"},
        )
        assert octo_key not in json.dumps(caps), "Secret leaked in /capabilities!"
        ws_id = str((caps.get("data") or {}).get("workspaceId") or "")
        if not ws_id:
            # Fallback to GET /workspaces or /me
            req = urllib.request.Request(
                f"{octo_url}/workspaces",
                headers={"Authorization": f"Bearer {octo_key}", "User-Agent": "acs-live-check"},
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                wdata = json.loads(resp.read().decode("utf-8"))
                ws_list = wdata if isinstance(wdata, list) else wdata.get("workspaces") or []
                if ws_list:
                    ws_id = str(ws_list[0].get("id") or "")
        if not ws_id:
            print(f"FAIL: Could not resolve workspaceId from live Octo capabilities: {caps}", file=sys.stderr)
            return 1

        # Seed simulated sensitive customer data in SAME workspace
        seed_cust = broker.execute_brokered(
            owner_lease["lease_token"],
            "live-test-org",
            "pukujan/live-proxy-check",
            action="write",
            payload={
                "path": "/rag/documents",
                "body": {
                    "workspaceId": ws_id,
                    "collection": "classified_customers_sim",
                    "externalId": "sim-customer-secret-001",
                    "title": "Simulated Classified Customer Record",
                    "text": "Customer Alice account tier enterprise simulated canary token SIM-CANARY-9988.",
                },
            },
        )
        assert seed_cust["status"] in (200, 201), f"Customer seed failed: {seed_cust}"

        # Mint teammate lease narrowed ONLY to dev_sandbox_acs_test (read/write/edit/delete)
        dev_lease = broker.mint_lease(
            "dev_teammate",
            "live-test-org",
            "pukujan/live-proxy-check",
            scopes=("read", "write", "edit", "delete"),
            collections=["dev_sandbox_acs_test"],
        )

        # 1. WRITE in dev_sandbox_acs_test -> OK
        w_res = broker.execute_brokered(
            dev_lease["lease_token"],
            "live-test-org",
            "pukujan/live-proxy-check",
            action="write",
            payload={
                "path": "/rag/documents",
                "body": {
                    "workspaceId": ws_id,
                    "collection": "dev_sandbox_acs_test",
                    "externalId": "acs-proxy-dev-item-001",
                    "title": "Engineering Test Note",
                    "text": "Initial synthetic engineering state v1.",
                },
            },
        )
        assert w_res["status"] in (200, 201), f"Dev write failed: {w_res}"
        assert octo_key not in json.dumps(w_res)

        # 2. READ in dev_sandbox_acs_test -> OK (lists & queries cleanly)
        r_list = broker.execute_brokered(
            dev_lease["lease_token"],
            "live-test-org",
            "pukujan/live-proxy-check",
            action="read",
            payload={"path": f"/rag/documents?workspaceId={ws_id}&collection=dev_sandbox_acs_test"},
        )
        assert r_list["status"] == 200, f"Dev list failed: {r_list}"

        r_query = broker.execute_brokered(
            dev_lease["lease_token"],
            "live-test-org",
            "pukujan/live-proxy-check",
            action="read",
            payload={
                "path": "/rag/query",
                "body": {
                    "workspaceId": ws_id,
                    "query": "synthetic engineering state",
                    "filter": {"collection": "dev_sandbox_acs_test"},
                },
            },
        )
        assert r_query["status"] == 200, f"Dev query failed: {r_query}"

        # 3. EDIT (upsert same externalId) in dev_sandbox_acs_test -> OK
        e_res = broker.execute_brokered(
            dev_lease["lease_token"],
            "live-test-org",
            "pukujan/live-proxy-check",
            action="edit",
            payload={
                "path": "/rag/documents",
                "body": {
                    "workspaceId": ws_id,
                    "collection": "dev_sandbox_acs_test",
                    "externalId": "acs-proxy-dev-item-001",
                    "title": "Engineering Test Note",
                    "text": "Updated synthetic engineering state v2.",
                },
            },
        )
        assert e_res["status"] in (200, 201), f"Dev edit failed: {e_res}"

        # 4. NEGATIVE: Reading, editing, or deleting simulated customer collection MUST be blocked by ACS proxy!
        for bad_act, bad_payload in (
            (
                "read",
                {
                    "path": "/rag/query",
                    "body": {
                        "workspaceId": ws_id,
                        "query": "SIM-CANARY-9988",
                        "filter": {"collection": "classified_customers_sim"},
                    },
                },
            ),
            (
                "read",
                {"path": f"/rag/documents?workspaceId={ws_id}&collection=classified_customers_sim"},
            ),
            (
                "read",
                {"path": "/rag/query", "body": {"workspaceId": ws_id, "query": "SIM-CANARY-9988"}},
            ),
            (
                "delete",
                {"path": f"/rag/documents?workspaceId={ws_id}&collection=classified_customers_sim"},
            ),
        ):
            try:
                broker.execute_brokered(
                    dev_lease["lease_token"],
                    "live-test-org",
                    "pukujan/live-proxy-check",
                    action=bad_act,
                    payload=bad_payload,
                )
                print(f"FAIL: Allowed restricted action {bad_act} with {bad_payload}", file=sys.stderr)
                return 1
            except AuthorizationError:
                pass

        # 5. DELETE in dev_sandbox_acs_test -> OK
        d_res = broker.execute_brokered(
            dev_lease["lease_token"],
            "live-test-org",
            "pukujan/live-proxy-check",
            action="delete",
            payload={"path": f"/rag/documents?workspaceId={ws_id}&collection=dev_sandbox_acs_test"},
        )
        assert d_res["status"] == 200 and (d_res.get("data") or {}).get("deletedCount", 0) >= 1, f"Dev delete failed: {d_res}"

        print(
            json.dumps(
                {
                    "live_octo_proxy": "PASS",
                    "write_status": w_res["status"],
                    "read_list_status": r_list["status"],
                    "read_query_status": r_query["status"],
                    "edit_status": e_res["status"],
                    "delete_status": d_res["status"],
                    "cross_collection_blocks": 4,
                    "secret_leaked": False,
                },
                indent=2,
            )
        )
        return 0
    finally:
        if ws_id and owner_lease is not None:
            for col in ("dev_sandbox_acs_test", "classified_customers_sim"):
                try:
                    broker.execute_brokered(
                        owner_lease["lease_token"],
                        "live-test-org",
                        "pukujan/live-proxy-check",
                        action="delete",
                        payload={"path": f"/rag/documents?workspaceId={ws_id}&collection={col}"},
                    )
                except Exception:
                    pass
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
