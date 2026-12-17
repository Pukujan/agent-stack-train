"""Layer 3 validation: Metamorphic invariance tests (M1 through M5).

Verifies that meaning-preserving transformations produce identical security
decisions, permission states, and scrubbed outputs:
- M1: Identifier normalization (`@MayaC ` + `Pukujan/NYC-Map-Agent` vs canonical)
- M2: Invite-before-login vs. login-before-invite convergence
- M3: Permission toggle path invariance (`False -> True -> False` vs `False`)
- M4: Multi-organization interleaving invariance (Org A mutations never perturb Org B)
- M5: Multi-encoding secret scrubbing invariance (raw, URL-encoded, Base64, Basic)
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

from stack_service.key_broker import KeyBroker, scrub_secret_variants  # noqa: E402
from stack_service.workspace_store import AuthorizationError, WorkspaceStore  # noqa: E402


class WorkspaceMetamorphicTests(unittest.TestCase):
    def test_m1_identifier_normalization_invariance(self) -> None:
        """M1: Equivalent handle/repo casings yield identical access & broker verdicts."""
        store = WorkspaceStore(":memory:")
        broker = KeyBroker(store, upstream_executor=lambda b, a, p: {"ok": True, "lane": b["lane"]})
        try:
            store.create_organization("Studio-One", "Studio One", "  @Pujan  ")
            store.add_project("PUJAN", "studio-one", "Pukujan/NYC-Map-Agent")
            broker.register_binding(
                "@pujan",
                "STUDIO-ONE",
                "pukujan/nyc-map-agent",
                lane="dev_test",
                target_ref="dev",
                upstream_secret="octo_test_ws_m1_norm_123456",
            )
            store.create_invite(
                "pujan",
                "studio-one",
                "  @MayaC ",
                ["Pukujan/NYC-Map-Agent"],
                base_role="collaborator",
                dev_ledger_and_test_data=True,
            )
            store.create_session("MAYAC")

            acc_a = store.resolve_effective_access("mayac", "pukujan/nyc-map-agent", org_id="studio-one")
            acc_b = store.resolve_effective_access("  @MayaC ", "Pukujan/NYC-Map-Agent", org_id="STUDIO-ONE")
            self.assertEqual(acc_a, acc_b)

            lease = broker.mint_lease("@MayaC", "STUDIO-ONE", "Pukujan/NYC-Map-Agent", lane="dev_test")
            res_a = broker.execute_brokered(lease["lease_token"], "studio-one", "pukujan/nyc-map-agent", lane="dev_test")
            res_b = broker.execute_brokered(lease["lease_token"], "STUDIO-ONE", "Pukujan/NYC-Map-Agent", lane="dev_test")
            self.assertEqual(res_a, res_b)
        finally:
            store.close()

    def test_m2_invite_and_signin_order_invariance(self) -> None:
        """M2: Inviting before first login vs. after login converges to identical permissions."""
        def run_order(signin_first: bool) -> dict:
            store = WorkspaceStore(":memory:")
            try:
                store.create_organization("studio", "Studio", "pujan")
                store.add_project("pujan", "studio", "pukujan/app")
                if signin_first:
                    store.create_session("jordan")
                    store.create_invite(
                        "pujan",
                        "studio",
                        "@jordan",
                        ["pukujan/app"],
                        base_role="collaborator",
                        dev_ledger_and_test_data=True,
                        publisher=False,
                        working_key_lease=True,
                    )
                else:
                    store.create_invite(
                        "pujan",
                        "studio",
                        "@jordan",
                        ["pukujan/app"],
                        base_role="collaborator",
                        dev_ledger_and_test_data=True,
                        publisher=False,
                        working_key_lease=True,
                    )
                    store.create_session("jordan")
                return store.resolve_effective_access("jordan", "pukujan/app", org_id="studio")
            finally:
                store.close()

        self.assertEqual(run_order(False), run_order(True))

    def test_m3_toggle_path_invariance(self) -> None:
        """M3: Toggling dev_test and live_app_data ON then OFF converges to denied state."""
        def setup_state(toggle_roundtrip: bool) -> tuple[dict, bool, bool]:
            store = WorkspaceStore(":memory:")
            broker = KeyBroker(store, upstream_executor=lambda b, a, p: {"ok": True})
            try:
                store.create_organization("studio", "Studio", "pujan")
                store.add_project("pujan", "studio", "pukujan/app")
                broker.register_binding(
                    "pujan", "studio", "pukujan/app", lane="dev_test", target_ref="dev", upstream_secret="octo_test_ws_m3_secret"
                )
                broker.register_binding(
                    "pujan", "studio", "pukujan/app", lane="prod", target_ref="prod", upstream_secret="octo_live_ws_m3_prod_secret"
                )
                store.create_invite("pujan", "studio", "maya", ["pukujan/app"], dev_ledger_and_test_data=False, live_app_data=False)
                sess = store.create_session("maya")
                if toggle_roundtrip:
                    store.set_project_permissions(
                        "pujan", "studio", "pukujan/app", "maya", dev_ledger_and_test_data=True, live_app_data=True, working_key_lease=True
                    )
                    store.set_project_permissions(
                        "pujan", "studio", "pukujan/app", "maya", dev_ledger_and_test_data=False, live_app_data=False, working_key_lease=False
                    )
                dev_denied = False
                prod_denied = False
                try:
                    broker.execute_brokered(sess["session_token"], "studio", "pukujan/app", lane="dev_test", action="read")
                except AuthorizationError:
                    dev_denied = True
                try:
                    broker.execute_brokered(sess["session_token"], "studio", "pukujan/app", lane="prod", action="write")
                except AuthorizationError:
                    prod_denied = True
                return store.resolve_effective_access("maya", "pukujan/app", org_id="studio"), dev_denied, prod_denied
            finally:
                store.close()

        self.assertEqual(setup_state(False), setup_state(True))
        self.assertTrue(setup_state(True)[1] and setup_state(True)[2])

    def test_m4_multi_org_interleaving_invariance(self) -> None:
        """M4: Heavy mutations in Org A never affect Org B roster, permissions, or decisions."""
        def run_with_noise(add_org_a_noise: bool) -> tuple[list, dict, list]:
            store = WorkspaceStore(":memory:")
            try:
                store.create_organization("org-a", "Org A", "owner_a")
                store.create_organization("org-b", "Org B", "owner_b")
                store.add_project("owner_b", "org-b", "b/repo")
                store.create_invite("owner_b", "org-b", "teammate_b", ["b/repo"], dev_ledger_and_test_data=True)
                store.create_session("teammate_b")
                store.record_decision("owner_b", "org-b", "b/repo", title="Keep B isolated")

                if add_org_a_noise:
                    store.add_project("owner_a", "org-a", "a/repo")
                    store.create_invite("owner_a", "org-a", "teammate_b", ["a/repo"], base_role="reviewer")
                    store.record_decision("owner_a", "org-a", "a/repo", title="Org A noise decision")
                    store.set_project_permissions("owner_a", "org-a", "a/repo", "teammate_b", dev_ledger_and_test_data=False)

                projects = store.list_org_projects("teammate_b", "org-b")
                roster = store.get_team_roster("owner_b", "org-b")
                decisions = store.list_decisions("teammate_b", "org-b", "b/repo")
                return projects, roster["members"], [d["title"] for d in decisions]
            finally:
                store.close()

        self.assertEqual(run_with_noise(False), run_with_noise(True))

    def test_m5_multi_encoding_secret_scrubbing_invariance(self) -> None:
        """M5: Raw, URL-encoded, Base64, and Basic-auth variants are all scrubbed equivalently."""
        raw_secret = "custom_upstream_key+with/special=chars99"
        variants = [
            raw_secret,
            urllib.parse.quote(raw_secret, safe=""),
            urllib.parse.quote_plus(raw_secret),
            base64.b64encode(raw_secret.encode()).decode(),
            base64.b64encode(f":{raw_secret}".encode()).decode(),
            base64.b64encode(f"user:{raw_secret}".encode()).decode(),
        ]
        for variant in variants:
            payload = {"echo": f"upstream returned {variant} in body", "nested": [variant]}
            scrubbed = json.dumps(scrub_secret_variants(payload, (raw_secret,)))
            self.assertNotIn(variant, scrubbed)
            self.assertNotIn(raw_secret, scrubbed)
            self.assertIn("[REDACTED]", scrubbed)

    def test_m6_collection_narrowing_monotonicity(self) -> None:
        """M6: Narrowing allowed collections can only reduce (never add) reachable targets."""
        store = WorkspaceStore(":memory:")
        broker = KeyBroker(store, upstream_executor=lambda b, a, p: {"ok": True})
        try:
            store.create_organization("org-m6", "Org M6", "owner_m6")
            store.add_project("owner_m6", "org-m6", "owner_m6/app")
            store.create_invite(
                "owner_m6",
                "org-m6",
                "eng_m6",
                ["owner_m6/app"],
                dev_ledger_and_test_data=True,
                working_key_lease=True,
            )
            store.create_session("eng_m6")

            broker.register_binding(
                "owner_m6",
                "org-m6",
                "owner_m6/app",
                lane="dev_test",
                target_ref="single-octo",
                upstream_secret="octo_live_ws_m6_secret",
                allowed_actions=("read", "write", "edit", "delete"),
                allowed_collections=["dev_memory", "test_*"],
            )
            wide_lease = broker.mint_lease(
                "eng_m6", "org-m6", "owner_m6/app", scopes=("read", "write", "edit"), collections=["dev_memory", "test_*"]
            )
            narrow_lease = broker.mint_lease(
                "eng_m6", "org-m6", "owner_m6/app", scopes=("read", "write", "edit"), collections=["dev_memory"]
            )

            probes = [
                ("read", {"path": "/rag/query", "body": {"filter": {"collection": "dev_memory"}}}),
                ("write", {"path": "/rag/documents", "body": {"collection": "test_qa"}}),
                ("edit", {"path": "/rag/documents", "body": {"collection": "test_staging"}}),
                ("read", {"path": "/rag/query", "body": {"filter": {"collection": "classified_customers"}}}),
            ]

            def verdict(tok: str, act: str, payload: dict) -> bool:
                try:
                    broker.execute_brokered(tok, "org-m6", "owner_m6/app", action=act, payload=payload)
                    return True
                except AuthorizationError:
                    return False

            for act, pld in probes:
                wide_ok = verdict(wide_lease["lease_token"], act, pld)
                narrow_ok = verdict(narrow_lease["lease_token"], act, pld)
                if narrow_ok:
                    self.assertTrue(wide_ok)
            self.assertTrue(verdict(wide_lease["lease_token"], "write", probes[1][1]))
            self.assertFalse(verdict(narrow_lease["lease_token"], "write", probes[1][1]))
            self.assertFalse(verdict(wide_lease["lease_token"], "read", probes[3][1]))
        finally:
            store.close()

    def test_m7_four_action_scope_monotonicity(self) -> None:
        """M7: Action scopes read/write/edit/delete are strictly monotone subsets of binding permissions."""
        store = WorkspaceStore(":memory:")
        broker = KeyBroker(store, upstream_executor=lambda b, a, p: {"ok": True, "action": a})
        try:
            store.create_organization("org-m7", "Org M7", "owner_m7")
            store.add_project("owner_m7", "org-m7", "owner_m7/app")
            store.create_invite(
                "owner_m7",
                "org-m7",
                "eng_m7",
                ["owner_m7/app"],
                base_role="admin",
                dev_ledger_and_test_data=True,
                working_key_lease=True,
            )
            store.create_session("eng_m7")

            # Admin enables read + edit (no write, no delete)
            broker.register_binding(
                "eng_m7",
                "org-m7",
                "owner_m7/app",
                lane="dev_test",
                target_ref="single-octo",
                upstream_secret="octo_live_ws_m7_secret",
                allowed_actions=("read", "edit"),
                allowed_collections=["dev_memory"],
            )
            lease_re = broker.mint_lease(
                "eng_m7", "org-m7", "owner_m7/app", scopes=("read", "edit"), collections=["dev_memory"]
            )
            lease_ro = broker.mint_lease(
                "eng_m7", "org-m7", "owner_m7/app", scopes=("read",), collections=["dev_memory"]
            )

            def act_ok(tok: str, act: str) -> bool:
                try:
                    broker.execute_brokered(
                        tok,
                        "org-m7",
                        "owner_m7/app",
                        action=act,
                        payload={"path": "/rag/documents", "body": {"collection": "dev_memory"}},
                    )
                    return True
                except AuthorizationError:
                    return False

            for act in ("read", "write", "edit", "delete"):
                if act_ok(lease_ro["lease_token"], act):
                    self.assertTrue(act_ok(lease_re["lease_token"], act))
            self.assertEqual([act_ok(lease_re["lease_token"], a) for a in ("read", "write", "edit", "delete")], [True, False, True, False])
            self.assertEqual([act_ok(lease_ro["lease_token"], a) for a in ("read", "write", "edit", "delete")], [True, False, False, False])
        finally:
            store.close()

    def test_m8_group_assignment_vs_direct_scope_equivalence(self) -> None:
        """M8: Teammate in a saved group vs. equivalent direct scope gets identical auto-leases & verdicts."""
        store = WorkspaceStore(":memory:")
        broker = KeyBroker(store, upstream_executor=lambda b, a, p: {"ok": True, "action": a})
        try:
            store.create_organization("org-m8", "Org M8", "owner_m8")
            store.add_project("owner_m8", "org-m8", "owner_m8/app")
            broker.register_binding(
                "owner_m8",
                "org-m8",
                "owner_m8/app",
                lane="dev_test",
                target_ref="single-octo",
                upstream_secret="octo_live_ws_m8_secret",
                allowed_actions=("read", "write", "edit", "delete"),
                allowed_collections=["dev_memory", "test_*", "prod_other"],
            )
            grp = store.create_scope_group(
                "owner_m8",
                "org-m8",
                "QA Team",
                base_role="collaborator",
                dev_ledger_and_test_data=True,
                working_key_lease=True,
                lease_actions=("read", "edit"),
                lease_collections=["dev_memory", "test_qa"],
                lease_ttl_seconds=1200,
            )
            store.create_invite("owner_m8", "org-m8", "grouped_user", ["owner_m8/app"], group_id=grp["group_id"])
            store.create_invite(
                "owner_m8",
                "org-m8",
                "direct_user",
                ["owner_m8/app"],
                base_role="collaborator",
                dev_ledger_and_test_data=True,
                working_key_lease=True,
                lease_actions=("read", "edit"),
                lease_collections=["dev_memory", "test_qa"],
                lease_ttl_seconds=1200,
            )
            store.create_session("grouped_user")
            store.create_session("direct_user")

            l_grp = broker.mint_auto_lease("grouped_user", "org-m8", "owner_m8/app")
            l_dir = broker.mint_auto_lease("direct_user", "org-m8", "owner_m8/app")
            self.assertEqual(l_grp["scopes"], l_dir["scopes"])
            self.assertEqual(l_grp["collections"], l_dir["collections"])
            self.assertEqual(l_grp["scopes"], ["edit", "read"])
            self.assertEqual(l_grp["collections"], ["dev_memory", "test_qa"])

            probes = [
                (act, col)
                for act in ("read", "write", "edit", "delete")
                for col in ("dev_memory", "test_qa", "test_other", "prod_other")
            ]

            def verdict(tok: str, act: str, col: str) -> bool:
                try:
                    broker.execute_brokered(
                        tok,
                        "org-m8",
                        "owner_m8/app",
                        action=act,
                        payload={"path": "/rag/documents", "body": {"collection": col}},
                    )
                    return True
                except AuthorizationError:
                    return False

            for act, col in probes:
                self.assertEqual(
                    verdict(l_grp["lease_token"], act, col),
                    verdict(l_dir["lease_token"], act, col),
                    (act, col),
                )
        finally:
            store.close()

    def test_m9_group_reassignment_path_invariance(self) -> None:
        """M9: Reassigning Ungrouped->A->B->A vs. B->Ungrouped->A converges to identical effective access."""
        store = WorkspaceStore(":memory:")
        try:
            store.create_organization("org-m9", "Org M9", "owner_m9")
            store.add_project("owner_m9", "org-m9", "owner_m9/app")
            grp_a = store.create_scope_group(
                "owner_m9",
                "org-m9",
                "Group A",
                lease_actions=("read", "write"),
                lease_collections=["dev_memory"],
                lease_ttl_seconds=900,
            )
            grp_b = store.create_scope_group(
                "owner_m9",
                "org-m9",
                "Group B",
                base_role="reviewer",
                lease_actions=("read",),
                lease_collections=["test_qa"],
                lease_ttl_seconds=600,
            )
            for user in ("user1", "user2"):
                store.create_invite("owner_m9", "org-m9", user, ["owner_m9/app"], dev_ledger_and_test_data=True)
                store.create_session(user)

            # Path 1: Ungrouped -> A -> B -> A
            store.set_project_permissions("owner_m9", "org-m9", "owner_m9/app", "user1", group_id=grp_a["group_id"])
            store.set_project_permissions("owner_m9", "org-m9", "owner_m9/app", "user1", group_id=grp_b["group_id"])
            store.set_project_permissions("owner_m9", "org-m9", "owner_m9/app", "user1", group_id=grp_a["group_id"])

            # Path 2: B -> Ungrouped ("") -> A
            store.set_project_permissions("owner_m9", "org-m9", "owner_m9/app", "user2", group_id=grp_b["group_id"])
            store.set_project_permissions("owner_m9", "org-m9", "owner_m9/app", "user2", group_id="")
            store.set_project_permissions("owner_m9", "org-m9", "owner_m9/app", "user2", group_id=grp_a["group_id"])

            a1 = store.resolve_effective_access("user1", "owner_m9/app", org_id="org-m9")
            a2 = store.resolve_effective_access("user2", "owner_m9/app", org_id="org-m9")
            self.assertEqual(a1["role"], a2["role"])
            self.assertEqual(a1["group_id"], a2["group_id"])
            self.assertEqual(a1["lease_policy"], a2["lease_policy"])
            self.assertEqual(a1["permissions"], a2["permissions"])
        finally:
            store.close()

    def test_m10_group_narrowing_and_delete_monotonicity(self) -> None:
        """M10: Narrowing or deleting a saved group strictly shrinks already-minted active lease power."""
        store = WorkspaceStore(":memory:")
        broker = KeyBroker(store, upstream_executor=lambda b, a, p: {"ok": True, "action": a})
        try:
            store.create_organization("org-m10", "Org M10", "owner_m10")
            store.add_project("owner_m10", "org-m10", "owner_m10/app")
            broker.register_binding(
                "owner_m10",
                "org-m10",
                "owner_m10/app",
                lane="dev_test",
                target_ref="single-octo",
                upstream_secret="octo_live_ws_m10_secret",
                allowed_actions=("read", "write", "edit", "delete"),
                allowed_collections=["dev_memory", "test_*"],
            )
            grp = store.create_scope_group(
                "owner_m10",
                "org-m10",
                "Builders",
                lease_actions=("read", "write", "edit"),
                lease_collections=["dev_memory", "test_*"],
            )
            store.create_invite("owner_m10", "org-m10", "dev_m10", ["owner_m10/app"], group_id=grp["group_id"])
            store.create_session("dev_m10")
            active_lease = broker.mint_auto_lease("dev_m10", "org-m10", "owner_m10/app")

            def matrix(tok: str) -> dict[tuple[str, str], bool]:
                out = {}
                for act in ("read", "write", "edit", "delete"):
                    for col in ("dev_memory", "test_one"):
                        try:
                            broker.execute_brokered(
                                tok,
                                "org-m10",
                                "owner_m10/app",
                                action=act,
                                payload={"path": "/rag/documents", "body": {"collection": col}},
                            )
                            out[(act, col)] = True
                        except AuthorizationError:
                            out[(act, col)] = False
                return out

            before = matrix(active_lease["lease_token"])
            # Narrow group live to read-only on dev_memory
            store.update_scope_group(
                "owner_m10",
                "org-m10",
                grp["group_id"],
                lease_actions=("read",),
                lease_collections=["dev_memory"],
            )
            after_narrow = matrix(active_lease["lease_token"])
            for k, allowed in after_narrow.items():
                if allowed:
                    self.assertTrue(before[k])
            self.assertTrue(after_narrow[("read", "dev_memory")])
            self.assertFalse(after_narrow[("write", "dev_memory")])
            self.assertFalse(after_narrow[("read", "test_one")])

            # Delete group -> fail-closed revokes switches immediately
            store.delete_scope_group("owner_m10", "org-m10", grp["group_id"])
            after_delete = matrix(active_lease["lease_token"])
            self.assertFalse(any(after_delete.values()))
        finally:
            store.close()

    def test_m11_mcp_octo_group_vs_direct_equivalence_and_tightening(self) -> None:
        """M11: MCP stack_octo_request behaves identically for group-assigned vs equivalent direct-scope user."""
        from stack_service.mcp_tools import stack_octo_request

        store = WorkspaceStore(":memory:")
        broker = KeyBroker(
            store,
            upstream_executor=lambda b, a, p: {"status": 200, "data": {"action": a, "path": p.get("path")}},
        )
        try:
            store.create_organization("org-m11", "M11", "owner_m11")
            store.add_project("owner_m11", "org-m11", "m11/repo")
            broker.register_binding(
                "owner_m11",
                "org-m11",
                "m11/repo",
                lane="dev_test",
                target_ref="M11 WS",
                upstream_secret="octo_test_m11_secret",
                allowed_actions=("read", "write", "edit", "delete"),
                allowed_collections=("*",),
            )
            grp = store.create_scope_group(
                "owner_m11",
                "org-m11",
                "GroupM11",
                base_role="collaborator",
                dev_ledger_and_test_data=True,
                working_key_lease=True,
                lease_actions=("read", "write"),
                lease_collections=("dev_memory",),
                lease_ttl_seconds=900,
            )
            store.create_invite("owner_m11", "org-m11", "grp_dev", ["m11/repo"], group_id=grp["group_id"])
            store.create_invite(
                "owner_m11",
                "org-m11",
                "dir_dev",
                ["m11/repo"],
                dev_ledger_and_test_data=True,
                working_key_lease=True,
                lease_actions=("read", "write"),
                lease_collections=("dev_memory",),
                lease_ttl_seconds=900,
            )
            store.create_session("grp_dev")
            store.create_session("dir_dev")

            def probe(user: str) -> dict[tuple[str, str], bool]:
                ctx = {"github_user": user, "_workspace_store": store, "_key_broker": broker}
                out: dict[tuple[str, str], bool] = {}
                for method, col in (
                    ("GET", "dev_memory"),
                    ("POST", "dev_memory"),
                    ("DELETE", "dev_memory"),
                    ("GET", "test_other"),
                ):
                    try:
                        stack_octo_request(
                            {"repo": "m11/repo", "method": method, "path": "/rag/query", "collection": col},
                            access=ctx,
                        )
                        out[(method, col)] = True
                    except Exception:
                        out[(method, col)] = False
                return out

            grp_res = probe("grp_dev")
            dir_res = probe("dir_dev")
            self.assertEqual(grp_res, dir_res)
            self.assertTrue(grp_res[("GET", "dev_memory")])
            self.assertTrue(grp_res[("POST", "dev_memory")])
            self.assertFalse(grp_res[("DELETE", "dev_memory")])
            self.assertFalse(grp_res[("GET", "test_other")])

            # Tightening saved group removes POST immediately for grp_dev
            store.update_scope_group("owner_m11", "org-m11", grp["group_id"], lease_actions=("read",))
            tightened = probe("grp_dev")
            self.assertTrue(tightened[("GET", "dev_memory")])
            self.assertFalse(tightened[("POST", "dev_memory")])
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
