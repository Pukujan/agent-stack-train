"""Exercise two ACS clients with independent connections to a disposable workspace."""

from __future__ import annotations

import json
import secrets
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from stack_service.coordination import stack_coordinate_task  # noqa: E402
from stack_service.workspace_store import (  # noqa: E402
    AuthenticationError,
    AuthorizationError,
    ValidationError,
    WorkspaceStore,
)

REPO = "studio/sample"
ISSUE = {"repo": REPO, "issue_number": 42}
STATUS = {**ISSUE, "action": "status"}
CLAIM = {**ISSUE, "action": "claim", "expected_revision": 0, "request_id": "take-42"}
HEARTBEAT = {**ISSUE, "action": "heartbeat", "expected_revision": 1, "request_id": "pulse-42"}


class CoordinationTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "workspace.db"
        self.now = 1_700_000_000
        self.a = self.connect()
        self.a.create_organization("studio", "Studio", "alex")
        self.a.add_project("alex", "studio", REPO)
        self.a.create_invite("alex", "studio", "sam", [REPO])
        self.b = self.connect()
        self.alex = self.context(self.a, "alex")
        self.sam = self.context(self.b, "sam")

    def test_sibling_reports_across_people_are_atomic_and_never_extend_a_claim(self):
        barrier = threading.Barrier(2,timeout=10)
        def prepare(pair):
            client,number=pair
            before=stack_coordinate_task({**CLAIM,"issue_number":number},access=client)
            report={**CLAIM,"issue_number":number,"action":"report","expected_revision":1,
                    "request_id":"receipt","parent_issue":7,"pr_number":number+100,"handoff_comment_id":number+200}
            barrier.wait()
            response=stack_coordinate_task(report,access=client)
            self.assertEqual(response["lease_expires_at"],before["lease_expires_at"])
            self.assertEqual(response["revision"],before["revision"])
            return response["reported_children"], report
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes=list(pool.map(prepare,[(self.alex,42),(self.sam,43)]))
        self.assertEqual(sorted(x[0] for x in outcomes),[1,2])
        report=outcomes[0][1]
        self.assertTrue(stack_coordinate_task(report,access=self.alex)["replayed"])
        self.assertEqual(stack_coordinate_task({**report,"request_id":"other"},access=self.sam)["outcome"],"conflict")
        self.assertEqual(stack_coordinate_task({**report,"request_id":"another"},access=self.alex)["reported_children"],2)
        self.assertEqual(stack_coordinate_task({**STATUS,"issue_number":7},access=self.sam)["reported_children"],2)
        with self.assertRaises(ValidationError):
            stack_coordinate_task({**report,"parent_issue":42},access=self.alex)
        self.now+=901
        self.assertEqual(stack_coordinate_task(report,access=self.alex)["outcome"],"conflict")

    def connect(self):
        store = WorkspaceStore(self.path, now_fn=lambda: self.now)
        self.addCleanup(store.close)
        return store

    def test_checkpoint_preserves_exclusive_ownership_and_latest_draft(self):
        stack_coordinate_task(CLAIM, access=self.alex)
        checkpoint = {**ISSUE, "action": "checkpoint", "expected_revision": 1, "request_id": "step",
                      "pr_number": 6, "handoff_comment_id": 11, "draft_head": "1"*40, "draft_fingerprint": "2"*64}
        report = {**ISSUE, "action": "report", "request_id": "report", "parent_issue": 7,
                  "expected_revision": 1, "handoff_comment_id": 11, "pr_number": 6}
        with self.assertRaises(ValidationError):
            stack_coordinate_task(checkpoint, access=self.alex)
        stack_coordinate_task(report, access=self.alex)
        for key in ("pr_number", "handoff_comment_id", "draft_head", "draft_fingerprint"):
            with self.assertRaises(ValidationError):
                stack_coordinate_task({k:v for k,v in checkpoint.items() if k != key}, access=self.alex)
        self.assertEqual(stack_coordinate_task(checkpoint, access=self.sam)["outcome"], "conflict")
        saved = stack_coordinate_task(checkpoint, access=self.alex)
        self.assertEqual((saved["revision"], saved["owner"], saved["state"]), (2, "alex", "claimed"))
        self.assertTrue(saved["owned_by_me"])
        self.assertEqual(saved["draft_handoff"]["revision"], 1)
        self.assertEqual(saved["draft_handoff"]["draft_head"], checkpoint["draft_head"])
        self.assertTrue(stack_coordinate_task(checkpoint, access=self.alex)["replayed"])
        newer = {**CLAIM, "expected_revision": 2, "request_id": "take-next"}
        self.assertEqual(stack_coordinate_task(newer, access=self.sam)["outcome"], "conflict")
        self.assertEqual(stack_coordinate_task(HEARTBEAT, access=self.alex)["outcome"], "conflict")
        self.now += 901
        recovered = stack_coordinate_task({**newer, "request_id": "take-expired"}, access=self.sam)
        self.assertEqual(recovered["owner"], "sam")
        self.assertEqual(recovered["draft_handoff"], saved["draft_handoff"])
        self.assertEqual(stack_coordinate_task(checkpoint, access=self.alex)["outcome"], "conflict")
        self.assertEqual(stack_coordinate_task(STATUS, access=self.alex)["owner"], "sam")

    def test_release_must_match_this_claims_prepared_receipt(self):
        stack_coordinate_task(CLAIM,access=self.alex)
        release={**ISSUE,"action":"release","request_id":"ready","expected_revision":1,
                 "pr_number":6,"handoff_comment_id":11,"draft_head":"1"*40,"draft_fingerprint":"2"*64}
        with self.assertRaises(ValidationError):
            stack_coordinate_task(release,access=self.alex)
        self.assertTrue(stack_coordinate_task(STATUS,access=self.alex)["owned_by_me"])
        report={**ISSUE,"action":"report","request_id":"report","parent_issue":7,
                "expected_revision":1,"handoff_comment_id":11,"pr_number":6}
        stack_coordinate_task(report,access=self.alex)
        for invalid in ({"pr_number":8},{"handoff_comment_id":12},{"draft_head":"main"},
                        {"draft_fingerprint":"edited"},{"opened_by":"sam"}):
            with self.assertRaises(ValidationError):
                stack_coordinate_task({**release,**invalid},access=self.alex)
        handoff=stack_coordinate_task(release,access=self.alex)["draft_handoff"]
        self.assertEqual(handoff["writer"],"alex")
        self.assertEqual(handoff["revision"],2)
        self.assertEqual(stack_coordinate_task(release,access=self.alex)["draft_handoff"],handoff)
        take=stack_coordinate_task({**CLAIM,"request_id":"second","expected_revision":2},access=self.sam)
        self.assertEqual(take["draft_handoff"],handoff)
        with self.assertRaises(ValidationError):
            stack_coordinate_task({**release,"expected_revision":3},access=self.sam)
        self.assertEqual(stack_coordinate_task(STATUS,access=self.sam)["owner"],"sam")

    @staticmethod
    def context(store, handle, session=None, repo=REPO):
        session = session or store.create_session(handle)
        return {
            "_workspace_store": store, "_session_id": session["session_id"],
            "_runner_token": secrets.token_hex(32),
            "github_user": handle, "github_repo": repo,
        }

    def test_two_connections_race_and_a_restart_recovers_the_winner(self):
        barrier = threading.Barrier(2, timeout=5)
        clients = (self.alex, self.sam)

        def race(ctx):
            barrier.wait()
            return stack_coordinate_task(CLAIM, access=ctx)

        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(race, clients))
        self.assertCountEqual([r["outcome"] for r in replies], ["applied", "conflict"])
        winner, loser = sorted(range(2), key=lambda i: not replies[i]["owned_by_me"])
        self.assertTrue(replies[winner]["owned_by_me"])
        self.assertFalse(replies[loser]["owned_by_me"])
        self.assertEqual({r["owner"] for r in replies}, {clients[winner]["github_user"]})
        self.assertEqual({r["revision"] for r in replies}, {1})
        self.a.close()
        self.b.close()
        for index in (winner, loser):
            client = {**clients[index], "_workspace_store": self.connect()}
            retry = stack_coordinate_task({**CLAIM, "repo": REPO.upper()}, access=client)
            self.assertEqual(retry, {**replies[index], "replayed": True})
            self.assertEqual(stack_coordinate_task(STATUS, access=client)["revision"], 1)

    def test_same_handle_two_sessions_cannot_release_each_others_work(self):
        other = {**self.context(self.b, "alex"), "_runner_token": self.alex["_runner_token"]}
        first = stack_coordinate_task(CLAIM, access=self.alex)
        self.assertTrue(first["owned_by_me"])
        for action in ("claim", "release", "block", "complete"):
            attempt = {**CLAIM, "action": action, "expected_revision": 1, "request_id": action}
            seen = stack_coordinate_task(attempt, access=other)
            self.assertEqual(seen["outcome"], "conflict")
            self.assertEqual(seen["revision"], 1)
            self.assertFalse(seen["owned_by_me"])
        self.assertFalse(stack_coordinate_task(STATUS, access=other)["owned_by_me"])
        self.assertTrue(stack_coordinate_task(STATUS, access=self.alex)["owned_by_me"])

    def test_same_saved_session_two_independent_runners_and_read_only_client(self):
        left = {**self.alex, "github_repo": None}
        right = {**left, "_workspace_store": self.b, "_runner_token": secrets.token_hex(32)}
        barrier = threading.Barrier(2, timeout=5)

        def race(ctx):
            barrier.wait()
            return stack_coordinate_task(CLAIM, access=ctx)

        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(race, (left, right)))
        self.assertCountEqual([r["outcome"] for r in replies], ["applied", "conflict"])
        self.assertEqual(sum(r["owned_by_me"] for r in replies), 1)
        self.assertEqual({r["owner"] for r in replies}, {"alex"})
        winner, loser = (left, right) if replies[0]["owned_by_me"] else (right, left)
        self.assertTrue(stack_coordinate_task(CLAIM, access=winner)["replayed"])
        self.assertFalse(stack_coordinate_task(CLAIM, access=loser)["owned_by_me"])
        release = {**ISSUE, "expected_revision": 1, "request_id": "handoff", "action": "release"}
        for action in ("release", "complete", "block"):
            denied = stack_coordinate_task({**release, "action": action, "request_id": action}, access=loser)
            self.assertEqual((denied["outcome"], denied["revision"]), ("conflict", 1))
        viewer = {**winner, "_runner_token": None}
        self.assertFalse(stack_coordinate_task(STATUS, access=viewer)["owned_by_me"])
        for token in (None, "", "runner-one", 42, winner["_runner_token"][:63]):
            with self.assertRaises(AuthenticationError):
                stack_coordinate_task(release, access={**winner, "_runner_token": token})
        with self.assertRaises(ValidationError):
            stack_coordinate_task({**release, "_runner_token": winner["_runner_token"]}, access=loser)
        self.assertEqual(stack_coordinate_task(release, access=winner)["state"], "released")
        for ctx in (left, right):
            self.assertNotIn(ctx["_runner_token"], json.dumps(replies))
            self.assertNotIn(ctx["_runner_token"], "\n".join(self.a._conn.iterdump()))

    def test_release_handoff_block_complete_and_late_retries(self):
        stack_coordinate_task(CLAIM, access=self.alex)
        release = {**ISSUE, "action": "release", "expected_revision": 1, "request_id": "pass",
                   "handoff_comment_id": 202, "pr_number": 21}
        released = stack_coordinate_task(release, access=self.alex)
        self.assertEqual((released["state"], released["owner"]), ("released", None))
        self.assertEqual(stack_coordinate_task(release, access=self.alex), {**released, "replayed": True})
        handoff = stack_coordinate_task(STATUS, access=self.sam)
        self.assertEqual(handoff["handoff_url"], f"https://github.com/{REPO}/issues/42#issuecomment-202")
        self.assertEqual(handoff["pr_url"], f"https://github.com/{REPO}/pull/21")
        take = stack_coordinate_task({**CLAIM, "expected_revision": 2}, access=self.sam)
        self.assertTrue(take["owned_by_me"])
        self.assertEqual(take["handoff_url"], handoff["handoff_url"])
        for old in (CLAIM, release):
            late = stack_coordinate_task(old, access=self.alex)
            self.assertEqual((late["owner"], late["outcome"], late["revision"]), ("sam", "conflict", 3))
            self.assertTrue(late["replayed"])
            self.assertFalse(late["owned_by_me"])
        block = {**ISSUE, "action": "block", "expected_revision": 3, "request_id": "waiting"}
        held = stack_coordinate_task(block, access=self.sam)
        self.assertEqual((held["state"], held["owner"]), ("blocked", None))
        again = stack_coordinate_task({**CLAIM, "expected_revision": 4, "request_id": "resume"}, access=self.alex)
        self.assertEqual(again["revision"], 5)
        # An old release with a fresh request ID must not end a later claim by the same session.
        stale = stack_coordinate_task({**release, "request_id": "stale"}, access=self.alex)
        self.assertEqual((stale["outcome"], stale["revision"]), ("conflict", 5))
        complete = {**ISSUE, "action": "complete", "expected_revision": 5, "request_id": "finished"}
        finished = stack_coordinate_task(complete, access=self.alex)
        self.assertEqual((finished["state"], finished["last_actor"]), ("completed", "alex"))
        final = stack_coordinate_task({**CLAIM, "expected_revision": 6, "request_id": "late"}, access=self.sam)
        self.assertEqual((final["outcome"], final["state"], final["revision"]), ("conflict", "completed", 6))
        events = self.a.list_audit_events("alex", "studio")
        self.assertEqual(sum(e["action"].startswith("task.") for e in events), 6)

    def test_request_ids_cannot_change_intent_or_turn_old_conflicts_into_claims(self):
        future = {**CLAIM, "expected_revision": 2}
        self.assertEqual(stack_coordinate_task(future, access=self.sam)["outcome"], "conflict")
        stack_coordinate_task(CLAIM, access=self.alex)
        for different in ({"issue_number": 43}, {"action": "block"}, {"expected_revision": 1}):
            with self.assertRaises(ValidationError):
                stack_coordinate_task({**CLAIM, **different}, access=self.alex)
        release = {**ISSUE, "action": "release", "expected_revision": 1, "request_id": "pass"}
        stack_coordinate_task(release, access=self.alex)
        delayed = stack_coordinate_task(future, access=self.sam)
        self.assertEqual((delayed["outcome"], delayed["state"], delayed["replayed"]), ("conflict", "released", True))

    def test_no_local_service_bearer_spoofed_unscoped_or_ambiguous_authority(self):
        for bad in (None, {"role": "owner"}, {**self.alex, "_session_id": None},
                    {**self.sam, "github_user": "alex"}, {**self.sam, "_session_id": "fake"}):
            with self.assertRaises(AuthenticationError):
                stack_coordinate_task(STATUS, access=bad)
        self.a.add_project("alex", "studio", "studio/other")
        for bad in ({**self.alex, "github_repo": "studio/other"},
                    self.context(self.b, "guest")):
            with self.assertRaises(AuthorizationError):
                stack_coordinate_task(STATUS, access=bad)
        with self.assertRaises(AuthorizationError):
            stack_coordinate_task({**STATUS, "repo": "studio/other"}, access={**self.sam, "github_repo": "studio/other"})
        self.a.create_organization("other", "Other", "alex")
        self.a.add_project("alex", "other", REPO)
        with self.assertRaises(AuthorizationError):
            stack_coordinate_task(CLAIM, access=self.alex)

    def test_repo_and_org_isolation(self):
        self.a.add_project("alex", "studio", "studio/other")
        self.a.create_organization("other", "Other", "casey")
        self.a.add_project("casey", "other", REPO)
        stack_coordinate_task(CLAIM, access=self.alex)
        other_project = stack_coordinate_task(
            {**CLAIM, "repo": "studio/other"}, access={**self.alex, "github_repo": "studio/other"},
        )
        self.assertEqual(other_project["revision"], 1)
        other_tenant = stack_coordinate_task(CLAIM, access=self.context(self.b, "casey"))
        self.assertEqual(other_tenant["org_id"], "other")
        self.assertEqual(other_tenant["owner"], "casey")
        self.assertEqual(stack_coordinate_task(STATUS, access=self.sam)["owner"], "alex")

    def test_role_changes_and_removal_apply_even_to_retries(self):
        stack_coordinate_task(CLAIM, access=self.sam)
        self.a.set_project_permissions("alex", "studio", REPO, "sam", role="reviewer")
        with self.assertRaises(AuthorizationError):
            stack_coordinate_task(CLAIM, access={**self.sam, "role": "owner"})
        seen = stack_coordinate_task(STATUS, access=self.sam)
        self.assertTrue(seen["reclaimable"])
        self.assertFalse(seen["owned_by_me"])
        self.a.remove_org_member("alex", "studio", "sam")
        with self.assertRaises(AuthorizationError):
            stack_coordinate_task(STATUS, access=self.sam)
        takeover = stack_coordinate_task({**CLAIM, "expected_revision": 1}, access=self.alex)
        self.assertTrue(takeover["owned_by_me"])

    def test_revoked_or_expired_session_cannot_hold_work_forever(self):
        for i, revoke in enumerate((False, True)):
            session = self.a.create_session("alex", ttl_seconds=5)
            client = self.context(self.a, "alex", session)
            claim = {**CLAIM, "issue_number": 100 + i, "request_id": f"claim-{i}"}
            stack_coordinate_task(claim, access=client)
            if revoke:
                self.a.revoke_session(session["session_token"])
            else:
                self.now += 5
            with self.assertRaises(AuthenticationError):
                stack_coordinate_task(claim, access=client)
            self.assertTrue(stack_coordinate_task({**STATUS, "issue_number": 100 + i}, access=self.sam)["reclaimable"])
            recovered = stack_coordinate_task({**claim, "expected_revision": 1}, access=self.sam)
            self.assertEqual((recovered["owner"], recovered["revision"]), ("sam", 2))

    def test_status_is_read_only_and_expiry_blocks_late_writes(self):
        db = self.a._conn
        db.execute("PRAGMA query_only = ON")
        empty = stack_coordinate_task(STATUS, access=self.alex)
        self.assertIsNone(empty["lease_expires_at"])
        db.execute("PRAGMA query_only = OFF")
        started = stack_coordinate_task(CLAIM, access=self.alex)
        self.assertEqual(started["lease_expires_at"], self.now + 900)
        before = list(db.iterdump())
        self.now += 899
        self.assertTrue(stack_coordinate_task(STATUS, access=self.alex)["owned_by_me"])
        self.assertFalse(stack_coordinate_task(STATUS, access=self.sam)["reclaimable"])
        self.now += 1
        expired = stack_coordinate_task(STATUS, access=self.alex)
        self.assertTrue(expired["reclaimable"])
        self.assertFalse(expired["owned_by_me"])
        self.assertEqual(expired["revision"], 1)
        self.assertEqual(list(db.iterdump()), before)
        for attempt in (CLAIM, HEARTBEAT, *(
            {**HEARTBEAT, "action": action, "request_id": action} for action in ("complete", "release", "block")
        )):
            late = stack_coordinate_task(attempt, access=self.alex)
            self.assertEqual((late["outcome"], late["revision"]), ("conflict", 1))
            self.assertFalse(late["owned_by_me"])
        taken = stack_coordinate_task({**CLAIM, "expected_revision": 1}, access=self.sam)
        self.assertEqual((taken["owner"], taken["revision"], taken["lease_expires_at"]), ("sam", 2, self.now + 900))

    def test_heartbeat_only_renews_one_claim_survives_restart_and_never_updates_the_issue(self):
        first = stack_coordinate_task(CLAIM, access=self.alex)
        second = {**ISSUE, "issue_number": 43}
        stack_coordinate_task({**CLAIM, **second, "request_id": "take-43"}, access=self.alex)
        before = self.a.list_audit_events("alex", "studio")
        self.now += 300
        renewed = stack_coordinate_task(HEARTBEAT, access=self.alex)
        self.assertEqual(renewed, {**first, "lease_expires_at": self.now + 900, "outcome": "renewed"})
        self.a.close()
        client = {**self.alex, "_workspace_store": self.connect()}
        self.now += 600
        replay = stack_coordinate_task(HEARTBEAT, access=client)
        self.assertEqual(replay, {**renewed, "replayed": True})
        self.assertTrue(stack_coordinate_task({**STATUS, **second}, access=client)["reclaimable"])
        self.assertFalse(stack_coordinate_task(STATUS, access=self.sam)["reclaimable"])
        self.assertEqual(self.b.list_audit_events("alex", "studio"), before)
        self.assertEqual(self.b._conn.execute("SELECT COUNT(*) FROM task_requests").fetchone()[0], 2)
        self.now += 300
        stale = stack_coordinate_task(HEARTBEAT, access=client)
        self.assertEqual((stale["outcome"], stale["owned_by_me"], stale["replayed"]), ("conflict", False, True))

    def test_heartbeat_requires_current_owner_revision_and_live_access(self):
        stack_coordinate_task(CLAIM, access=self.sam)
        self.now += 400
        other = {**self.sam, "_runner_token": secrets.token_hex(32)}
        wrong_revision = {**HEARTBEAT, "expected_revision": 3, "request_id": "too-early"}
        for ctx, args in ((other, HEARTBEAT), (self.alex, HEARTBEAT), (self.sam, wrong_revision)):
            denied = stack_coordinate_task(args, access=ctx)
            self.assertEqual((denied["outcome"], denied["lease_expires_at"]), ("conflict", self.now + 500))
        for invalid in ({"pr_number": 20}, {"handoff_comment_id": 30}, {"request_id": CLAIM["request_id"]}):
            with self.assertRaises(ValidationError):
                stack_coordinate_task({**HEARTBEAT, **invalid}, access=self.sam)
        stack_coordinate_task(HEARTBEAT, access=self.sam)
        with self.assertRaises(ValidationError):
            stack_coordinate_task({**HEARTBEAT, "action": "release"}, access=self.sam)
        released = stack_coordinate_task({**HEARTBEAT, "action": "release", "request_id": "pass"}, access=self.sam)
        self.assertIsNone(released["lease_expires_at"])
        taken = stack_coordinate_task({**CLAIM, "expected_revision": 2, "request_id": "resume"}, access=self.sam)
        self.now += 100
        for stale in (HEARTBEAT, wrong_revision, {**HEARTBEAT, "request_id": "late"}):
            reply = stack_coordinate_task(stale, access=self.sam)
            self.assertEqual((reply["outcome"], reply["lease_expires_at"]), ("conflict", taken["lease_expires_at"]))
        self.a.set_project_permissions("alex", "studio", REPO, "sam", role="reviewer")
        with self.assertRaises(AuthorizationError):
            stack_coordinate_task({**wrong_revision, "request_id": "downgraded"}, access=self.sam)
        self.assertTrue(stack_coordinate_task(STATUS, access=self.alex)["reclaimable"])

    def test_dead_runner_recovery_race_rejects_heartbeat_at_expiry(self):
        stack_coordinate_task(CLAIM, access=self.alex)
        self.now += 900
        third = self.context(self.connect(), "alex")
        contenders = (self.sam, third)
        barrier = threading.Barrier(3, timeout=5)

        def race(ctx, attempt):
            barrier.wait()
            return stack_coordinate_task(attempt, access=ctx)

        with ThreadPoolExecutor(max_workers=3) as pool:
            pulse = pool.submit(race, self.alex, HEARTBEAT)
            bids = [pool.submit(race, ctx, {**CLAIM, "expected_revision": 1}) for ctx in contenders]
            results = [bid.result() for bid in bids]
        self.assertEqual(pulse.result()["outcome"], "conflict")
        self.assertCountEqual([r["outcome"] for r in results], ["applied", "conflict"])
        self.assertEqual(sum(r["owned_by_me"] for r in results), 1)
        self.assertEqual({r["revision"] for r in results}, {2})
        self.assertEqual(len({r["owner"] for r in results}), 1)

    def test_bad_input_is_refused_and_no_raw_credentials_or_request_ids_escape(self):
        for bad in ({"issue_number": True}, {"issue_number": 0}, {"issue_number": 2**63},
                    {"issue_number": "42"}, {"repo": "../repo"}, {"action": "force"},
                    {"command": "do something"}, {"_session_id": self.alex["_session_id"]},
                    {"request_id": ""}, {"request_id": "bad id"}, {"expected_revision": False},
                    {"action": "release", "handoff_comment_id": "https://example.invalid"},
                    {"action": "block", "pr_number": -1}, {"action": "block", "note": "private"}):
            with self.assertRaises(ValidationError):
                stack_coordinate_task({**CLAIM, **bad}, access=self.alex)
        for field in CLAIM:
            with self.assertRaises(ValidationError):
                stack_coordinate_task({k: v for k, v in CLAIM.items() if k != field}, access=self.alex)
        raw = "sensitive-client-generated-id"
        reply = stack_coordinate_task({**CLAIM, "request_id": raw}, access=self.alex)
        self.assertNotIn(self.alex["_session_id"], json.dumps(reply))
        self.assertNotIn(raw, json.dumps(reply))
        self.assertNotIn(raw, "\n".join(self.a._conn.iterdump()))

    def test_failed_audit_rolls_back_the_claim_and_request(self):
        with patch.object(self.a, "_audit", side_effect=RuntimeError("test failure")):
            with self.assertRaises(RuntimeError):
                stack_coordinate_task(CLAIM, access=self.alex)
        self.assertEqual(stack_coordinate_task(STATUS, access=self.sam)["revision"], 0)
        fresh = stack_coordinate_task(CLAIM, access=self.alex)
        self.assertFalse(fresh["replayed"])
        self.assertTrue(fresh["owned_by_me"])


if __name__ == "__main__":
    unittest.main()
