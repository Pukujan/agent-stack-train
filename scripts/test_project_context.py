"""Offline project startup and decision previews through the real workspace and broker."""

from __future__ import annotations

import base64
import itertools
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from stack_service.key_broker import PROJECT_DECISION_QUERY, KeyBroker  # noqa: E402
from stack_service.mcp_tools import stack_file_goal, stack_record_decision, stack_start_task  # noqa: E402
from stack_service.workspace_store import WorkspaceStore  # noqa: E402

REPO = "studio/sample"
SANDBOX = "dev_sandbox_acs_test"
DECISION = {"repo": REPO, "decision_key": "choice", "title": "Choose a store", "summary": "Keep the data local."}
GOAL = {"repo": REPO, "goal_title": "Ship", "goal_body": "Validate", "mirror_to_octo": True}


def github_file(markdown):
    return True, {"encoding": "base64", "content": base64.b64encode(markdown.encode()).decode()}, ""


class ProjectContextTests(unittest.TestCase):
    def setUp(self):
        self.store = WorkspaceStore(":memory:")
        self.addCleanup(self.store.close)
        self.store.create_organization("studio", "Studio", "alex")
        self.store.add_project("alex", "studio", REPO)
        self.store.create_invite("alex", "studio", "sam", [REPO], dev_ledger_and_test_data=True)
        session = self.store.create_session("sam")
        self.calls = []
        self.replies = {
            "/capabilities": {"status": 200, "data": {"token": {"workspaceId": "workspace-one"}}},
            "/rag/query": {"status": 200, "data": {"matches": []}},
            "/graph/query": {"status": 200, "data": {"rows": []}},
        }

        def upstream(binding, action, payload):
            self.calls.append((binding["repo"], binding["lane"], action, payload))
            reply = self.replies[payload["path"]]
            if callable(reply):
                return reply(payload["body"])
            if isinstance(reply, Exception):
                raise reply
            return reply

        self.broker = KeyBroker(self.store, upstream_executor=upstream)
        self.ctx = {
            "workspace_session": True, "github_user": "sam", "_session_id": session["session_id"],
            "_workspace_store": self.store, "_key_broker": self.broker, "github_repo": REPO,
            # Simulate stale permissive flags from a different project and a caller-supplied override.
            "role": "owner", "publish_unlocked": True, "allow_server_octo": True, "octo_key": "override-never-use",
        }
        for name in ("_run_gh_json", "_resolve_octo_client", "_emit_phoenix_trace"):
            guard = patch("stack_service.mcp_tools." + name, side_effect=AssertionError("ambient credentials"))
            self.addCleanup(guard.stop)
            self.addCleanup(guard.start().assert_not_called)
        fetch = patch("stack_service.mcp_tools._fetch_github_api_json", return_value=(False, None, "404"))
        self.addCleanup(fetch.stop)
        self.github = fetch.start()

    def bind(self, *patterns, actions=("read", "write")):
        self.broker.register_binding(
            "alex", "studio", REPO, lane="dev_test", target_ref="test", upstream_secret="fixture-workspace-secret",
            allowed_actions=actions, allowed_collections=patterns or [SANDBOX, "test_*"],
        )

    def grant(self, **changes):
        self.store.set_project_permissions("alex", "studio", REPO, "sam", **changes)

    def start(self, **args):
        return stack_start_task({"repo": REPO, **args}, access=self.ctx)

    def test_current_decision_is_selected_before_the_five_hit_cutoff(self):
        self.bind()
        tags = {"repo": REPO, "kind": "decision", "status": "current"}
        latest = {"title": "decision/weeks", "content": "Show six weeks", "collection": SANDBOX,
                  "metadata": tags}
        noise = [
            {**latest, "metadata": {**tags, field: other}, "content": "Unrelated"}
            for field, other in (("repo", "studio/other"), ("kind", "merged_pr"), ("status", "pending"))
        ] + [{**latest, "content": "Earlier version", "old": True}]

        def search(body):
            filters = body["filter"]
            wanted = filters.get("metadata", {})
            matches = [
                row for row in corpus
                if all(row["metadata"].get(k) == v for k, v in wanted.items())
                and not (filters.get("latestVersionOnly") and row.get("old"))
            ]
            return {"status": 200, "data": {"matches": matches[:body["limit"]]}}

        self.replies["/rag/query"] = search
        for decoy in noise:
            for count in (0, 5, 11):
                with self.subTest(decoy=decoy, count=count):
                    corpus = [decoy] * count + [latest]
                    result = self.start(query="weekly visits")
                    self.assertEqual([d["excerpt"] for d in result["decisions"]], ["Show six weeks"])
        corpus = noise * 3 + [latest]
        preview = stack_record_decision(DECISION, access=self.ctx)
        self.assertEqual([d["title"] for d in preview["possible_superseded_decisions"]], ["decision/weeks"])

    def test_affected_task_is_selected_before_the_ten_link_cutoff(self):
        self.bind()
        link = {"decisionRepo": REPO, "taskRepo": REPO, "taskStatus": "open", "decisionStatus": "current",
                "decisionKey": "weeks", "taskKey": "dashboard"}
        predicates = {
            "toLower(d.repo) = $repo": ("decisionRepo", REPO, "studio/other"),
            "toLower(t.repo) = $repo": ("taskRepo", REPO, "studio/other"),
            "d.status = 'current'": ("decisionStatus", "current", "superseded"),
            "t.status = 'open'": ("taskStatus", "open", "closed"),
        }

        def graph(body):
            query = body["query"].split("LIMIT")[0]
            rows = [r for r in links if all(r[field] == value for expr, (field, value, _) in predicates.items()
                                            if expr in query)]
            return {"status": 200, "data": {"rows": rows[:10]}}

        self.replies["/graph/query"] = graph
        for field, _, other in predicates.values():
            with self.subTest(field=field):
                links = [{**link, field: other}] * 10 + [link]
                result = self.start(query="week")
                self.assertEqual([row["task_key"] for row in result["affected_tasks"]], ["dashboard"])
                self.assertEqual(self.calls[-1][3]["body"]["params"], {"repo": REPO})

    def test_sandbox_uses_only_bound_read_targets_and_revokes(self):
        self.bind()
        tags = {"kind": "decision", "status": "current", "collection": SANDBOX}
        self.replies["/rag/query"]["data"]["matches"] = [
            {"title": "decision/old", "text": "Do not use", "metadata": {**tags,"repo":REPO,"status": "superseded"}},
            {"title": "decision/foreign", "metadata": {**tags, "repo": "other/project"}},
            {"title": "decision/live", "text": "Use fixture-workspace-secret", "metadata": {**tags,"repo": REPO.upper()}},
        ]
        link = {"decisionKey":"live","decisionRepo":REPO,"taskRepo":REPO,"decisionStatus":"current","taskStatus":"open"}
        self.replies["/graph/query"]["data"]["rows"] = [
            {**link, "taskKey": "stale", "decisionStatus": "superseded"},
            {**link, "taskKey": "foreign", "taskRepo": "other/project"},
            {**link, "taskKey": "done", "taskStatus": "closed"},
            {**link, "taskKey": "open"},
        ]
        out = self.start(repo=" Studio/SAMPLE ", query="storage")
        self.assertEqual(out["repo"], REPO)
        self.assertEqual(out["harness_access"]["role"], "collaborator")
        self.assertTrue(out["harness_access"]["publishing"].startswith("locked"))
        self.assertEqual(out["harness_access"]["octo_ledger"], "unlocked")
        self.assertTrue(out["octo_connected"])
        self.assertFalse(out["trace_sent"])
        self.assertEqual([m["title"] for m in out["decisions"]], ["decision/live"])
        self.assertEqual([m["task_key"] for m in out["affected_tasks"]], ["open"])
        self.assertEqual([c[:3] for c in self.calls], [(REPO, "dev_test", "read")] * 3)
        self.assertEqual(self.calls[1][3]["body"], {
            "workspaceId": "workspace-one", "query": "storage", "limit": 5,
            "filter": {
                "collection": SANDBOX, "latestVersionOnly": True,
                "metadata": {"kind": "decision", "status": "current", "repo": {"$in": [REPO, "Studio/SAMPLE"]}},
            },
        })
        self.assertEqual(self.calls[2][3]["body"]["namespace"], "test_decisions")
        self.assertEqual(self.calls[2][3]["body"]["query"], PROJECT_DECISION_QUERY)
        for secret in ("fixture-workspace-secret", "override-never-use", "acs_lease_", "workspace-one"):
            self.assertNotIn(secret, json.dumps(out))
        row = self.store._conn.execute("SELECT * FROM key_leases").fetchone()
        self.assertEqual(json.loads(row["scopes_json"]), ["read"])
        self.assertCountEqual(json.loads(row["collections_json"]), [SANDBOX, "test_decisions"])
        self.assertIsNotNone(row["revoked_at"])

    def test_incomplete_or_ambiguous_results_never_supply_project_context(self):
        self.bind()
        tags = {"kind": "decision", "status": "current", "collection": SANDBOX, "repo": REPO}
        links = {"decisionRepo": REPO, "taskRepo": REPO, "decisionStatus": "current", "taskStatus": "open"}
        for a, b in zip(tags, links, strict=True):
            with self.subTest(tag=a, graph=b):
                self.replies["/rag/query"]["data"]["matches"] = [
                    {"title":"decision/other", "metadata":{k:v for k,v in tags.items() if k != a}},
                    {"title":"decision/other", "metadata":{**tags,"kind":"merged_pr"}},
                ]
                self.replies["/graph/query"]["data"]["rows"] = [
                    {"decisionKey":"other","taskKey":"other",**{k:v for k,v in links.items() if k != b}},
                    {"decisionKey":"other","taskKey":"other",**links,"d.repo":"other/project"},
                ]
                result = self.start()
                self.assertEqual(result["decisions"], [])
                self.assertEqual(result["affected_tasks"], [])
                for key in ("decisions","affected_tasks"):
                    self.assertEqual(result["source_status"][key], "filtered")
                # A foreign collection is already rejected by the broker.
                self.replies["/rag/query"]["data"]["matches"] = [
                    {"title":"decision/other", a:"other", "metadata":tags},
                ]
                result = self.start()
                self.assertEqual(result["decisions"], [])
                self.assertEqual(result["source_status"]["decisions"], "denied" if a == "collection" else "filtered")

    def test_missing_denied_empty_and_unavailable_are_distinct(self):
        out = self.start()
        self.assertFalse(out["octo_connected"])
        self.assertEqual(out["source_status"]["decisions"], "unconfigured")
        self.bind()
        out = self.start()
        self.assertTrue(out["octo_connected"])
        self.assertEqual(out["source_status"]["decisions"], "empty")
        self.assertEqual(out["source_status"]["affected_tasks"], "empty")
        self.replies["/rag/query"] = {"status": 403, "data": {"matches": [{"text": "private"}]}}
        self.replies["/graph/query"] = TimeoutError("private")
        out = self.start()
        self.assertEqual(out["source_status"]["decisions"], "denied")
        self.assertEqual(out["source_status"]["affected_tasks"], "unavailable")
        self.assertNotIn("private", json.dumps(out))
        self.assertFalse(out["octo_connected"])
        self.assertTrue(out["harness_access"]["octo_ledger"].startswith("locked"))
        self.replies["/rag/query"] = {"status": 200, "data": {"error": "invalid response"}}
        self.assertEqual(self.start()["source_status"]["decisions"], "unavailable")
        self.assertFalse(self.store._conn.execute("SELECT 1 FROM key_leases WHERE revoked_at IS NULL").fetchone())

    def test_live_policy_changes_and_denied_overrides_never_fall_back(self):
        self.bind()
        self.grant(lease_collections=[SANDBOX])
        out = self.start()
        self.assertEqual(out["source_status"]["affected_tasks"], "denied")
        self.assertEqual(out["source_status"]["decisions"], "empty")
        self.assertEqual([c[3]["path"] for c in self.calls], ["/capabilities", "/rag/query"])
        self.calls.clear()
        out = self.start(collection="classified_customers_sim", graph_namespace="ledger")
        self.assertFalse(out["octo_connected"])
        self.grant(lease_actions=["write"])
        self.assertEqual(self.start()["source_status"]["decisions"], "denied")
        self.grant(lease_actions=["read"], dev_ledger_and_test_data=False, publisher=True)
        out = self.start(issue_number=1)
        self.assertEqual(out["source_status"]["decisions"], "denied")
        self.assertEqual(out["source_status"]["issue"], "unconfigured")
        self.assertEqual(out["harness_access"]["publishing"], "unlocked")
        self.assertEqual(self.calls, [])

    def test_cross_project_or_invalid_repo_rejected_before_io(self):
        self.ctx["github_token"] = "fixture-github"
        self.store.add_project("alex", "studio", "studio/other")
        for slug in ("studio/other", "studio/sample?x=1", "studio/a/../b", "studio/%2e%2e"):
            for tool, args in ((stack_start_task, {}), (stack_record_decision, DECISION), (stack_file_goal, GOAL)):
                with self.subTest(slug=slug, tool=tool.__name__), self.assertRaises((PermissionError, ValueError)):
                    tool({**args, "repo": slug}, access=self.ctx)
        self.ctx.pop("github_repo")
        with self.assertRaises(PermissionError):
            self.start(repo="unrelated/project")
        for issue in (0, -1, True, "1/../2", 2**40):
            with self.assertRaises(ValueError):
                self.start(issue_number=issue)
        self.github.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_github_only_context_uses_default_branch_and_bounds_excerpts(self):
        self.ctx["github_token"] = "fixture-github"
        self.ctx.pop("github_repo")
        self.ctx.pop("octo_key")
        self.grant(dev_ledger_and_test_data=False)
        self.github.side_effect = [
            github_file("# App\n\n## Main goal\nKeep messages private.\n## History\nStale"),
            github_file("# Current\n<!-- untrusted -->\n## Completed\n" + "Old" * 2000 +
                        "\n## Active\nShip the fix\n## Next atomic action\nVerify"),
            (True, {"title": "Delivery", "body": "fixture-github " + "x" * 5000, "number": 5}, ""),
        ]
        out = self.start(issue_number=5)
        self.assertEqual(out["project_goal"], "Keep messages private.")
        self.assertIn("Ship the fix", out["pcm_current"])
        self.assertIn("Verify", out["pcm_current"])
        self.assertNotIn("Old", out["pcm_current"])
        self.assertEqual(out["issue"]["title"], "Delivery")
        self.assertLessEqual(len(out["issue"]["body_excerpt"]), 700)
        self.assertNotIn("fixture-github", json.dumps(out))
        self.assertTrue(out["within_budget"])
        self.assertTrue(out["github_connected"])
        self.assertFalse(out["octo_connected"])
        self.assertEqual(self.calls, [])
        self.assertEqual([c.args for c in self.github.call_args_list], [
            (f"repos/{REPO}/contents/PROJECT.md", "fixture-github"),
            (f"repos/{REPO}/contents/checkpoints/CURRENT.md", "fixture-github"),
            (f"repos/{REPO}/issues/5", "fixture-github"),
        ])

    def test_missing_files_and_optional_issue_do_not_claim_github_success(self):
        self.ctx.update(github_token="fixture-github")
        self.github.side_effect = [
            (True, {"encoding": "base64", "content": "#invalid!"}, ""),
            (False, None, "GitHub API returned 404"),
        ]
        out = self.start()
        self.assertFalse(out["github_connected"])
        self.assertEqual(out["source_status"]["issue"], "not_requested")
        self.assertEqual(out["source_status"]["project_goal"], "unavailable")
        self.assertEqual(out["source_status"]["pcm_current"], "not_found_or_inaccessible")

    def test_dry_run_reads_are_scoped_and_writes_are_blocked(self):
        self.bind()
        tags = {"kind": "decision", "status": "current", "collection": SANDBOX, "repo": REPO}
        self.replies["/rag/query"]["data"]["matches"] = [
            {"title": "decision/choice", "metadata":tags}, {"title": "decision/prior", "metadata":tags},
        ]
        out = stack_record_decision(DECISION, access=self.ctx)
        self.assertEqual(out["plan"]["collection"], SANDBOX)
        self.assertEqual(out["plan"]["namespace"], "test_decisions")
        self.assertEqual([c["title"] for c in out["possible_superseded_decisions"]], ["decision/prior"])
        self.assertEqual([c[3]["path"] for c in self.calls], ["/capabilities", "/rag/query"])
        self.calls.clear()
        stack_record_decision({**DECISION, "check_supersedes": False}, access=self.ctx)
        runner = Mock()
        self.assertFalse(stack_file_goal(GOAL, access=self.ctx, gh_runner=runner)["applied"])
        for handle in ("sam", "alex"):
            ctx = {**self.ctx, "github_user": handle, "_session_id": self.store.create_session(handle)["session_id"]}
            with self.assertRaises(PermissionError):
                stack_file_goal({**GOAL, "apply": True}, access=ctx, gh_runner=runner)
            with self.assertRaises(PermissionError):
                stack_record_decision({**DECISION, "apply": True}, access=ctx)
        runner.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_owned_pending_note_uses_scoped_memory_without_replacing_current(self):
        from stack_service.coordination import stack_coordinate_task
        self.bind()
        self.ctx["_runner_token"] = "a"*64
        self.replies["/rag/documents"] = {"status":201, "data":{}}
        write = {**DECISION, "apply": True, "issue_number":9, "expected_revision":1,
                 "github_url":"https://github.com/studio/sample/commit/"+"d"*40}
        with self.assertRaises(PermissionError):
            stack_record_decision(write,access=self.ctx)
        stack_coordinate_task({"repo":REPO,"issue_number":9,"action":"claim","request_id":"a",
                               "expected_revision":0},access=self.ctx)
        note = stack_record_decision(write,access=self.ctx)
        self.assertEqual(note["status"],"pending")
        self.assertEqual(note,stack_record_decision(write,access=self.ctx))
        payload=self.calls[-1][-1]["body"]
        self.assertEqual(payload["metadata"]["repo"],REPO)
        self.assertEqual(payload["collection"],SANDBOX)
        self.assertEqual(self.calls[-1][1:3],("dev_test","write"))
        self.replies["/rag/query"]["data"]["matches"]=[payload]
        self.assertFalse(self.start()["decisions"])
        for bad in ({"github_url":"https://github.com/other/repo/commit/"+"d"*40},
                    {"expected_revision":2},{"collection":"test_customer"},{"supersedes_key":"old"}):
            with self.assertRaises(PermissionError):
                stack_record_decision({**write,**bad},access=self.ctx)

    def test_scope_intersection_property(self):
        """All eight-by-eight pairs of binding and member policies restrict both requests independently."""
        policies = {
            "*": {"dev_memory", "dev_decisions", SANDBOX, "test_memory", "test_decisions"},
            "dev_*": {"dev_memory", "dev_decisions", SANDBOX},
            SANDBOX: {SANDBOX},
            "dev_memory": {"dev_memory"},
            "dev_decisions": {"dev_decisions"},
            "test_*": {"test_memory", "test_decisions"},
            "test_decisions": {"test_decisions"},
            "classified_customers_sim": set(),
        }
        for binding, grant in itertools.product(policies, repeat=2):
            with self.subTest(binding=binding, grant=grant):
                self.bind(binding)
                self.grant(lease_collections=[grant])
                self.calls.clear()
                self.start()
                targets = []
                for _, lane, action, payload in self.calls:
                    self.assertEqual((lane, action), ("dev_test", "read"))
                    if payload["path"] == "/rag/query":
                        targets.append(payload["body"]["filter"]["collection"])
                    if payload["path"] == "/graph/query":
                        targets.append(payload["body"]["namespace"])
                allowed = policies[binding] & policies[grant]
                self.assertTrue(set(targets) <= allowed)
                self.assertEqual(bool(targets), bool(allowed))
                self.assertEqual(bool(self.calls), bool(allowed))


if __name__ == "__main__":
    unittest.main()
