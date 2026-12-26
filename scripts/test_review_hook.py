"""Automatic start-to-stop contract with real Git, the claim store and the delivery journal."""

import hashlib
import base64
import json
import threading
import unittest
from unittest.mock import patch

from scripts import test_delivery as fixture
from stack_service import review_hook
from stack_service.bridge import Bridge
from stack_service.mcp_server import create_http_server
from stack_service.key_broker import KeyBroker
from stack_service.coordination import stack_coordinate_task
from stack_service.workspace_store import WorkspaceStore


class Lifecycle(unittest.TestCase):
    def setUp(self):
        # The existing transport records writes locally. Do not depend on a live GitHub login.
        self.fx = fixture.DeliveryTests()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.root = self.fx.root
        self.fx.git("restore", fixture.SOURCE)
        self.state = self.root.parent / "private"
        self.state.mkdir()
        self.check = self.root.parent / "check.py"
        self.check.write_text(
            "from pathlib import Path\nassert 'toLowerCase' in Path('"
            + fixture.SOURCE
            + "').read_text()\n"
        )
        self.plan = {
            "root": str(self.root),
            "repo": fixture.REPO,
            "branch": fixture.BRANCH,
            "org": "demo",
            "verifier": str(self.check),
            "verifier_sha256": hashlib.sha256(self.check.read_bytes()).hexdigest(),
            "parent": 5,
            "slice": 1,
            "total": 2,
            "files": [fixture.SOURCE],
            "summary": "Commuters can find stations regardless of capitalization.",
            "before": "Searching with capital letters could hide a station.",
            "question": "Does the station you expected appear?",
            "assumption": "Travelers use mixed capitalization.",
            "check": "Station search",
            "evidence": "The verification script found case normalization.",
            "task": "Search issue 12.",
            "next": "Review the draft.",
            "unchanged": "Exact station names still work.",
        }
        self.db = WorkspaceStore(":memory:")
        self.addCleanup(self.db.close)
        self.db.create_organization("demo", "Test", fixture.ACTOR)
        self.db.add_project(fixture.ACTOR, "demo", fixture.REPO)
        self.session = self.db.create_session(fixture.ACTOR)
        self.calls = []
        self.issues = {"state": "open", "number": 12}
        orig = self.fx.sink.api.__func__

        def api(sink, suffix, *args, **kwargs):
            if suffix == "/issues/12":
                return self.issues
            if suffix == "/issues/12/parent":
                return {"number": 5}
            return orig(sink, suffix, *args, **kwargs)

        self.enterContext(patch.object(review_hook.GitHubDelivery, "api", api))
        self.sent = []
        self.sources = {
            "project_goal": "ok",
            "issue": "ok",
            "pcm_current": "ok",
            "decisions": "ok",
        }
        self.work = self.runner()

    def runner(self, name="one", app="codex"):
        session, actor = self.session, self.fx.actor
        if getattr(self, "http", False):
            # Only the GitHub and Octo upstreams are simulated. Every app's claim,
            # heartbeat, status, preparation report and handoff goes over HTTP.
            session = self.db.create_session(
                actor, github_access_token="fixture-" + actor, github_scopes="repo"
            )
            self.session = session
        bridge = Bridge(session["session_token"], self.root)
        transport = bridge.send

        def send(msg):
            tool = msg["params"]["name"]
            args = msg["params"]["arguments"]
            self.calls.append((tool, args))
            if getattr(self, "http", False):
                reply = transport(msg, timeout=5)
                self.assertNotIn(session["session_token"], json.dumps(reply))
                self.assertNotIn(
                    bridge.headers["X-ACS-Runner-Token"], json.dumps(reply)
                )
                return reply
            if tool == "stack_start_task":
                value = {
                    "repo": fixture.REPO,
                    "context_revision": args["revision"],
                    "issue": self.issues,
                    "project_goal": "Look up stations",
                    "pcm_current": "Inspect search behavior",
                    "harness_access": {
                        "role": "owner" if actor == fixture.ACTOR else "collaborator"
                    },
                    "routes": {},
                    "source_status": self.sources,
                    "decisions": [{"excerpt": "Use public stop names"}],
                }
            elif tool == "stack_coordinate_task":
                value = stack_coordinate_task(
                    args,
                    access={
                        "github_user": actor,
                        "github_repo": fixture.REPO,
                        "_session_id": session["session_id"],
                        "_workspace_store": self.db,
                        "_runner_token": bridge.headers["X-ACS-Runner-Token"],
                    },
                )
            elif tool == "stack_record_decision":
                self.sent.append(args)
                value = {
                    "repo": fixture.REPO,
                    "applied": True,
                    "status": "pending",
                    "external_id": "saved",
                }
            else:
                self.fail(tool)
            return {"result": {"structuredContent": value}}

        bridge.send = send
        return review_hook.Work(bridge, self.plan, self.state, app, name)

    def start(self, work=None):
        ctx = (work or self.work).handle(
            {
                "hook_event_name": "UserPromptSubmit",
                "prompt": "Make the dashboard easier to search. Private detail 6789.",
            }
        )
        self.assertEqual(self.calls[-2][1]["query"], "dashboard")
        text = ctx["hookSpecificOutput"]["additionalContext"]
        self.assertIn("public stop names", text)
        self.assertNotIn("6789", json.dumps(self.calls))
        self.assertNotIn(self.session["session_token"], text)

    def edit(self):
        self.work.handle({"hook_event_name": "PreToolUse", "tool_name": "apply_patch"})
        self.fx.source.write_text(
            "export const normalizeQuery = (s: string) => s.toLowerCase();\n"
        )

    def test_normal_prompt_to_review_and_restart(self):
        self.plan["files"].append("choice.md")
        self.plan["decision_file"] = "choice.md"
        self.start()
        self.edit()
        (self.root / "choice.md").write_text("Normalize case before matching.")
        stop = {"hook_event_name": "Stop", "model": "fixture"}
        self.assertIn("/pull/40", self.runner().handle(stop)["systemMessage"])
        self.assertEqual({}, self.runner().handle(stop))
        self.assertEqual(1, self.fx.pushes)
        self.assertEqual(
            40, review_hook.current_receipt(self.root, self.state)["pr_number"]
        )
        self.assertEqual(1, len(self.fx.pulls))
        pr = self.fx.pulls[0]
        self.assertTrue(pr["draft"])
        self.assertIn("model fixture", pr["body"])
        self.assertIn("Refs #12", pr["body"])
        self.assertEqual(
            self.fx.git("rev-parse", "HEAD"), fixture.from_body(pr["body"])[0]["commit"]
        )
        self.assertEqual([1, 1], [len(self.fx.comments[x]) for x in (12, 5)])
        self.assertEqual(1, len(self.sent))
        self.assertEqual("released", self.work.coord()["state"])
        self.assertIn(self.fx.git("rev-parse", "HEAD"), self.sent[0]["github_url"])
        self.fx.source.write_text("new work")
        self.assertIsNone(review_hook.current_receipt(self.root, self.state))

    def test_read_only_turn_never_claims_or_pushes(self):
        self.start()
        self.work.finish("fixture")
        self.assertFalse(self.fx.pushes)
        self.assertFalse(any(arg.get("action") == "claim" for _, arg in self.calls))

    def next_writer(self, name, app):
        self.fx.follow_remote = True
        self.db.create_invite(fixture.ACTOR, "demo", name, [fixture.REPO])
        self.session = self.db.create_session(name)
        self.fx.actor = name
        self.fx.fresh_checkout()
        self.root = self.fx.root
        self.plan = {**self.plan, "root": str(self.root), "github_user": name}
        self.state = self.root.parent / "private"
        self.state.mkdir()
        self.work = self.runner(name, app)

    def use_local_service(self):
        self.http = True
        kit = self.root.parent / "kit"
        (kit / "ux").mkdir(parents=True)
        (kit / "ux/SKILL.md").write_text("Reference for station search")
        (kit / "ux/rules.json").write_text(
            '[{"id":"station","instead":"Label the dashboard"}]'
        )
        server = create_http_server(
            "127.0.0.1",
            0,
            workspace_store=self.db,
            key_broker=KeyBroker(self.db),
            auth_token="",
            studio_kit_dir=kit,
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.enterContext(
            patch(
                "stack_service.bridge.ENDPOINT",
                f"http://127.0.0.1:{server.server_address[1]}/mcp",
            )
        )

        def fetch(path, credential):
            self.assertEqual(credential, "fixture-" + self.fx.actor)
            if "/issues/" in path:
                return True, {**self.issues, "title": "Use public stop names"}, ""
            self.assertTrue(path.endswith("?ref=" + (getattr(self, "expected_ref", None) or self.fx.git("rev-parse", "HEAD"))))
            return (
                True,
                {
                    "content": base64.b64encode(b"Current station handoff").decode(),
                    "encoding": "base64",
                },
                "",
            )

        self.enterContext(
            patch("stack_service.mcp_tools._fetch_github_api_json", fetch)
        )
        self.work = self.runner()

    def test_different_actors_continue_the_same_draft_on_fresh_machines(self):
        self.use_local_service()
        self.start()
        self.edit()
        self.work.finish("first")
        writer = fixture.ACTOR
        for actor, app in (("sam", "vibe"), ("maya", "codex")):
            self.next_writer(actor, app)
            for inspection in (True, False):
                self.start()
                prior = self.work.coord()["draft_handoff"]
                self.assertEqual(
                    (prior["writer"], prior["opened_by"]), (writer, fixture.ACTOR)
                )
                self.assertEqual(self.fx.git("rev-parse", "HEAD"), prior["draft_head"])
                self.work.pre_edit()
                if inspection:
                    self.assertIsNone(self.work.finish("read"))
                else:
                    with self.fx.source.open("a") as f:
                        f.write(f"// work by {actor}\n")
                    self.assertTrue(
                        self.work.finish("example-model").endswith("/pull/40")
                    )
            writer = actor
            self.assertEqual(1, len(self.fx.pulls))
            draft = self.fx.pulls[0]
            self.assertEqual(draft["user"]["login"], fixture.ACTOR)
            self.assertIn(f"{fixture.ACTOR}, owner", draft["body"])
            self.assertIn(f"{actor} using ", draft["body"])
            self.assertEqual(self.fx.comments[12][-1]["user"]["login"], actor)
            self.assertEqual(self.work.coord()["draft_handoff"]["writer"], actor)
        self.assertEqual(
            (self.fx.pushes, len(self.fx.comments[12]), len(self.fx.comments[5])),
            (3, 3, 3),
        )
        self.assertIn("1 of 2", self.fx.comments[5][-1]["body"])
        # The evolving card names the latest writer. The two commits from
        # each handoff retain that revision's account, role, app and model.
        history = self.fx.git("log", "--reverse", "--format=%B", f"{self.fx.start}..HEAD")
        credits = [line for line in history.splitlines() if line.startswith("Prepared by ")]
        expected = [
            f"Prepared by {fixture.ACTOR} (owner) using Codex, model first (self-reported).",
            "Prepared by sam (collaborator) using Vibe, model example-model (self-reported).",
            "Prepared by maya (collaborator) using Codex, model example-model (self-reported).",
        ]
        self.assertEqual(credits, [credit for credit in expected for _ in range(2)])
        self.assertNotIn("Private detail", history)
        self.assertNotIn("model read", history)
        self.assertNotIn(self.session["session_token"], history)

    def test_handoff_blocks_before_push_for_missing_or_edited_artifacts(self):
        self.start()
        self.edit()
        self.work.finish("first")
        self.next_writer("sam", "vibe")
        self.start()
        self.work.pre_edit()
        with self.fx.source.open("a") as f:
            f.write("// proposed follow-up\n")
        original = self.fx.git("rev-parse", "HEAD")
        for target, attr, change in (
            (self.fx, "reviews", [{"state": "APPROVED"}]),
            (self.fx, "pulls", []),
            (self.fx, "pulls", [{**self.fx.pulls[0], "user": {"login": "sam"}}]),
            (self.fx, "pulls", [{**self.fx.pulls[0], "draft": False}]),
            (self.fx, "comments", {12: [], 5: []}),
            (self.fx, "comments", {12: [{**self.fx.comments[12][0], "id": 99}], 5: []}),
        ):
            with (
                self.subTest(attr=attr),
                patch.object(target, attr, change, create=True),
                self.assertRaises(RuntimeError),
            ):
                self.work.finish("second")
            self.assertEqual(self.fx.git("rev-parse", "HEAD"), original)
            self.assertEqual(self.fx.pushes, 1)

    def test_second_turn_updates_one_review_and_preserves_a_human_edit(self):
        self.fx.follow_remote = True
        for i in (1, 2, 3):
            if i == 3:
                self.fx.pulls[0]["body"] += "\nHuman feedback"
            self.start()
            self.edit()
            with self.fx.source.open("a") as source:
                source.write(f"// update {i}\n")
            if i == 3:
                with self.assertRaisesRegex(RuntimeError, "different review"):
                    self.work.finish("fixture")
            else:
                self.work.finish("fixture")
        self.assertEqual((len(self.fx.pulls), self.fx.pushes), (1, 2))
        self.assertTrue(self.fx.pulls[0]["body"].endswith("Human feedback"))
        self.assertEqual(len(self.fx.comments[5]), 2)
        self.assertIn("1 of 2", self.fx.comments[5][-1]["body"])

    def test_no_changes_releases_without_review(self):
        self.start()
        self.work.pre_edit()
        self.work.finish("fixture")
        self.assertEqual("released", self.work.coord()["state"])
        self.assertFalse(self.fx.pushes)

    def test_checkpoint_replay_and_later_edit_do_not_repeat_a_decision(self):
        self.fx.follow_remote = True
        self.plan.update(checkpoints=True, decision_file="choice.md")
        self.plan["files"].append("choice.md")
        self.start()
        self.edit()
        event = {"hook_event_name": "PostToolUse", "tool_name": "Edit", "model": "fixture"}
        self.work.handle(event)
        self.assertEqual(self.fx.pushes, 0)
        (self.root / "choice.md").write_text("Normalize case before matching.")
        self.work.handle(event)
        self.work.handle(event)
        self.assertTrue(self.work.coord()["owned_by_me"])
        self.assertEqual((self.fx.pushes, len(self.sent)), (1, 1))
        self.work.pre_edit()
        with self.fx.source.open("a") as source:
            source.write("// no change to the decision\n")
        self.work.finish("fixture")
        self.assertEqual((self.fx.pushes, len(self.fx.pulls), len(self.sent)), (2, 1, 1))
        self.assertIn("1 of 2", self.fx.comments[5][-1]["body"])

    def test_unfinished_screen_cannot_be_checkpointed(self):
        self.plan.update(checkpoints=True, pictures=[["before.png", "after.png"]])
        self.plan["files"].extend(["screen.html", "before.png", "after.png"])
        self.start()
        self.edit()
        (self.root / "screen.html").write_text("<p>find</p>")
        self.work.finish("fixture", checkpoint=True)
        self.assertEqual(self.fx.pushes, 0)
        self.assertTrue(self.work.coord()["owned_by_me"])
        with self.assertRaisesRegex(ValueError, "fresh after"):
            self.work.finish("fixture")
        self.assertEqual(self.fx.pushes, 0)

    def test_unchanged_decision_is_never_rewritten(self):
        (self.root / "choice.md").write_text("Previous decision.")
        self.fx.git("add", "choice.md")
        self.fx.git("commit", "-m", "Existing approved decision")
        self.plan["files"].append("choice.md")
        self.plan["decision_file"] = "choice.md"
        self.start()
        self.edit()
        self.work.finish("fixture")
        self.assertEqual(1, len(self.fx.pulls))
        self.assertFalse(self.sent)

    def test_app_hooks_map_same_prompt_without_raw_transcript(self):
        for app in ("codex", "claude", "gemini", "vibe"):
            event = {
                "hook_event_name": {"gemini": "BeforeAgent", "vibe": "pre_agent"}.get(
                    app, "UserPromptSubmit"
                ),
                "prompt": "Draft a post for our readers about the new layout. Private 6982.",
            }
            self.assertEqual(review_hook.topics(event["prompt"]), "editorial layout")
            self.assertIn(
                review_hook.normalize_event(event, app)["hook_event_name"],
                {"UserPromptSubmit", "BeforeAgent"},
            )
        refusal = review_hook.format_reply(
            {"decision": "block", "reason": "wrong issue"}, "vibe"
        )
        self.assertEqual("deny", refusal["decision"])

    def test_second_app_cannot_overwrite_same_login(self):
        other = self.runner("one", "dsh")
        self.start()
        self.start(other)
        self.work.pre_edit()
        with self.assertRaises(PermissionError):
            other.pre_edit()
        self.edit()
        self.work.coord("release", 1)
        with self.assertRaises(PermissionError):
            self.work.finish("fixture")
        self.assertFalse(self.fx.pushes)

    def test_failed_check_blocks_all_git_writes(self):
        self.start()
        self.edit()
        self.fx.source.write_text("bad")
        with self.assertRaises(RuntimeError):
            self.work.finish("fixture")
        self.assertEqual(self.fx.start, self.fx.git("rev-parse", "HEAD"))
        self.assertFalse(self.fx.pushes)

    def test_no_unrelated_changes(self):
        self.start()
        self.edit()
        (self.root / "private").write_text("untouched")
        with self.assertRaises(ValueError):
            self.work.finish("fixture")
        self.assertFalse(self.fx.pushes)

    def test_modified_verifier_never_runs(self):
        self.start()
        self.edit()
        self.check.write_text("raise AssertionError")
        with self.assertRaises(ValueError):
            self.work.finish("fixture")

    def test_stale_screenshots_block(self):
        self.plan["files"].append("screen.html")
        self.start()
        self.edit()
        (self.root / "screen.html").write_text("<p>find</p>")
        with self.assertRaisesRegex(ValueError, "evidence"):
            self.work.finish("fixture")
        self.assertFalse(self.fx.pushes)

    def test_bad_scope_and_plan_change(self):
        self.plan["require"] = ["decisions"]
        self.sources["decisions"] = "denied"
        with self.assertRaises(RuntimeError):
            self.start()
        self.sources["decisions"] = "ok"
        self.start()
        self.plan["files"].append("private.txt")
        with self.assertRaises(PermissionError):
            self.work.pre_edit()

    def test_never_trust_repo_settings(self):
        (self.root / "review.json").write_text("[]")
        self.assertEqual({}, review_hook.run({"cwd": str(self.root)}, "codex"))
        for app in ["codex", "gemini", "claude"]:
            self.assertNotIn(str(self.root), json.dumps(review_hook.hooks(app)))
            self.assertNotIn("permission", json.dumps(review_hook.hooks(app)))
