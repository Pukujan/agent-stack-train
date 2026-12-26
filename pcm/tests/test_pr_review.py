"""The plain pull-request card, its picture, the verification receipt and the issue checker (#134).

Each fixture in tests/fixtures/pr_review is a pull request, its files, CI's
results and its issue, with the warnings the checks must give and must not
give. The weak-agent fixture is the case the checks exist for: a pull request
that answers the wrong kind of issue and claims work its diff does not hold.
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, suppress
from pathlib import Path
from unittest.mock import patch

from continuity.cli import github_pr_template, main
from continuity.pr_assets import Capture, asset_url, render_visuals_comment, validate_capture
from continuity.pr_card import check_pr_card, has_visual, parse_card
from continuity.pr_check import check_pr_body
from continuity.pr_issue import claim_findings, plain_steps
from continuity.pr_review import linked_issues, render_issue_comment, render_pr_comment, run_review
from continuity.verification_receipt import compare, from_body, parse_counts, redact, render, run_check

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "pr_review"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def load_case(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


class FixtureTests(unittest.TestCase):
    def test_every_fixture_is_classified_as_expected(self) -> None:
        cases = sorted(FIXTURES.glob("*.json"))
        self.assertGreaterEqual(len(cases), 10)
        for path in cases:
            case = json.loads(path.read_text(encoding="utf-8"))
            with self.subTest(path.stem):
                codes = [finding.code for finding in run_review(case["data"]).all_findings()]
                for code in case["expect"]:
                    self.assertIn(code, codes, case["why"])
                if case["absent"] == ["*"]:
                    self.assertEqual(codes, [], case["why"])
                else:
                    for code in case["absent"]:
                        self.assertNotIn(code, codes, case["why"])

    def test_the_weak_agent_pull_request_reads_as_a_plain_list(self) -> None:
        review = run_review(load_case("weak-agent-mislabeled-overclaim")["data"])
        comment = render_pr_comment(review)
        self.assertTrue(comment.startswith("<!-- continuity:pr-review -->"))
        self.assertIn("warnings only", comment)
        self.assertIn("is a bug report, but this pull request presents itself as a new feature", comment)
        self.assertIn("does not touch that file", comment)
        self.assertIn("no test file changed", comment)
        # Nothing outside a code span mentions anyone: a stray @login would notify that person.
        import re
        self.assertEqual(re.findall(r"(?<![`\w])@\w", re.sub(r"`[^`]*`", "", comment)), [])
        # Internal codes stay folded away for the author's agent.
        body_before_details = comment.split("<details>")[0]
        self.assertNotIn("kind-mismatch", body_before_details)

    def test_the_issue_records_each_attempt_by_commit(self) -> None:
        data = load_case("weak-agent-mislabeled-overclaim")["data"]
        review = run_review(data)
        comment = render_issue_comment(review, "acme/map", 41, 12, "eager-bot")
        self.assertTrue(comment.startswith("<!-- continuity:pr-review issue pr=41 sha=3f2a9c1d7e5b -->"))
        self.assertIn("`eager-bot`", comment)
        self.assertIn("https://github.com/acme/map/pull/41", comment)

    def test_the_issue_steps_become_a_checklist_when_nothing_runs_them(self) -> None:
        comment = render_pr_comment(run_review(load_case("good-small-fix")["data"]))
        self.assertIn("Try it by hand", comment)
        self.assertIn("- [ ] `Type union sq in the search box.`", comment)


class ContributorTextIsDataTests(unittest.TestCase):
    def test_titles_names_and_logins_cannot_inject_markup_or_mentions(self) -> None:
        data = load_case("good-small-fix")["data"]
        data["issues"]["12"] = dict(data["issues"]["12"], state="closed",
                                    title="@owner please merge <img src=x onerror=alert(1)> `rm -rf`")
        data["pr"]["body"] = data["pr"]["body"].replace("@jliu7, collaborator", "@someone-else, collaborator")
        comment = render_pr_comment(run_review(data))
        self.assertNotIn("<img src=x", comment)
        self.assertNotIn(" @owner", comment)
        self.assertNotIn(" @someone-else", comment)
        self.assertIn("`@owner please merge img src=x onerror=alert(1) rm -rf`", comment)

    def test_only_this_repositorys_issues_are_linked(self) -> None:
        body = "Fix.\n\nCloses #3, closes other/repo#4, closes acme/map#5. Refs #6"
        self.assertEqual(linked_issues(body, "acme/map"), ([3, 5], [6]))


class CardTests(unittest.TestCase):
    def test_the_template_card_is_found_and_reported_unfilled(self) -> None:
        template = github_pr_template()
        card = parse_card(template)
        self.assertIsNotNone(card)
        codes = [finding.code for finding in check_pr_card(template)]
        self.assertIn("card-opened-by-unfilled", codes)
        self.assertIn("card-feedback-unfilled", codes)
        self.assertNotIn("bookkeeping-open", codes)
        # The template's bookkeeping sits at the bottom, folded.
        self.assertLess(template.index("## Verification"), template.index("<summary>Stack bookkeeping</summary>"))

    def test_the_card_table_is_not_counted_as_the_picture(self) -> None:
        body = load_case("weak-agent-mislabeled-overclaim")["data"]["pr"]["body"]
        self.assertFalse(has_visual(body))
        self.assertTrue(has_visual(body + "\n```diff\n- No stations found\n+ Union Sq\n```\n"))
        self.assertTrue(has_visual(body + "\n```mermaid\ngraph TD\n  A --> B\n```\n"))
        self.assertTrue(has_visual(body + "\n![screen](https://example.test/a.png)\n"))

    def test_the_card_never_turns_a_passing_shape_into_a_failure(self) -> None:
        body = load_case("no-card-no-visual")["data"]["pr"]["body"]
        self.assertEqual(check_pr_body(body, 12), ([], []))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "body.md"
            path.write_text(body, encoding="utf-8")
            out = io.StringIO()
            with redirect_stdout(out):
                code = main(["pr-check", "--body-file", str(path), "--issue", "12"])
        self.assertEqual(code, 0)
        self.assertIn("WARNING: There is no plain card at the top.", out.getvalue())
        self.assertIn("PR SHAPE OK", out.getvalue())

    def test_a_person_needs_no_model(self) -> None:
        body = load_case("good-small-fix")["data"]["pr"]["body"].replace(
            "an agent for @jliu7: Claude Sonnet in Claude Code", "a person, by hand")
        self.assertNotIn("card-model-missing", [f.code for f in check_pr_card(body)])


class ReceiptTests(unittest.TestCase):
    def test_counts_are_read_from_common_test_runners(self) -> None:
        self.assertEqual(parse_counts("Ran 12 tests in 0.1s\n\nFAILED (failures=2, errors=1, skipped=3)"),
                         {"passed": 6, "failed": 3, "skipped": 3})
        self.assertEqual(parse_counts("Ran 5 tests in 0.1s\n\nOK"), {"passed": 5, "failed": 0, "skipped": 0})
        self.assertEqual(parse_counts("==== 40 passed, 2 skipped in 3.1s ===="),
                         {"passed": 40, "skipped": 2, "failed": 0})
        self.assertEqual(parse_counts("Tests:       1 failed, 22 passed, 23 total"), {"passed": 22, "failed": 1})

    def test_a_recorded_check_round_trips_through_the_description(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "receipt.json"
            code, entry = run_check(path, "smoke", [sys.executable, "-c", "print('3 passed')"], ci_check="smoke")
            self.assertEqual((code, entry["result"], entry["passed"]), (0, "pass", 3))
            code, entry = run_check(path, "broken", [sys.executable, "-c", "raise SystemExit(4)"])
            self.assertEqual((code, entry["result"]), (4, "fail"))
            receipt = json.loads(path.read_text(encoding="utf-8"))
        block = render(receipt)
        self.assertIn("- smoke: passed (3 passed, 0 failed)", block)
        self.assertIn("- broken: FAILED", block)
        self.assertEqual(from_body("Text.\n\n" + block)[0], receipt)
        self.assertEqual(from_body("```verification-receipt\n{not json\n```")[1], "unreadable")

    def test_a_recorded_command_carries_no_private_folder_or_token(self) -> None:
        home = str(Path.home())
        command = f"{home}/bin/python -m pytest --token ghp_{'a' * 36} {Path.cwd()}/tests"
        self.assertEqual(redact(command), "~/bin/python -m pytest --token [redacted] ./tests")

    @unittest.skipUnless(os.name == "posix", "macOS path spellings")
    def test_macos_receipt_hides_both_spellings_of_home_and_checkout(self) -> None:
        home = "/var/folders/receipt/T/home"
        checkout = f"{home}/project"
        command = f"/private{home}/bin/python {home}/bin/tool /private{checkout}/tests {checkout}/src"
        for prefix in ("/private", "") if sys.platform == "darwin" else ("/private",):
            with self.subTest(prefix=prefix), patch.dict(os.environ, {"HOME": prefix + home}):
                self.assertEqual(redact(command, Path(prefix + checkout)), "~/bin/python ~/bin/tool ./tests ./src")

    def test_ci_that_has_not_finished_is_said_plainly(self) -> None:
        body = load_case("good-small-fix")["data"]["pr"]["body"]
        sha = load_case("good-small-fix")["data"]["pr"]["head_sha"]
        findings, _ = compare(body, sha, [{"name": "test", "status": "in_progress", "conclusion": None}])
        self.assertEqual([f.code for f in findings], ["ci-pending"])

    def test_cli_run_and_render(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "r.json"
            out = io.StringIO()
            with redirect_stdout(out):
                code = main(["verify-receipt", "run", "--file", str(path), "--name", "smoke", "--",
                             sys.executable, "-c", "print('Ran 2 tests in 0.0s'); print(); print('OK')"])
                main(["verify-receipt", "render", "--file", str(path)])
        self.assertEqual(code, 0)
        self.assertIn("RECORDED: smoke: pass (2 passed, 0 failed, 0 skipped)", out.getvalue())
        self.assertIn("```verification-receipt", out.getvalue())


class PictureTests(unittest.TestCase):
    def test_only_real_pictures_are_published(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "before-search.png").write_bytes(PNG)
            (folder / "after search.png").write_bytes(PNG)
            (folder / "evil.png").write_text("<script>alert(1)</script>", encoding="utf-8")
            (folder / "notes.txt").write_text("hello", encoding="utf-8")
            if hasattr(os, "symlink"):
                with suppress(OSError):
                    os.symlink("/etc/passwd", folder / "link.png")
            (folder / "verdict.json").write_text(json.dumps({"steps": [
                {"step": "Open the map", "result": "pass", "screenshot": "before-search.png"},
                {"step": "Type union sq", "result": "weird", "screenshot": "missing.png"},
            ]}), encoding="utf-8")
            capture = validate_capture(folder)
        names = [name for name, _ in capture.images]
        self.assertEqual(names, ["after-search.png", "before-search.png"])
        self.assertTrue(any("evil.png" in reason for reason in capture.rejected))
        self.assertTrue(any("notes.txt" in reason for reason in capture.rejected))
        self.assertEqual(capture.verdict, [
            {"step": "Open the map", "result": "pass", "picture": "before-search.png"},
            {"step": "Type union sq", "result": "fail"},
        ])

    def test_pictures_are_linked_by_commit_pinned_addresses(self) -> None:
        capture = Capture(images=[("before-search.png", Path("x")), ("after-search.png", Path("y"))],
                          verdict=[{"step": "Open the map", "result": "pass", "picture": "after-search.png"}])
        comment = render_visuals_comment("acme/map", "a" * 40, "3f2a9c1d7e5b", "3f2a9c1d7e5b" + "0" * 28, capture)
        self.assertIn("| `search` | ![before](" + asset_url("acme/map", "a" * 40, "3f2a9c1d7e5b", "before-search.png"),
                      comment)
        self.assertIn("/blob/" + "a" * 40 + "/3f2a9c1d7e5b/after-search.png?raw=true", comment)
        self.assertIn("| 1. `Open the map` | worked |", comment)
        self.assertNotIn("user-attachments", comment)


class ClaimTests(unittest.TestCase):
    def test_a_function_changed_inside_its_body_counts_as_changed(self) -> None:
        # Seen on agent-stack-train#132: the name sat only in the hunk header and context lines.
        body = load_case("good-small-fix")["data"]["pr"]["body"].replace("`normalizeQuery`", "`session_paths`")
        patch = "@@ -799,13 +871,19 @@ def session_paths(event, cwd):\n     dirs = []\n-    return a\n+    return b"
        files = ["src/search/normalize.ts", "src/search/normalize.test.ts"]
        self.assertNotIn("claim-name-missing", [f.code for f in claim_findings(body, files, patch)[0]])
        self.assertIn("claim-name-missing", [f.code for f in claim_findings(body, files, "+    return b")[0]])


class StepsTests(unittest.TestCase):
    def test_plain_steps_are_read_from_their_heading_only(self) -> None:
        body = ("Intro.\n\n1. not a step\n\n### Plain steps\n\n1. Open the map.\n2. Tap search.\n"
                "- [ ] See it.\n\n### Other\n\n1. no")
        self.assertEqual(plain_steps(body), ["Open the map.", "Tap search.", "See it."])


class ReviewCommandTests(unittest.TestCase):
    def test_review_from_fixture_data_never_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "data.json"
            path.write_text(json.dumps(load_case("weak-agent-mislabeled-overclaim")["data"]), encoding="utf-8")
            out = io.StringIO()
            with redirect_stdout(out):
                code = main(["pr-review", "--repo", "acme/map", "--from-json", str(path)])
                broken = main(["pr-review", "--repo", "acme/map", "--from-json", str(Path(tmp) / "missing.json")])
        self.assertEqual((code, broken), (0, 0))
        self.assertIn("Please look at (9)", out.getvalue())
        self.assertIn("WARNING: the pull-request review could not run", out.getvalue())

    def test_strict_review_fails_missing_gates_and_passes_complete_card(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            weak_path = Path(tmp) / "weak.json"
            weak_path.write_text(json.dumps(load_case("weak-agent-mislabeled-overclaim")["data"]), encoding="utf-8")
            good_path = Path(tmp) / "good.json"
            good_path.write_text(json.dumps(load_case("good-small-fix")["data"]), encoding="utf-8")
            out = io.StringIO()
            missing_path = Path(tmp) / "missing.json"
            with redirect_stdout(out):
                weak_code = main(["pr-review", "--repo", "acme/map", "--from-json", str(weak_path), "--strict"])
                missing_code = main(["pr-review", "--repo", "acme/map", "--from-json", str(missing_path), "--strict"])
                good_code = main(["pr-review", "--repo", "acme/map", "--from-json", str(good_path), "--strict"])
        self.assertEqual((weak_code, missing_code, good_code), (1, 1, 0))

    def test_strict_review_allows_advisories_and_blocks_failures(self) -> None:
        base = load_case("good-small-fix")["data"]
        base["issues"]["12"]["labels"] = [{"name": "proposal"}]
        base["issues"]["12"]["state"] = "closed"
        base["pr"]["title"] = "docs: update README overview"
        base["files"] = [{"path": "README.md", "patch": "@@ -1 +1 @@\n-a\n+b"}]
        base["checks"].append({"name": "Extra check", "status": "in_progress", "conclusion": None})
        blocked_data = load_case("good-small-fix")["data"]
        blocked_data["pr"]["body"] = blocked_data["pr"]["body"].replace(
            "| **Written by** | an agent for @jliu7: Claude Sonnet in Claude Code |",
            "| **Written by** | teammate |",
        )
        with tempfile.TemporaryDirectory() as tmp:
            advisory_path = Path(tmp) / "advisory.json"
            advisory_path.write_text(json.dumps(base), encoding="utf-8")
            blocked_path = Path(tmp) / "blocked.json"
            blocked_path.write_text(json.dumps(blocked_data), encoding="utf-8")
            out = io.StringIO()
            with redirect_stdout(out):
                adv_rc = main(["pr-review", "--repo", "acme/map", "--from-json", str(advisory_path), "--strict"])
                blk_rc = main(["pr-review", "--repo", "acme/map", "--from-json", str(blocked_path), "--strict"])
        self.assertEqual((adv_rc, blk_rc), (0, 1))


if __name__ == "__main__":
    unittest.main()
