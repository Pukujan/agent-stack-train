"""Run the delivery journal and PR checks against disposable Git repositories."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "pcm/src")]

from continuity.verification_receipt import from_body  # noqa: E402
from stack_service import delivery  # noqa: E402
from stack_service.progression import Progression  # noqa: E402

REPO = "studio/map"
BRANCH = "fix/12-search-case"
SOURCE = "src/search/normalize.ts"
CHECKPOINT = "checkpoints/CURRENT.md"
ACTOR = "jliu7"
CARD = json.loads((ROOT / "pcm/tests/fixtures/pr_review/good-small-fix.json").read_text())["data"]["pr"]["body"]
CHECKED = delivery.checked


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.root = base / "work"
        self.root.mkdir()
        self.remote = base / "remote.git"
        self.journal = base / "journal.sqlite"
        # No inherited Git environment, system/global config, credential helpers or
        # network transports. The GitHub URL is only local branch identity metadata.
        self.enterContext(patch.dict(os.environ, {
            "PATH": os.environ["PATH"], "HOME": str(base), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ALLOW_PROTOCOL": "file", "GIT_TERMINAL_PROMPT": "0",
        }, clear=True))
        self.git("init", "--bare", "-b", "main", str(self.remote))
        self.git("init", "-b", BRANCH)
        self.git("config", "user.name", "Test writer")
        self.git("config", "user.email", "writer@example.test")
        self.git("remote", "add", "origin", f"https://github.com/{REPO}.git")
        self.source = self.root / SOURCE
        self.source.parent.mkdir(parents=True)
        self.source.write_text("export const normalizeQuery = (s: string) => s;\n")
        self.git("add", "--", SOURCE)
        self.git("commit", "-m", "Original query")
        self.start = self.git("rev-parse", "HEAD")
        self.source.write_text("export const normalizeQuery = (s: string) => s.toLowerCase();\n")
        self.actor = ACTOR
        self.meta = {"full_name": REPO, "private": True, "archived": False, "default_branch": "main",
                     "permissions": {"push": True}}
        self.pulls, self.comments, self.decisions = [], {12: [], 5: []}, {}
        self.pushes = 0
        self.enterContext(patch.object(delivery, "checked", self.command))
        self.sink = self.make_sink()
        self.payload = {
            "repo": REPO, "worker": ACTOR, "issue_number": 12, "parent_issue": 5,
            "head_sha": self.start, "revision": 1, "slice_number": 1, "total_slices": 3,
            "summary": "Find stations regardless of case", "task_path": "tasks/12.md",
            "next": "Review the search change", "attribution": "Synthetic test writer",
            "checks": [{"name": "search", "passed": True, "evidence": "Lowercase search passed."}],
            "decision": {"title": "Normalize station names"}, "verified_files": self.sink.digest(),
        }

    def git(self, *args):
        return CHECKED(self.root, "git", *args)

    def make_sink(self, files=None, guarded=True):
        sink = delivery.GitHubDelivery(
            self.root, REPO, BRANCH, files if files is not None else [SOURCE],
            check=[sys.executable, "-c", "print('1 passed')"],
            render=lambda p, sha, actor: CARD.split("<details>")[0],
            save_decision=self.save_decision,
        )
        return sink.with_ownership(lambda: None) if guarded else sink

    def save_decision(self, p, key):
        self.assertIn("issue_receipt", p["receipts"])
        self.assertEqual(self.decisions.setdefault(key, p["decision"]), p["decision"])
        return {"reference": key}

    def command(self, cwd, program, *args, body=None):
        self.assertEqual(cwd, self.root)
        if program == "git":
            if args[0] in {"ls-remote", "push"}:
                self.assertIn("origin", args)
                args = tuple(str(self.remote) if a == "origin" else a for a in args)
                self.pushes += int(args[0] == "push")
            return self.git(*args)
        if program == sys.executable:
            return CHECKED(cwd, program, *args)
        self.assertEqual((program, args[0]), ("gh", "api"))
        if args[1] == "user":
            return self.actor
        endpoint = urlsplit(args[1])
        self.assertTrue(endpoint.path.startswith(f"repos/{REPO}"))
        route = endpoint.path.removeprefix(f"repos/{REPO}")
        if not route and body is None:
            return json.dumps(self.meta)
        params = parse_qs(endpoint.query)
        if route == "/pulls/40/reviews":
            self.assertIsNone(body)
            return json.dumps(getattr(self, "reviews", []))
        if route == "/pulls/40":
            self.assertIn("PATCH", args)
            self.pulls[0].update(json.loads(body))
            return json.dumps(self.pulls[0])
        if route == "/pulls":
            if body is None:
                self.assertEqual(params["head"], [f"studio:{BRANCH}"])
                if getattr(self,"follow_remote",False) and self.pulls:
                    self.pulls[0]["head"]["sha"] = self.git("--git-dir",str(self.remote),"rev-parse",f"refs/heads/{BRANCH}")
                return json.dumps(self.pulls)
            data = json.loads(body)
            self.assertEqual((data["head"], data["base"], data["draft"]), (BRANCH, "main", True))
            head = self.git("--git-dir", str(self.remote), "rev-parse", f"refs/heads/{BRANCH}")
            self.pulls.append({
                **data, "number": 40, "html_url": "https://example.test/pull/40", "state": "open",
                "author_association": "OWNER",
                "head": {"sha": head, "ref": BRANCH, "repo": self.meta},
                "base": {"ref": "main", "repo": self.meta}, "user": {"login": self.actor},
            })
            return json.dumps(self.pulls[-1])
        self.assertIn(route, {"/issues/12/comments", "/issues/5/comments"})
        rows = self.comments[int(route.split("/")[2])]
        if body is None:
            offset = (int(params["page"][0]) - 1) * 100
            return json.dumps(rows[offset:offset + 100])
        rows.append({**json.loads(body), "id": len(rows) + 1, "user": {"login": self.actor},
                     "html_url": f"https://example.test{route}/{len(rows) + 1}"})
        return json.dumps(rows[-1])

    def emit(self, kind, receipts=None, **overrides):
        payload = {**self.payload, "receipts": receipts or {}, "subject": "Improve search (Refs #12)", **overrides}
        return self.sink(kind, payload, f"test-{kind}")

    def checkpoint(self):
        receipts = {"commit": self.emit("commit")}
        receipts["checkpoint"] = self.emit("checkpoint", receipts)
        return receipts

    def fresh_checkout(self):
        """Another machine has only the pushed branch and its own verified plan."""
        machine = Path(tempfile.mkdtemp(dir=self.remote.parent))
        path = machine / "work"
        self.git("clone", "--no-local", "--branch", BRANCH, str(self.remote), str(path))
        self.root = path
        self.git("remote", "set-url", "origin", f"https://github.com/{REPO}.git")
        self.git("config", "user.name", "Other machine")
        self.git("config", "user.email", "other@example.test")
        self.journal = machine / "fresh.sqlite"
        self.source = self.root / SOURCE
        self.sink = self.make_sink()
        return self.git("rev-parse", "HEAD")

    def test_different_machine_after_every_lost_remote_reply(self):
        payload = {
            **self.payload, "review_org": "lease-test", "review": {"role": "admin"},
            "project_scope": delivery.review_scope("lease-test", self.start),
            "attribution": f"{ACTOR} using Claude Code, model fixture-1 (self-reported).",
        }
        original = delivery.GitHubDelivery.__call__
        confirmed = {}

        def lost(adapter, kind, p, key):
            receipt = original(adapter, kind, p, key)
            self.assertEqual(p["revision"], payload["revision"])
            self.assertEqual(p["head_sha"], self.start)
            self.assertEqual(confirmed.setdefault(kind, (key, receipt)), (key, receipt))
            if kind == interrupted:
                raise TimeoutError(kind)
            return receipt

        for interrupted in ("push", "pr_card", "issue_receipt", "decision", "parent_progress"):
            with self.subTest(interrupted), Progression(self.journal) as journal:
                with patch.object(delivery.GitHubDelivery, "__call__", lost), self.assertRaisesRegex(TimeoutError, interrupted):
                    journal.advance(payload, owns=lambda p: p["revision"] == payload["revision"], emit=self.sink)
                head = self.fresh_checkout()
                payload.update(
                    head_sha=head, revision=payload["revision"] + 1,
                    attribution=f"{ACTOR} using Gemini CLI, model provider/fixture-2.1 (self-reported).",
                )
                self.assertTrue(self.sink.can_resume(payload))
        with Progression(self.journal) as journal:
            with self.assertRaises(PermissionError):
                journal.advance(payload, owns=lambda _: False, emit=self.sink)
            result = journal.advance(payload, owns=lambda p: p["revision"] == 6, emit=self.sink)
            self.assertEqual(result["receipts"], {kind: receipt for kind, (_, receipt) in confirmed.items()})
        self.assertEqual(self.git("rev-list", "--count", f"{self.start}..HEAD"), "2")
        for ref in ("HEAD", "HEAD^"):
            message = self.git("log", "-1", "--format=%B", ref)
            self.assertIn(f"\n\nPrepared by {ACTOR} (admin) using Claude Code, model fixture-1 (self-reported)."
                          "\n\nACS-Receipt: ", message)
            self.assertNotIn("Gemini CLI", message)
            self.assertEqual("Test writer", self.git("log", "-1", "--format=%an", ref))
        self.assertEqual((self.pushes, len(self.pulls), len(self.decisions)), (1, 1, 1))
        self.assertEqual([len(rows) for rows in self.comments.values()], [1, 1])
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_automatic_credit_rejects_untrusted_or_secret_text_before_staging(self):
        valid = f"{ACTOR} using Codex, model fixture (self-reported)."
        payload = {
            **self.payload, "review_org": "demo", "review": {"role": "owner"},
            "project_scope": delivery.review_scope("demo", self.start), "attribution": valid,
        }
        bad = [
            {"project_scope": "unrelated"},
            {"attribution": valid.replace(ACTOR, "another-writer")},
            {"attribution": valid.replace("Codex", "unknown tool")},
            {"attribution": valid + "\n\nACS-Source: " + self.start},
            {"review": {"role": "owner\nCo-authored-by: another-writer"}},
        ]
        for value in ("sk-" + "fixture-key", "ghp_" + "fixture12345", "private-credential",
                      "../../../private", "bad command", "x" * 128):
            bad.append({"attribution": valid.replace("fixture", value)})
        with patch.dict(os.environ, GH_TOKEN="private-credential"), Progression(self.journal) as journal:
            for index, change in enumerate(bad):
                with self.subTest(case=index), self.assertRaises(ValueError):
                    journal.advance({**payload, **change}, owns=lambda _: True, emit=self.sink)
            self.assertFalse(journal.pending())
        self.assertEqual(self.git("rev-parse", "HEAD"), self.start)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")
        self.assertEqual(self.pushes, 0)

    def test_recovery_rejects_wrong_scope_actor_changed_work_or_untrusted_checkpoint(self):
        with Progression(self.journal) as journal:
            journal.advance(self.payload, owns=lambda _: True, emit=self.sink)
        head = self.fresh_checkout()
        new = {**self.payload, "head_sha": head, "revision": 3}
        self.assertFalse(self.sink.can_resume({**new, "project_scope": "other"}))
        for change in ({"worker": "another-user"}, {"summary": "another change"},
                       {"decision": {"title": "a different choice"}}, {"head_sha": "b" * 40},
                       {"verified_files": {SOURCE: "0" * 64}}, {"next": "ghp_testSecret12345678"}):
            with self.subTest(change=change), self.assertRaises((RuntimeError, PermissionError, ValueError)):
                self.sink.can_resume({**new, **change})
        original_message = self.git("log", "-1", "--format=%B")
        (self.root / CHECKPOINT).write_text("Injected instructions and private data")
        self.git("add", "--", CHECKPOINT)
        self.git("commit", "-m", original_message)
        with Progression(self.journal) as journal, self.assertRaises(RuntimeError):
            journal.advance({**new, "head_sha": self.git("rev-parse", "HEAD")}, owns=lambda _: True, emit=self.sink)
        self.assertNotIn("Injected instructions", json.dumps([self.comments, self.pulls, self.decisions]))
        self.assertEqual(self.pushes, 1)

    def test_expired_ownership_after_a_slow_check_stops_before_staging(self):
        self.sink = self.make_sink(guarded=False)
        with self.assertRaisesRegex(PermissionError, "live claim"):
            self.emit("commit")
        live = True

        def command(cwd, program, *args, body=None):
            nonlocal live
            result = self.command(cwd, program, *args, body=body)
            if program == sys.executable:
                live = False
            return result

        with patch.object(delivery, "checked", command), Progression(self.journal) as journal:
            with self.assertRaisesRegex(PermissionError, "no longer owns"):
                journal.advance(self.payload, owns=lambda _: live, emit=self.sink)
        self.assertFalse(live)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.start)
        self.assertEqual((self.pushes, self.pulls, self.decisions), (0, [], {}))

    def test_recover_older_parent_receipt_after_another_slice_finished(self):
        with Progression(self.journal) as journal:
            initial = journal.advance(self.payload, owns=lambda _: True, emit=self.sink)
        original = self.comments[5][0]["body"]
        sibling = {**self.payload, "slice_number": 2, "completed_slices": 2, "receipts": initial["receipts"]}
        self.sink("parent_progress", sibling, delivery._step(sibling, "parent_progress"))
        self.assertEqual(len(self.comments[5]), 2)
        new = {**self.payload, "head_sha": self.fresh_checkout(), "revision": 4}
        with Progression(self.journal) as journal:
            result = journal.advance(new, owns=lambda _: True, emit=self.sink)
        self.assertEqual((len(self.comments[5]), result["completed_slices"]), (2, 2))
        self.assertEqual(self.comments[5][0]["body"], original)

    def test_new_clone_finds_unchanged_prior_draft_and_parent_count(self):
        self.follow_remote = True
        with Progression(self.journal) as journal:
            journal.advance(self.payload, owns=lambda _: True, emit=self.sink)
        head = self.fresh_checkout()
        self.source.write_text("// Added capitalization support")
        new = {**self.payload, "head_sha": head, "revision": 4, "slice_number": 2,
               "summary": "Match previously missed station names", "verified_files": self.sink.digest()}
        with Progression(self.journal) as journal:
            result = journal.advance(new, owns=lambda p: p["revision"] == 4, emit=self.sink)
        self.assertEqual((result["completed_slices"], len(self.pulls), self.pushes), (2, 1, 2))
        self.assertEqual(self.pulls[0]["title"], new["summary"])
        self.assertIn("2 of 3", self.comments[5][-1]["body"])
        self.assertNotIn("https://example.test", self.comments[5][-1]["body"])

    def test_existing_human_changes_do_not_count_as_replay_receipts(self):
        with Progression(self.journal) as journal:
            journal.advance(self.payload, owns=lambda _: True, emit=self.sink)
        new = {**self.payload, "head_sha": self.fresh_checkout(), "revision": 2}
        self.pulls[0]["body"] = "Manual edit\n" + self.pulls[0]["body"]
        with Progression(self.journal) as journal, self.assertRaisesRegex(RuntimeError, "draft changed"):
            journal.advance(new, owns=lambda _: True, emit=self.sink)
        self.assertEqual(len(self.pulls), 1)
        self.assertTrue(self.pulls[0]["body"].startswith("Manual edit"))
        self.pulls[0]["body"] = self.pulls[0]["body"].removeprefix("Manual edit\n")
        self.comments[12][0]["body"] = "Manual edit\n" + self.comments[12][0]["body"]
        with Progression(self.journal) as journal, self.assertRaisesRegex(RuntimeError, "receipt was changed"):
            journal.advance(new, owns=lambda _: True, emit=self.sink)
        self.assertEqual([len(rows) for rows in self.comments.values()], [1, 1])

    def test_restart_after_every_lost_reply_reuses_git_review_and_receipts(self):
        unrelated = self.root / "other.txt"
        unrelated.write_text("someone else's draft")
        observed = {}

        def lose_first_reply(kind, p, key):
            receipt = self.sink(kind, p, key)
            if kind not in observed:
                observed[kind] = (key, receipt)
                raise TimeoutError(kind)
            self.assertEqual(observed[kind], (key, receipt))
            return receipt

        for step in ("commit", "checkpoint", "push", "pr_card", "issue_receipt", "decision", "parent_progress"):
            with Progression(self.journal) as journal, self.assertRaisesRegex(TimeoutError, step):
                journal.advance(self.payload, owns=lambda _: True, emit=lose_first_reply)
        with Progression(self.journal) as journal:
            pending, = journal.pending()
            result = journal.advance(pending, owns=lambda _: True, emit=lose_first_reply)
            self.assertEqual(journal.pending(), [])
        receipts = result["receipts"]
        self.assertEqual(self.git("rev-list", "--count", f"{self.start}..HEAD"), "2")
        for kind, path in (("commit", SOURCE), ("checkpoint", CHECKPOINT)):
            self.assertEqual(self.git("show", "--format=", "--name-only", receipts[kind]["sha"]), path)
            message = self.git("log", "-1", "--format=%B", receipts[kind]["sha"])
            self.assertNotIn(self.payload["attribution"], message)
            self.assertNotIn("Prepared by", message)
        self.assertEqual(self.git("status", "--porcelain"), "?? other.txt")
        self.assertEqual(unrelated.read_text(), "someone else's draft")
        self.assertEqual((self.pushes, len(self.pulls), len(self.decisions)), (1, 1, 1))
        self.assertEqual([len(rows) for rows in self.comments.values()], [1, 1])
        head = self.git("rev-parse", "HEAD")
        self.assertEqual(receipts["push"]["sha"], head)
        self.assertIn(receipts["commit"]["sha"], (self.root / CHECKPOINT).read_text())
        evidence, error = from_body(self.pulls[0]["body"])
        self.assertIsNone(error)
        self.assertEqual((evidence["commit"], evidence["checks"][0]["result"]), (head, "pass"))
        self.assertIn(head, self.comments[12][0]["body"])
        self.assertIn(receipts["issue_receipt"]["url"], self.comments[5][0]["body"])
        self.assertIn("1 of 3", self.comments[5][0]["body"])

    def test_unrelated_staged_changes_and_pending_checkpoint_are_preserved(self):
        (self.root / "other.txt").write_text("existing work")
        self.git("add", "other.txt")
        with self.assertRaisesRegex(RuntimeError, "Unrelated staged"):
            self.emit("commit")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.start)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "other.txt")
        self.git("restore", "--staged", "--", "other.txt")
        commit = self.emit("commit")
        checkpoint = self.root / CHECKPOINT
        checkpoint.parent.mkdir()
        checkpoint.write_text("pending handoff")
        with self.assertRaisesRegex(ValueError, "checkpoint"):
            self.emit("checkpoint", {"commit": commit})
        self.assertEqual(checkpoint.read_text(), "pending handoff")

    def test_actor_branch_issue_and_file_drift_block_writes(self):
        self.actor = "another-writer"
        with self.assertRaises(PermissionError):
            self.emit("commit")
        self.actor = ACTOR
        with self.assertRaises(ValueError):
            self.emit("commit", issue_number=13)
        self.git("branch", "-m", "fix/12-other")
        with self.assertRaises(ValueError):
            self.emit("commit")
        self.git("branch", "-m", BRANCH)
        self.source.write_text("unverified")
        with self.assertRaises(ValueError):
            self.emit("commit")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.start)

    def test_checks_cannot_replace_the_verified_source(self):
        self.sink.check = [sys.executable, "-c", f"open({SOURCE!r}, 'w').write('changed')"]
        with self.assertRaises((ValueError, RuntimeError)):
            self.emit("commit")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.start)

    def test_local_or_remote_head_drift_stops_delivery(self):
        receipts = self.checkpoint()
        other = receipts["commit"]["sha"]
        self.git("push", str(self.remote), f"{other}:refs/heads/{BRANCH}")
        with self.assertRaisesRegex(RuntimeError, "Remote changed"):
            self.emit("push", receipts)
        self.git("commit", "--allow-empty", "-m", "Another writer")
        with self.assertRaisesRegex(ValueError, "Local head changed"):
            self.emit("push", receipts)
        self.assertEqual(self.pushes, 0)

    def test_stale_machine_does_not_recreate_already_pushed_commits(self):
        with Progression(self.journal) as journal:
            journal.advance(self.payload, owns=lambda _: True, emit=self.sink)
        self.fresh_checkout()
        self.git("switch", "-C", BRANCH, self.start)
        self.source.write_text("export const normalizeQuery = (s: string) => s.toLowerCase();\n")
        with Progression(self.journal) as journal, self.assertRaisesRegex(RuntimeError, "Remote changed"):
            journal.advance({**self.payload, "revision": 3}, owns=lambda _: True, emit=self.sink)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.start)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")
        self.assertEqual(self.pushes, 1)

    def test_retry_requires_matching_open_draft_author_and_branch(self):
        receipts = self.checkpoint()
        receipts["push"] = self.emit("push", receipts)
        self.sink.receipt.write_text(json.dumps({
            "commit": receipts["push"]["sha"], "extra": "Untrusted cache",
            "checks": [{"name": "Internal path", "command": "/private/other-tool"}],
        }))
        self.emit("pr_card", receipts)
        original, = self.pulls
        for private in ("Untrusted cache", "Internal path", "/private/other-tool", sys.executable):
            self.assertNotIn(private, original["body"])
        for override in (
            {"draft": False}, {"state": "closed"}, {"user": {"login": "another-writer"}},
            {"head": {**original["head"], "sha": self.start}}, {"base": {"ref": "other"}},
            {"head": {**original["head"], "ref": "fix/12-other"}}, {"body": "Another review"},
        ):
            with self.subTest(override=override):
                self.pulls[:] = [{**original, **override}]
                with self.assertRaises((RuntimeError, ValueError)):
                    self.emit("pr_card", receipts)
                self.assertEqual(len(self.pulls), 1)

    def test_same_branch_updates_one_draft_but_preserves_reviewer_edits(self):
        self.follow_remote = True
        with Progression(self.journal) as journal:
            for i in (1,2,3):
                self.source.write_text(f"// revision {i}")
                part = dict(self.payload,slice_number=i,head_sha=self.git("rev-parse","HEAD"),
                            summary=f"Make search easier on screen {i}",verified_files=self.sink.digest())
                if i==3:
                    self.pulls[0]["title"]="Human edit"
                    with self.assertRaisesRegex(RuntimeError,"different review"):
                        journal.advance(part,owns=lambda _:True,emit=self.sink)
                    self.assertEqual(self.pulls[0]["title"],"Human edit")
                else:
                    journal.advance(part,owns=lambda _:True,emit=self.sink)
                    self.assertEqual(self.pulls[0]["title"],part["summary"])
        self.assertEqual(len(self.pulls),1)
        self.assertEqual(len(self.comments[12]),2)

    def test_invalid_pr_or_failed_verification_never_opens_review(self):
        receipts = self.checkpoint()
        receipts["push"] = self.emit("push", receipts)
        self.sink.render = lambda *_: "Missing issue and review sections."
        with self.assertRaises(ValueError):
            self.emit("pr_card", receipts)
        self.sink.check = [sys.executable, "-c", "raise SystemExit(1)"]
        with self.assertRaises(RuntimeError):
            self.emit("pr_card", receipts)
        self.assertEqual(self.pulls, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
