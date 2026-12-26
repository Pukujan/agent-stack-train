"""Exercise local delivery under concurrent workers, lost replies and changing claims."""

from __future__ import annotations

import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from stack_service.progression import Progression  # noqa: E402

STEPS = ["commit", "checkpoint", "push", "pr_card", "issue_receipt", "decision", "parent_progress"]


def verified(number=1, **changes):
    return {
        "repo": "studio/example", "parent_issue": 42, "issue_number": number + 100,
        "worker": f"worker-{number}", "slice_number": number, "revision": 3,
        "head_sha": f"{number:040x}", "summary": f"Recover interrupted uploads for sample {number}",
        "checks": [{"name": "upload test", "passed": True, "evidence": "receipt-42"}],
        "decision": {"title": "Keep a retry record"},
        **changes,
    }


def owner(result):
    return result["revision"] == 3


class ProgressionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "journal.sqlite"

    def deliver(self, result, emit, owns=owner):
        with Progression(self.path) as journal:
            return journal.advance(result, owns=owns, emit=emit)

    def test_lost_reply_at_every_step_recovers_exact_payload_and_key(self):
        for idx, interrupted in enumerate(STEPS, start=1):
            with self.subTest(interrupted=interrupted):
                calls = []
                delivered = {}
                source = verified(parent_issue=200 + idx)

                def emit(kind, payload, key):
                    calls.append(kind)
                    if key in delivered:
                        self.assertEqual(delivered[key], (kind, payload))
                    else:
                        delivered[key] = (kind, payload)
                        if kind == interrupted:
                            raise TimeoutError("receipt lost after sink success")
                    return {"reference": key}

                with self.assertRaises(TimeoutError):
                    self.deliver(source, emit)
                with Progression(self.path) as journal:
                    pending, = journal.pending()
                    out = journal.advance(pending, owns=owner, emit=emit)
                    self.assertEqual(journal.pending(), [])
                self.assertEqual(out["state"], "complete")
                self.assertEqual(out["completed_slices"], 1)
                self.assertEqual(out["total_slices"], 10)
                self.assertEqual(self.deliver(source, emit), out)
                self.assertEqual(calls, STEPS[:idx] + STEPS[idx - 1:])
                self.assertEqual([v[0] for v in delivered.values()], STEPS)
                for i, (_, payload) in enumerate(delivered.values()):
                    self.assertIn("Refs #101", payload["subject"])
                    self.assertEqual(set(payload["receipts"]), set(STEPS[:i]))
                    self.assertEqual(payload["completed_slices"], int(i == len(STEPS) - 1))

    def test_parallel_teams_deliver_monotone_parent_progress(self):
        for workers, total in ((3, 10), (5, 16), (1, 1)):
            with self.subTest(workers=workers, total=total):
                writes, counts = [], []
                barrier = threading.Barrier(workers, timeout=10)

                def emit(kind, payload, key):
                    if kind == "commit" and payload["slice_number"] <= workers:
                        barrier.wait()  # Each runner must be able to enter the sink at once.
                    if kind == "parent_progress":
                        counts.append(payload["completed_slices"])
                    writes.append((kind, key))
                    return {"reference": key}

                def run(number):
                    return self.deliver(verified(
                        number, parent_issue=300 + total, total_slices=total,
                        worker=f"worker-{(number - 1) % workers}", decision=None,
                    ), emit)

                with ThreadPoolExecutor(max_workers=workers) as pool:
                    list(pool.map(run, range(1, total + 1)))
                self.assertEqual(run(1)["completed_slices"], total)
                self.assertEqual(counts, list(range(1, total + 1)))
                self.assertEqual(len(writes), total * 6)
                self.assertEqual(len({key for _, key in writes}), len(writes))
                self.assertEqual({k for k, _ in writes}, set(STEPS) - {"decision"})

    def test_racing_exact_retries_do_not_both_call_the_sink(self):
        ready = threading.Barrier(3, timeout=10)
        calls = []

        def run(_):
            ready.wait()
            return self.deliver(verified(), lambda kind, payload, key: calls.append(kind) or {"reference": key})

        with ThreadPoolExecutor(max_workers=3) as pool:
            a, b, c = list(pool.map(run, range(3)))
        self.assertEqual(a, b)
        self.assertEqual(a, c)
        self.assertEqual(calls, STEPS)

    def test_interrupted_rollup_does_not_let_another_worker_regress_or_duplicate_the_count(self):
        counts = []
        failed = False

        def emit(kind, payload, key):
            nonlocal failed
            if kind == "parent_progress":
                if not failed:
                    failed = True
                    raise TimeoutError("interrupted")
                counts.append(payload["completed_slices"])
            return {"id": key}

        with self.assertRaises(TimeoutError):
            self.deliver(verified(2), emit)
        with self.assertRaises(BlockingIOError):
            self.deliver(verified(1), emit)
        with Progression(self.path) as journal:
            for result in journal.pending():
                journal.advance(result, owns=owner, emit=emit)
            self.assertEqual(journal.pending(), [])
        self.assertEqual(counts, [1, 2])

    def test_ownership_is_checked_before_every_action(self):
        calls = []

        def emit(kind, payload, key):
            calls.append(kind)
            return {"reference": key}

        with self.assertRaises(PermissionError):
            self.deliver(verified(), emit, owns=lambda result: "yes")
        with self.assertRaises(PermissionError):
            self.deliver(verified(), emit, owns=lambda result: "push" not in calls)
        self.assertEqual(calls, STEPS[:3])
        with self.assertRaises(PermissionError):
            self.deliver(verified(), emit, owns=lambda result: False)
        self.assertEqual(calls, STEPS[:3])
        self.deliver(verified(), emit)
        self.assertEqual(calls, STEPS)

    def test_failed_checks_false_receipts_and_conflicting_retries_do_not_advance(self):
        sink = Mock(return_value={"ok": False})
        for change in (
            {"checks": []}, {"checks": [{"name": "test", "passed": False, "evidence": "run"}]},
            {"checks": [{"name": "test", "passed": True}]}, {"head_sha": "branch"},
            {"slice_number": True}, {"slice_number": 11}, {"total_slices": 0}, {"parent_issue": 101},
            {"revision": 0}, {"receipts": {"push": "forged"}}, {"project_scope": "../other"},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.deliver(verified(**change), sink)
        sink.assert_not_called()
        with self.assertRaises(ValueError):
            self.deliver(verified(), sink)
        self.assertEqual(sink.call_count, 1)
        with Progression(self.path) as journal:
            self.assertEqual(len(journal.pending()), 1)
        sink.return_value = {"ok": True}
        self.deliver(verified(), sink)
        for result in (verified(head_sha="a" * 40), verified(worker="someone"), verified(2, total_slices=9)):
            with self.assertRaises(ValueError):
                self.deliver(result, sink)
        self.assertEqual(sink.call_count, 1 + len(STEPS))

    def test_scopes_with_identical_issue_numbers_are_independent(self):
        sink = Mock(return_value={"ok": True})
        for scope in ("studio-a", "studio-b"):
            result = verified(project_scope=scope)
            self.assertEqual(self.deliver(result, sink)["completed_slices"], 1)
            self.deliver({**result, "repo": "STUDIO/EXAMPLE"}, sink)
        self.assertEqual(len({call.args[2] for call in sink.call_args_list}), 2 * len(STEPS))
        self.assertEqual(sink.call_count, 2 * len(STEPS))

    def test_newly_claimed_revision_can_resume_only_the_identical_verified_work(self):
        calls = []

        def emit(kind, payload, key):
            calls.append((kind, payload["revision"], key))
            if kind == "decision" and payload["revision"] == 3:
                raise TimeoutError("lost response")
            return {"reference": key}

        original = verified()
        with self.assertRaises(TimeoutError):
            self.deliver(original, emit)
        renewed = {**original, "revision": 5}
        with self.assertRaises(PermissionError):
            self.deliver(renewed, emit, owns=owner)
        for diff in ({"worker": "someone-else"}, {"head_sha": "c" * 40}, {"summary": "different"}):
            with self.assertRaises(ValueError):
                self.deliver({**renewed, **diff}, emit, owns=lambda _: True)
        result = self.deliver(renewed, emit, owns=lambda p: p["revision"] == 5)
        self.assertEqual(result["state"], "complete")
        self.assertEqual([c[:2] for c in calls[-3:]], [("decision", 3), ("decision", 5), ("parent_progress", 5)])
        self.assertEqual(calls[-3][2], calls[-2][2])
        with self.assertRaises(ValueError):
            self.deliver(original, emit)


if __name__ == "__main__":
    unittest.main()
