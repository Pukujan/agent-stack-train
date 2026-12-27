"""Offline mutation checks for ACS. Run with python -m unittest scripts.test_acs_mutations -v.

Each case first runs the real guard, then changes one production function in this
test process and requires an assertion failure. Exceptions, skipped tests and
outdated source anchors never count as detected regressions.
"""

from __future__ import annotations

import inspect
import io
import os
import sys
import textwrap
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import CodeType
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import test_assignment, test_connection, test_coordination_service, test_offboarding, test_progression, test_project_context
from stack_service import assignment, bridge, coordination, key_broker, mcp_tools, progression, project_context, review_plan, review_hook
from stack_service.workspace_store import AuthorizationError, WorkspaceStore


class RoutingGuards(unittest.TestCase):
    """Isolate two checks that a second layer of authorization might otherwise mask."""

    def test_required_fields_survive_context_trimming(self):
        ctx = {
            "project_goal": "Read the weekly total", "issue": {"number": 2}, "pcm_current": "Compare charts",
            "decisions": [{"excerpt": "Use six weekly totals"}], "routes": {"design": "studio-ux"},
            "studio_kit": {"available": True, "matched_rules": [{"guidance":"Label the axis"}]},
            "editorial": {"facts": ["Six weeks"], "sources": ["https://example.org/chart"]},
            "source_status": dict.fromkeys(("issue","project_goal","pcm_current","decisions","editorial"),"ok"),
        }
        required = ["studio_kit","decisions","editorial"]
        review_hook._check_sources(ctx, required)
        for field,missing in (("decisions",[{"excerpt":""}]), ("studio_kit",{"available":True}),
                              ("editorial",{"facts":["Claim without its source"]}), ("pcm_current","")):
            with self.subTest(field=field), self.assertRaises(RuntimeError):
                review_hook._check_sources({**ctx,field:missing}, required)

    def test_header_still_binds_an_owner_with_access_to_both_projects(self):
        store = WorkspaceStore(":memory:")
        self.addCleanup(store.close)
        store.create_organization("studio", "Studio", "alex")
        for repo in ("studio/left", "studio/right"):
            store.add_project("alex", "studio", repo)
        context = {
            "workspace_session": True, "github_user": "alex", "github_repo": "studio/left",
            "_session_id": store.create_session("alex")["session_id"], "_workspace_store": store,
        }
        with self.assertRaises(PermissionError):
            mcp_tools.stack_start_task({"repo": "studio/right"}, access=context)

    def test_narrow_lease_on_broad_binding_refuses_an_unscoped_query(self):
        store = WorkspaceStore(":memory:")
        self.addCleanup(store.close)
        actor = ("alex", "studio", "studio/example")
        store.create_organization("studio", "Studio", "alex")
        store.add_project(*actor)
        broker = key_broker.KeyBroker(store, upstream_executor=lambda *args: {"status": 200, "data": {}})
        broker.register_binding(*actor, lane="dev_test", upstream_secret="offline-fixture", target_ref="fixture")
        lease = broker.mint_lease(*actor, scopes=["read"], collections=["dev_memory"])
        with self.assertRaises(AuthorizationError):
            broker.execute_brokered(
                lease["lease_token"], *actor[1:], action="read",
                payload={"method": "POST", "path": "/rag/query", "body": {"query": "sample"}},
            )


def _changed_code(function, old: str, new: str) -> CodeType:
    """Compile one anchored edit without executing module code or writing a file."""
    source = textwrap.dedent(inspect.getsource(function))
    if source.count(old) != 1:
        raise AssertionError(f"Refresh the mutation anchor in {function.__qualname__}")
    module = compile(source.replace(old, new), "<offline ACS mutation>", "exec")
    code, = [c for c in module.co_consts if isinstance(c, CodeType) and c.co_name == function.__name__]
    return code


def _run(guard):
    # A TestResult captures assertion details privately. Never echo fixtures or
    # response bodies from a failed guard to CI logs.
    result = unittest.TestResult()
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        guard(result)
    return result


