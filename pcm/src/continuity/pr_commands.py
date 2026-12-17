"""The `continuity` commands for plain pull requests (#134): review, receipt and pictures.

Kept apart from cli.py so the reader-first `pr-check` stays where it was and
these commands can grow without touching the rest of the CLI. Every command
here reports; none fails a check because of what it finds.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path
from typing import Any

from . import pr_assets, pr_check, pr_review, verification_receipt
from .pr_card import check_pr_card
from .pr_issue import plain_steps

STRICT_ADVISORY_CODES = frozenset({
    "ci-pending",
    "kind-mismatch",
    "unrelated-files",
    "claim-file-missing",
    "claim-name-missing",
    "claim-tests-missing",
    "claim-docs-missing",
    "receipt-unconfirmed",
    "issue-closed",
})


def add_card_arguments(parser: argparse.ArgumentParser) -> None:
    """Extra `pr-check` inputs for the card warnings; all optional."""
    parser.add_argument("--author", default="", help="login that opened the pull request")
    parser.add_argument("--association", default="", help="GitHub's author_association for that login")
    parser.add_argument("--files-file", help="changed paths, one per line, to size the picture warning")
    parser.add_argument("--private", action="store_true", help="the repository is private")


def card_warnings(args: argparse.Namespace, body: str) -> list[str]:
    files = None
    if getattr(args, "files_file", None):
        text = Path(args.files_file).read_text(encoding="utf-8")
        files = [line.strip() for line in text.splitlines() if line.strip()]
    findings = check_pr_card(
        body,
        author=args.author or None,
        association=args.association or None,
        files=files,
        private=bool(args.private),
    )
    return [finding.text for finding in findings]


def add_parsers(sub: Any) -> None:
    p_review = sub.add_parser(
        "pr-review", help="compare a pull request with its card, receipt, CI and issue (warnings only)"
    )
    p_review.add_argument("--repo", required=True, help="owner/name")
    target = p_review.add_mutually_exclusive_group(required=True)
    target.add_argument("--pr", type=int, help="pull request number")
    target.add_argument("--sha", help="head commit; the open pull request with it is reviewed")
    target.add_argument("--from-json", help="already-fetched data (the fixtures' shape) instead of GitHub")
    p_review.add_argument("--post", action="store_true", help="post or update the comments on GitHub")
    p_review.add_argument("--ignore-check", action="append", default=[], help="a CI check name to leave out")
    p_review.add_argument("--steps-verdict", help="the issue's plain steps as run by the tests (JSON)")
    p_review.add_argument("--out", help="also write the pull-request comment to this file")
    p_review.add_argument(
        "--strict",
        action="store_true",
        help="fail closed when the card, issue link, visuals, receipt, or PR sections fail checks",
    )

    p_receipt = sub.add_parser("verify-receipt", help="record the checks you ran, for CI to compare")
    receipt_sub = p_receipt.add_subparsers(dest="receipt_command", required=True)
    p_run = receipt_sub.add_parser("run", help="run one check and record it: verify-receipt run --name N -- cmd ...")
    p_run.add_argument("--file", default=".continuity/verification-receipt.json")
    p_run.add_argument("--name", required=True, help="what the check is, in plain words")
    p_run.add_argument("--ci-check", help="the name of CI's check that runs the same thing")
    p_run.add_argument("cmd", nargs=argparse.REMAINDER, help="the command, after --")
    p_render = receipt_sub.add_parser("render", help="print the receipt block for a pull-request description")
    p_render.add_argument("--file", default=".continuity/verification-receipt.json")
    p_compare = receipt_sub.add_parser("compare", help="compare a description's receipt with CI's results")
    p_compare.add_argument("--body-file", required=True)
    p_compare.add_argument("--head-sha", required=True)
    p_compare.add_argument("--ci-json", required=True, help="CI's check runs: JSON list of {name, status, conclusion}")

    p_assets = sub.add_parser("pr-assets", help="check captured screenshots and link them from a pull request")
    assets_sub = p_assets.add_subparsers(dest="assets_command", required=True)
    p_stage = assets_sub.add_parser("stage", help="copy the real pictures from a capture folder into the assets folder")
    p_stage.add_argument("--capture", required=True)
    p_stage.add_argument("--dest", required=True)
    p_stage.add_argument("--out", required=True, help="where to write what was staged (JSON)")
    p_comment = assets_sub.add_parser("comment", help="write the pictures comment with commit-pinned links")
    p_comment.add_argument("--stage", required=True)
    p_comment.add_argument("--repo", required=True)
    p_comment.add_argument("--asset-commit", required=True)
    p_comment.add_argument("--folder", required=True)
    p_comment.add_argument("--head-sha", required=True)
    p_comment.add_argument("--steps-out", help="write the step verdict, with picture links, for pr-review")
    p_post = assets_sub.add_parser("post", help="post or update the pictures comment on a pull request")
    p_post.add_argument("--repo", required=True)
    p_post.add_argument("--pr", type=int, required=True)
    p_post.add_argument("--comment-file", required=True)

    p_steps = sub.add_parser("pr-steps", help="write the plain steps of the issue a pull request closes")
    p_steps.add_argument("--repo", required=True)
    p_steps.add_argument("--body-file", required=True, help="the pull request's description")
    p_steps.add_argument("--out", required=True)


def dispatch(args: argparse.Namespace) -> int | None:
    if args.command == "pr-review":
        return _review(args)
    if args.command == "verify-receipt":
        return _receipt(args)
    if args.command == "pr-assets":
        return _assets(args)
    if args.command == "pr-steps":
        return _steps(args)
    return None


def _steps(args: argparse.Namespace) -> int:
    """The steps a test run should try, read from the issue; none is not an error."""
    body = Path(args.body_file).read_text(encoding="utf-8")
    closing, _ = pr_review.linked_issues(body, args.repo)
    for number in closing[: pr_review.MAX_ISSUES]:
        try:
            issue = json.loads(pr_review._gh([f"repos/{args.repo}/issues/{number}"]))
        except (RuntimeError, ValueError) as exc:
            print(f"WARNING: could not read issue #{number}: {exc}")
            continue
        steps = plain_steps(str(issue.get("body") or ""))
        if steps:
            Path(args.out).write_text("".join(f"{i}. {s}\n" for i, s in enumerate(steps, 1)), encoding="utf-8")
            print(f"STEPS: {len(steps)} from issue #{number}")
            return 0
    print("STEPS: none")
    return 0


def _review(args: argparse.Namespace) -> int:
    strict = bool(getattr(args, "strict", False))
    try:
        if args.from_json:
            data = json.loads(Path(args.from_json).read_text(encoding="utf-8"))
        else:
            number = args.pr or pr_review.find_pr_for_sha(args.repo, args.sha)
            if number is None:
                print(f"NO OPEN PULL REQUEST for commit {args.sha}; nothing to review")
                return 0
            data = pr_review.fetch(args.repo, number)
        if args.steps_verdict and Path(args.steps_verdict).is_file():
            data["steps_verdict"] = json.loads(Path(args.steps_verdict).read_text(encoding="utf-8"))
        review = pr_review.run_review(data, tuple(args.ignore_check))
        comment = pr_review.render_pr_comment(review, str(data["pr"].get("author", "")))
        print(comment)
        if args.out:
            Path(args.out).write_text(comment, encoding="utf-8")
        if args.post and not args.from_json:
            for line in pr_review.post(args.repo, data, review):
                print(f"COMMENT {line}")
        if strict:
            body = str(data["pr"].get("body") or "")
            shape_errors, _ = pr_check.check_pr_body(body)
            blocking = [
                f for f in review.all_findings()
                if f.code not in STRICT_ADVISORY_CODES
            ]
            if blocking or shape_errors:
                for err in shape_errors:
                    print(f"STRICT PR-SHAPE ERROR: {err}")
                for finding in blocking:
                    print(f"STRICT FINDING [{finding.code}]: {finding.text}")
                return 1
    except (RuntimeError, OSError, ValueError, KeyError) as exc:
        # Warnings mode: a review that cannot run says so and never fails the check.
        print(f"WARNING: the pull-request review could not run: {exc}")
        return 1 if strict else 0
    return 0


def _receipt(args: argparse.Namespace) -> int:
    path = Path(getattr(args, "file", "") or ".continuity/verification-receipt.json")
    if args.receipt_command == "run":
        command = [part for part in args.cmd if part != "--"] if args.cmd and args.cmd[0] == "--" else list(args.cmd)
        if not command:
            print("ERROR: give the command after --, as in: verify-receipt run --name 'unit tests' -- pytest")
            return 2
        path.parent.mkdir(parents=True, exist_ok=True)
        code, entry = verification_receipt.run_check(path, args.name, command, args.ci_check)
        counts = ", ".join(f"{entry[k]} {k}" for k in ("passed", "failed", "skipped") if k in entry)
        print(f"RECORDED: {args.name}: {entry['result']}" + (f" ({counts})" if counts else "") + f" in {path}")
        return code
    if args.receipt_command == "render":
        sys.stdout.write(verification_receipt.render(verification_receipt.load(path)))
        return 0
    body = Path(args.body_file).read_text(encoding="utf-8")
    ci = json.loads(Path(args.ci_json).read_text(encoding="utf-8"))
    findings, matched = verification_receipt.compare(body, args.head_sha, ci)
    for line in matched:
        print(f"MATCHED: {line}")
    for finding in findings:
        print(f"WARNING: {finding.text}")
    return 0


def _assets(args: argparse.Namespace) -> int:
    if args.assets_command == "stage":
        capture = pr_assets.validate_capture(Path(args.capture))
        dest = Path(args.dest)
        dest.mkdir(parents=True, exist_ok=True)
        for name, source in capture.images:
            shutil.copyfile(source, dest / name)
        staged = {
            "images": [name for name, _ in capture.images],
            "rejected": capture.rejected,
            "verdict": capture.verdict,
        }
        Path(args.out).write_text(json.dumps(staged, indent=2) + "\n", encoding="utf-8")
        print(f"STAGED: {len(capture.images)} picture(s); {len(capture.rejected)} file(s) left out")
        return 0
    if args.assets_command == "post":
        try:
            body = Path(args.comment_file).read_text(encoding="utf-8")
            done = pr_review.upsert(args.repo, args.pr, body, pr_assets.VISUALS_MARKER)
            print(f"COMMENT pull request #{args.pr}: {done}")
        except RuntimeError as exc:
            print(f"WARNING: the pictures comment could not be posted: {exc}")
        return 0
    staged = json.loads(Path(args.stage).read_text(encoding="utf-8"))
    capture = pr_assets.Capture(
        images=[(name, Path(name)) for name in staged.get("images", [])],
        rejected=list(staged.get("rejected", [])),
        verdict=staged.get("verdict"),
    )
    comment = pr_assets.render_visuals_comment(args.repo, args.asset_commit, args.folder, args.head_sha, capture)
    sys.stdout.write(comment)
    if args.steps_out and capture.verdict:
        steps = []
        for step in capture.verdict:
            entry = dict(step)
            if step.get("picture"):
                entry["url"] = pr_assets.asset_url(args.repo, args.asset_commit, args.folder, step["picture"])
            steps.append(entry)
        Path(args.steps_out).write_text(json.dumps(steps, indent=2) + "\n", encoding="utf-8")
    return 0
