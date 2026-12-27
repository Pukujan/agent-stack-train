"""Review a pull request the way a careful person would before reading the code.

It reads the pull request, its changed files, the issue it answers and CI's own
results for the head commit, runs the card, receipt and issue checks, and
writes one comment in plain words. The comment goes on the pull request
(updated in place) and on each issue the pull request closes (one comment per
commit, so the issue keeps a record of every attempt).

Warnings only: the command exits 0 whatever it finds. It never runs code from
the pull request; it reads text and metadata through the GitHub API.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from typing import Any

from . import verification_receipt
from .pr_card import Finding, check_pr_card
from .pr_check import CLOSING_RE, COMMENT_RE, REFS_RE
from .pr_issue import IssueReview, review_against_issue, safe

PR_MARKER = "<!-- continuity:pr-review -->"
ISSUE_MARKER = "<!-- continuity:pr-review issue pr={pr} sha={sha} -->"
ISSUE_MARKER_RE = re.compile(r"<!-- continuity:pr-review issue pr=(\d+) sha=([0-9a-f]+) -->")
MAX_ISSUES = 3
MAX_PATCH = 400_000


@dataclass
class Review:
    head_sha: str
    issues: dict[int, IssueReview] = field(default_factory=dict)
    closing: list[int] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    matched: list[str] = field(default_factory=list)
    steps_verdict: list[dict[str, Any]] | None = None

    def all_findings(self) -> list[Finding]:
        found = list(self.findings)
        for review in self.issues.values():
            found.extend(review.findings)
        return found


def _paths(files: list[Any]) -> list[str]:
    return [str(f.get("path") or f.get("filename")) if isinstance(f, dict) else str(f) for f in files]


def _patch(files: list[Any]) -> str:
    return "\n".join(str(f.get("patch") or "") for f in files if isinstance(f, dict))[:MAX_PATCH]


def linked_issues(body: str, repo: str) -> tuple[list[int], list[int]]:
    """(issues the body closes, issues it only refers to), in this repository only."""
    visible = COMMENT_RE.sub("", body or "")
    own = repo.lower()

    def numbers(pattern: re.Pattern[str]) -> list[int]:
        found = []
        for match in pattern.finditer(visible):
            prefix = match.group(0).split("#", 1)[0].split()[-1].lower()
            if "/" in prefix and prefix.rstrip(":") != own:
                continue
            number = int(match.group("number"))
            if number not in found:
                found.append(number)
        return found

    closing = numbers(CLOSING_RE)
    refs = [n for n in numbers(REFS_RE) if n not in closing]
    return closing, refs


def run_review(data: dict[str, Any], ignore_checks: tuple[str, ...] = ()) -> Review:
    """Every check on already-fetched data. The fixtures in the tests use the same shape."""
    pr = data["pr"]
    body = str(pr.get("body") or "")
    files = data.get("files") or []
    paths = _paths(files)
    review = Review(head_sha=str(pr.get("head_sha", "")))
    review.findings.extend(check_pr_card(
        body,
        author=pr.get("author"),
        association=pr.get("author_association"),
        files=paths,
        private=bool(data.get("private")),
    ))
    found, matched = verification_receipt.compare(body, review.head_sha, data.get("checks") or [], ignore_checks)
    review.findings.extend(found)
    review.matched.extend(matched)
    closing, refs = linked_issues(body, str(data.get("repo", "")))
    review.closing = closing[:MAX_ISSUES]
    issues = data.get("issues") or {}
    for number in (closing or refs)[:MAX_ISSUES]:
        issue = issues.get(str(number), issues.get(number)) if isinstance(issues, dict) else None
        review.issues[number] = review_against_issue(pr, issue, number, paths, _patch(files))
    if not closing and not refs:
        review.findings.append(Finding(
            "no-issue",
            "The pull request does not say which issue it answers, so nothing could be compared with what was "
            "asked. Add `Closes #N` (or `Refs #N` for partial work).",
        ))
    verdict = data.get("steps_verdict")
    if isinstance(verdict, list):
        review.steps_verdict = verdict
        failed = [step for step in verdict if str(step.get("result", "")).lower() != "pass"]
        if failed:
            review.findings.append(Finding(
                "steps-failed",
                f"{len(failed)} of the issue's {len(verdict)} plain steps did not work when the checks ran them.",
            ))
        else:
            review.matched.append(f"All {len(verdict)} of the issue's plain steps worked when the checks ran them.")
    return review


def _steps_section(review: Review) -> list[str]:
    lines: list[str] = []
    if review.steps_verdict:
        lines += ["", "### The issue's steps, run against this change", "",
                  "| Step | Result | Screen |", "| --- | --- | --- |"]
        for i, step in enumerate(review.steps_verdict, 1):
            result = "worked" if str(step.get("result", "")).lower() == "pass" else "**did not work**"
            note = f" {safe(step['note'], 80)}" if step.get("note") else ""
            shot = f"![step {i}]({step['url']})" if str(step.get("url", "")).startswith("https://") else ""
            lines.append(f"| {i}. {safe(step.get('step', ''), 90)} | {result}{note} | {shot} |")
        return lines
    for number, issue in review.issues.items():
        if issue.steps:
            lines += ["", f"### Try it by hand: the plain steps from issue #{number}", "",
                      "Nothing in this repository runs these steps yet, so a person needs to try them:", ""]
            lines += [f"- [ ] {safe(step, 120)}" for step in issue.steps]
    return lines


def render_pr_comment(review: Review, author: str = "") -> str:
    found = review.all_findings()
    look = [f for f in found if f.code != "ci-pending"]
    pending = [f for f in found if f.code == "ci-pending"]
    against = ", ".join(f"#{n}" for n in review.issues) or "no issue"
    lines = [
        PR_MARKER,
        "## What the checks found on this pull request",
        "",
        (f"Checked commit `{review.head_sha[:7]}` against {against}. These are warnings only: nothing here "
         "blocks merging, and a person still decides."),
        "",
    ]
    if pending:
        lines += ["### Checks are still pending", ""]
    if look:
        lines += [f"### Please look at ({len(look)})", ""]
        lines += [f"{i}. {f.text}" for i, f in enumerate(look, 1)]
    elif not pending:
        lines += ["### Nothing to flag"]
    matched = list(review.matched)
    for issue in review.issues.values():
        matched.extend(issue.matched)
    if matched:
        lines += ["", "### What lined up", ""] + [f"- {m}" for m in matched]
    lines += _steps_section(review)
    for f in pending:
        lines += ["", f"_{f.text}_"]
    codes = ", ".join(f"`{f.code}`" for f in found) or "none"
    lines += [
        "",
        "<details>",
        "<summary>For the author's agent</summary>",
        "",
        (f"Warning codes: {codes}. The rules are in the stack's `continuity pr-review` "
         "(Pukujan/agent-stack-train, `pcm/src/continuity/`). Fix what applies, push, and this comment updates."),
        "",
        "</details>",
    ]
    return "\n".join(lines) + "\n"


def render_issue_comment(review: Review, repo: str, pr_number: int, issue_number: int, author: str) -> str:
    issue = review.issues.get(issue_number, IssueReview())
    found = review.all_findings()
    look = [f for f in found if f.code != "ci-pending"]
    about_issue = issue.findings
    pending = len(look) != len(found)
    verdict = "Checks are still pending." if pending else ""
    if look:
        verdict += f" The checks found {len(look)} thing{'s' if len(look) != 1 else ''} to look at (warnings only)."
    elif not pending:
        verdict = "The checks found nothing to flag (warnings only)."
    lines = [
        ISSUE_MARKER.format(pr=pr_number, sha=review.head_sha[:12]),
        (f"**An attempt at this issue:** pull request #{pr_number} by {safe(author, 40)}, commit "
         f"`{review.head_sha[:7]}`. {verdict.strip()}"),
    ]
    if about_issue:
        lines += ["", "About this issue:", ""] + [f"- {f.text}" for f in about_issue]
    if review.steps_verdict:
        passed = sum(1 for s in review.steps_verdict if str(s.get("result", "")).lower() == "pass")
        lines += ["", f"Plain steps: {passed} of {len(review.steps_verdict)} worked."]
    lines += ["", f"Details: https://github.com/{repo}/pull/{pr_number}"]
    return "\n".join(lines) + "\n"


# --- GitHub I/O -----------------------------------------------------------------


def _gh(args: list[str], payload: dict[str, Any] | None = None) -> str:
    proc = subprocess.run(["gh", "api", *args] + (["--input", "-"] if payload is not None else []),
                          input=json.dumps(payload) if payload is not None else None,
                          capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"gh api {' '.join(args[:2])} failed: {proc.stderr.strip()[:300]}")
    return proc.stdout


def _gh_lines(args: list[str]) -> list[dict[str, Any]]:
    return [json.loads(line) for line in _gh(args).splitlines() if line.strip()]


def find_pr_for_sha(repo: str, sha: str) -> int | None:
    for pr in _gh_lines([f"repos/{repo}/commits/{sha}/pulls", "--jq", ".[] | {number, state}"]):
        if pr.get("state") == "open":
            return int(pr["number"])
    found = _gh_lines(["-X", "GET", "search/issues", "-f", f"q=repo:{repo} is:pr is:open {sha}",
                       "--jq", ".items[] | {number}"])
    return int(found[0]["number"]) if found else None


def fetch(repo: str, number: int) -> dict[str, Any]:
    raw = json.loads(_gh([f"repos/{repo}/pulls/{number}"]))
    pr = {
        "number": number,
        "title": raw.get("title", ""),
        "body": raw.get("body") or "",
        "author": (raw.get("user") or {}).get("login", ""),
        "author_association": raw.get("author_association", ""),
        "head_sha": (raw.get("head") or {}).get("sha", ""),
        "head_ref": (raw.get("head") or {}).get("ref", ""),
        "labels": [label.get("name") for label in raw.get("labels") or []],
    }
    files = _gh_lines(["--paginate", f"repos/{repo}/pulls/{number}/files",
                       "--jq", ".[] | {path: .filename, patch: (.patch // \"\")}"])
    checks = _gh_lines(["--paginate", f"repos/{repo}/commits/{pr['head_sha']}/check-runs",
                        "--jq", ".check_runs[] | {name, status, conclusion}"])
    private = json.loads(_gh([f"repos/{repo}", "--jq", "{private}"])).get("private", False)
    closing, refs = linked_issues(pr["body"], repo)
    issues: dict[str, Any] = {}
    for issue_number in (closing or refs)[:MAX_ISSUES]:
        try:
            issues[str(issue_number)] = json.loads(_gh([f"repos/{repo}/issues/{issue_number}"]))
        except RuntimeError:
            issues[str(issue_number)] = None
    return {"repo": repo, "private": private, "pr": pr, "files": files, "checks": checks, "issues": issues}


def _bot_comments(repo: str, number: int) -> list[dict[str, Any]]:
    comments = _gh_lines(["--paginate", f"repos/{repo}/issues/{number}/comments",
                          "--jq", ".[] | {id, body, login: .user.login, type: .user.type}"])
    return [c for c in comments if c.get("type") == "Bot" or str(c.get("login", "")).endswith("[bot]")]


def upsert(repo: str, number: int, body: str, marker: str) -> str:
    """Update this bot's comment that starts with `marker`, or post a new one."""
    for comment in _bot_comments(repo, number):
        if str(comment.get("body", "")).startswith(marker):
            _gh(["-X", "PATCH", f"repos/{repo}/issues/comments/{comment['id']}"], {"body": body})
            return "updated"
    _gh(["-X", "POST", f"repos/{repo}/issues/{number}/comments"], {"body": body})
    return "posted"


def post(repo: str, data: dict[str, Any], review: Review) -> list[str]:
    pr = data["pr"]
    number = int(pr["number"])
    comment = render_pr_comment(review, str(pr.get("author", "")))
    done = [f"pull request #{number}: {upsert(repo, number, comment, PR_MARKER)}"]
    for issue_number in review.closing:
        issue = (data.get("issues") or {}).get(str(issue_number))
        if not issue or issue.get("pull_request"):
            continue
        body = render_issue_comment(review, repo, number, issue_number, str(pr.get("author", "")))
        marker = ISSUE_MARKER.format(pr=number, sha=review.head_sha[:12])
        done.append(f"issue #{issue_number}: {upsert(repo, issue_number, body, marker)}")
    return done