class MutationTests(unittest.TestCase):
    def setUp(self):
        # Prevent accidental fallback to the machine's credentials or network.
        for guard in (
            patch.dict(os.environ, {}, clear=True),
            patch("socket.getaddrinfo", side_effect=OSError("offline")),
            patch("socket.socket.connect", side_effect=OSError("offline")),
            patch("subprocess.Popen", side_effect=OSError("offline")),
        ):
            guard.start()
            self.addCleanup(guard.stop)

    def detects(self, function, old, new, case, name):
        baseline = _run(case(name))
        self.assertTrue(baseline.wasSuccessful() and baseline.testsRun == 1 and not baseline.skipped,
                        f"Baseline guard failed or skipped: {name}")
        original = function.__code__
        try:
            # Swap the code object so aliases imported by the original test
            # modules and already loaded service modules see the same change.
            function.__code__ = _changed_code(function, old, new)
            changed = _run(case(name))
        finally:
            function.__code__ = original
        self.assertEqual(changed.testsRun, 1)
        self.assertFalse(bool(changed.errors or changed.skipped), f"Guard errored or skipped: {name}")
        self.assertTrue(bool(changed.failures), f"Mutation survived: {name}")

    def test_unassigned_requires_explicit_enrollment(self):
        self.detects(assignment.select_assignment, "allow_unassigned and not candidates", "not candidates",
                     test_assignment.Assignment, "test_unassigned_requires_opt_in_and_no_competing_issue")

    def test_moved_repo_cannot_inherit_local_github_reads(self):
        self.detects(
            bridge.Bridge._recover_startup, 'meta["full_name"].lower() != repo', "False",
            test_connection.CheckoutRecovery, "test_other_account_or_transferred_repository_never_supplies_content",
        )

    def test_in_flight_scope_change_stops_context_delivery(self):
        self.detects(
            bridge.Bridge._recover_startup, "self.project_scope(repo) != grant", "False",
            test_connection.CheckoutRecovery, "test_access_or_checkout_change_discards_in_flight_reads",
        )

    def test_push_eligibility_is_explicit(self):
        self.detects(review_plan._review_project, 'meta["permissions"].get("push") is not True',
                     'not meta["permissions"].get("push")', test_assignment.Assignment,
                     "test_no_issue_selection_or_recheck_without_confirmed_push_permission")

    def test_decision_text_cannot_be_empty(self):
        self.detects(review_hook._check_sources, '"decisions" in required and not any(',
                     "False and not any(", RoutingGuards, "test_required_fields_survive_context_trimming")

    def test_project_binding(self):
        self.detects(
            mcp_tools._request_repo, "bound and normalize_repo(bound) != repo", "False",
            RoutingGuards, "test_header_still_binds_an_owner_with_access_to_both_projects",
        )

    def test_losing_the_draft_on_mid_task_save_is_detected(self):
        self.detects(
            coordination.stack_coordinate_task, 'action in {"checkpoint", "release"}', 'action == "release"',
            test_coordination_service.CoordinationTests, "test_checkpoint_preserves_exclusive_ownership_and_latest_draft",
        )

    def test_draft_release_requires_a_prepared_receipt(self):
        self.detects(
            coordination._save_handoff, "if not report:", "if not report: return\n    if not report:",
            test_coordination_service.CoordinationTests, "test_release_must_match_this_claims_prepared_receipt",
        )

    def test_cross_project_memory(self):
        self.detects(
            project_context._matches_repo, "str(v).strip().lower() == repo", "True",
            test_project_context.ProjectContextTests, "test_sandbox_uses_only_bound_read_targets_and_revokes",
        )

    def test_past_document_versions_cannot_fill_the_lookup(self):
        self.detects(
            project_context.Memory.read, 'filters["latestVersionOnly"] = True', 'filters["latestVersionOnly"] = False',
            test_project_context.ProjectContextTests, "test_current_decision_is_selected_before_the_five_hit_cutoff",
        )

    def test_other_projects_cannot_crowd_out_the_current_decision(self):
        self.detects(
            project_context.Memory.read, '"repo": target, ', '',
            test_project_context.ProjectContextTests, "test_current_decision_is_selected_before_the_five_hit_cutoff",
        )

    def test_graph_selection_precedes_the_link_limit(self):
        self.detects(
            key_broker._prepare_upstream_request, "if scoped or bound:", "if bound:",
            test_project_context.ProjectContextTests, "test_affected_task_is_selected_before_the_ten_link_cutoff",
        )

    def test_untagged_documents_are_not_shared_project_decisions(self):
        self.detects(
            project_context._matches_repo, "bool(named) or not required", "True",
            test_project_context.ProjectContextTests, "test_incomplete_or_ambiguous_results_never_supply_project_context",
        )

    def test_explicit_scope_cannot_fall_back(self):
        self.detects(
            project_context.scoped_memory, "not requested or target == requested.lower()", "True",
            test_project_context.ProjectContextTests, "test_live_policy_changes_and_denied_overrides_never_fall_back",
        )

    def test_unscoped_lease_query(self):
        self.detects(
            key_broker.KeyBroker.execute_brokered, 'effective_cols != ["*"]', '(targets and effective_cols != ["*"])',
            RoutingGuards, "test_narrow_lease_on_broad_binding_refuses_an_unscoped_query",
        )

    def test_revoked_lease(self):
        self.detects(
            key_broker.KeyBroker.execute_brokered, 'lease["revoked_at"] is not None', "False",
            test_offboarding.AccessTests, "test_expiry_revocation_and_narrowing_are_permanent",
        )

    def test_lease_cleanup(self):
        self.detects(
            project_context.scoped_memory, 'broker.revoke_lease(handle, org_id, lease["lease_id"])', "pass",
            test_project_context.ProjectContextTests, "test_sandbox_uses_only_bound_read_targets_and_revokes",
        )

    def test_claim_lost_reply(self):
        self.detects(
            coordination.stack_coordinate_task, '"replayed": True', '"replayed": False',
            test_coordination_service.CoordinationTests, "test_two_connections_race_and_a_restart_recovers_the_winner",
        )

    def test_old_claim_after_handoff(self):
        self.detects(
            coordination.stack_coordinate_task, 'prior["revision"] == current["revision"]', "True",
            test_coordination_service.CoordinationTests, "test_release_handoff_block_complete_and_late_retries",
        )

    def test_same_session_runner_ownership(self):
        self.detects(
            coordination._status, 'hmac.compare_digest(row["runner_hash"], runner)', "True",
            test_coordination_service.CoordinationTests, "test_same_saved_session_two_independent_runners_and_read_only_client",
        )

    def test_journal_resume_skips_confirmed_actions(self):
        self.detects(
            progression.Progression.advance, "if kind in receipts:", "if False:",
            test_progression.ProgressionTests, "test_ownership_is_checked_before_every_action",
        )

    def test_journal_lost_reply_does_not_repeat_completed_delivery(self):
        self.detects(
            progression.Progression.advance, "if kind in receipts:", 'if kind in receipts and not row["complete"]:',
            test_progression.ProgressionTests, "test_lost_reply_at_every_step_recovers_exact_payload_and_key",
        )

    def test_journal_requires_fresh_ownership(self):
        self.detects(
            progression.Progression.advance, "require_owner()\n                receipt = emit", "receipt = emit",
            test_progression.ProgressionTests, "test_ownership_is_checked_before_every_action",
        )

    def test_journal_deduplication_keys_include_project_scope(self):
        self.detects(
            progression.Progression.advance, "[*key, kind]", "[*key[1:], kind]",
            test_progression.ProgressionTests, "test_scopes_with_identical_issue_numbers_are_independent",
        )

    def test_journal_interrupted_parent_update(self):
        self.detects(
            progression.Progression.advance, "if earlier:", "if False:",
            test_progression.ProgressionTests,
            "test_interrupted_rollup_does_not_let_another_worker_regress_or_duplicate_the_count",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
