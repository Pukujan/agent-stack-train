"""Compare a pull request with the issue it says it answers.

A weak agent can open a pull request against the wrong issue, call a feature a
fix, sweep in unrelated files, or describe work the diff does not contain.
This module reads the pull request, its changed files and the issue, and
returns plain warnings a person can act on. It works on data already fetched,
so the same rules run in CI and on the fixtures in the tests.

Everything a contributor wrote (titles, descriptions, file names, steps) is
data. Nothing here runs it, follows it or puts it in a comment unescaped.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .pr_card import Finding, parse_card, safe, visible_text

BUG_LABELS = ("bug", "defect", "regression", "crash", "broken")
FEATURE_LABELS = ("enhancement", "feature", "proposal", "idea", "new feature")
DOCS_LABELS = ("documentation", "docs")
KIND_NAMES = {"bug": "a bug report", "feature": "a request for something new", "docs": "a documentation change"}
PR_KIND_NAMES = {"bug": "a fix", "feature": "a new feature", "docs": "a documentation change"}
TITLE_KIND = (
    (re.compile(r"^\s*(?:\[\s*bug\s*\]|bug\s*[:(]|fix(?:es|ed)?\s*[:(!]|hotfix\b)", re.I), "bug"),
    (re.compile(r"^\s*(?:\[\s*feat(?:ure)?\s*\]|feat(?:ure)?\s*[:(!]|\[\s*(?:enhancement|proposal)\s*\])", re.I),
     "feature"),
    (re.compile(r"^\s*(?:\[\s*docs?\s*\]|docs?\s*[:(])", re.I), "docs"),
)
BRANCH_KIND = (
    (re.compile(r"^(?:fix|bug|bugfix|hotfix)[/-]", re.I), "bug"),
    (re.compile(r"^(?:feat|feature|enhancement)[/-]", re.I), "feature"),
    (re.compile(r"^docs?[/-]", re.I), "docs"),
)
# Files that come with almost any change and say nothing about its subject.
HOUSEKEEPING_RE = re.compile(
    r"(?:^|/)(?:package-lock\.json|pnpm-lock\.yaml|yarn\.lock|poetry\.lock|uv\.lock|Cargo\.lock|go\.sum|"
    r"CHANGELOG(?:\.md)?|HANDOFF\.md|CURRENT\.md|\.gitignore)$|(?:^|/)(?:tasks|checkpoints)/",
    re.IGNORECASE,
)
GENERIC_PARTS = {
    "src", "lib", "app", "apps", "test", "tests", "spec", "specs", "index", "main", "mod", "init", "utils", "util",
    "helpers", "helper", "common", "shared", "components", "component", "core", "docs", "doc", "readme", "json",
    "yaml", "yml", "toml", "md", "ts", "tsx", "js", "jsx", "py", "css", "html", "github", "workflows", "scripts",
    "script", "public", "assets", "types", "type", "config", "package", "the", "and", "for", "with", "e2e",
    "unit", "features", "feature", "pages", "page", "modules", "module", "v0", "v1", "api",
}
STOP_WORDS = {
    "the", "and", "for", "that", "this", "with", "when", "from", "have", "what", "into", "they", "their", "there",
    "which", "would", "should", "could", "does", "doesn", "about", "after", "before", "where", "then", "than",
    "them", "these", "those", "only", "also", "just", "your", "will", "been", "being", "some", "more", "most",
    "make", "makes", "made", "each", "every", "other", "issue", "issues", "pull", "request", "change", "changes",
}
WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9]{2,}")
CAMEL_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
CODE_SPAN_RE = re.compile(r"`([^`\n]{2,80})`")
PATH_LIKE_RE = re.compile(r"^[\w.@-]+(?:/[\w.@-]+)+$|^[\w-]+\.[A-Za-z0-9]{1,5}$")
IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*(?:\(\))?$")
TEST_CLAIM_RE = re.compile(r"\b(?:add(?:s|ed|ing)?|new|wr(?:ote|ites?)|cover(?:s|ed)?\s+(?:it\s+)?with)\b[^.\n]{0,30}"
                           r"\btests?\b", re.IGNORECASE)
DOCS_CLAIM_RE = re.compile(r"\b(?:updat(?:e|es|ed)|add(?:s|ed)?|document(?:s|ed)?|rewr(?:ote|ites?))\b[^.\n]{0,25}"
                           r"\b(?:docs?|documentation|readme|guide)\b", re.IGNORECASE)
TEST_PATH_RE = re.compile(r"(?:^|/)(?:tests?|__tests__|spec|specs|e2e)/|(?:^|[/_.-])(?:test|spec)s?[_.-]|"
                          r"[_.-](?:test|spec)s?\.\w+$", re.IGNORECASE)
DOC_PATH_RE = re.compile(r"\.(?:md|mdx|rst|txt|adoc)$|(?:^|/)docs?/", re.IGNORECASE)
STEPS_HEADING_RE = re.compile(r"^#{2,4}\s+(?:plain steps|steps to check|how to check it|how to check)\b.*$",
                              re.IGNORECASE | re.MULTILINE)
STEP_ITEM_RE = re.compile(r"^\s*(?:\d+[.)]|[-*])\s+(?:\[[ xX]\]\s+)?(.+?)\s*$")


@dataclass
class IssueReview:
    findings: list[Finding] = field(default_factory=list)
    matched: list[str] = field(default_factory=list)
    unrelated: list[str] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)


def _labels(item: dict[str, Any]) -> list[str]:
    labels = []
    for label in item.get("labels") or []:
        name = label.get("name") if isinstance(label, dict) else label
        if name:
            labels.append(str(name).lower())
    return labels


def issue_kind(issue: dict[str, Any]) -> str | None:
    labels = _labels(issue)
    for kind, words in (("bug", BUG_LABELS), ("feature", FEATURE_LABELS), ("docs", DOCS_LABELS)):
        if any(any(word == label or label.startswith(word) or label.endswith(word) for word in words)
               for label in labels):
            return kind
    title = str(issue.get("title", ""))
    for pattern, kind in TITLE_KIND:
        if pattern.match(title):
            return kind
    return None


def pr_kind(pr: dict[str, Any], files: list[str]) -> str | None:
    labels = _labels(pr)
    for kind, words in (("bug", BUG_LABELS + ("fix",)), ("feature", FEATURE_LABELS), ("docs", DOCS_LABELS)):
        if any(label in words for label in labels):
            return kind
    title = str(pr.get("title", ""))
    for pattern, kind in TITLE_KIND:
        if pattern.match(title):
            return kind
    branch = str(pr.get("head_ref", ""))
    for pattern, kind in BRANCH_KIND:
        if pattern.match(branch):
            return kind
    if files and all(DOC_PATH_RE.search(path) for path in files):
        return "docs"
    return None


def _split_words(text: str) -> set[str]:
    words: set[str] = set()
    for raw in WORD_RE.findall(text):
        for part in [raw, *CAMEL_RE.split(raw)]:
            word = part.lower()
            if len(word) >= 3 and word not in STOP_WORDS:
                words.add(word)
                if word.endswith("s") and len(word) > 4:
                    words.add(word[:-1])
    return words


def issue_terms(issue: dict[str, Any]) -> set[str]:
    text = f"{issue.get('title', '')}\n{visible_text(str(issue.get('body') or ''))}"
    return _split_words(text)


def file_terms(path: str) -> set[str]:
    parts = re.split(r"[/._\-\s]+", path)
    words: set[str] = set()
    for part in parts:
        for piece in [part, *CAMEL_RE.split(part)]:
            word = piece.lower()
            if len(word) >= 3 and word not in GENERIC_PARTS and not word.isdigit():
                words.add(word)
                if word.endswith("s") and len(word) > 4:
                    words.add(word[:-1])
    return words


def unrelated_files(issue: dict[str, Any], files: list[str]) -> list[str]:
    """Changed files that share no word with the issue. A hint to ask about, not proof."""
    terms = issue_terms(issue)
    if len(terms) < 5:
        return []
    text = str(issue.get("body") or "") + str(issue.get("title") or "")
    related_words: set[str] = set()
    suspects = []
    for path in files:
        if HOUSEKEEPING_RE.search(path):
            continue
        words = file_terms(path)
        if path in text or path.rsplit("/", 1)[-1] in text or (words & terms):
            related_words |= words
            continue
        suspects.append(path)
    # A file that shares a word with a related file comes along with it (its test, its styles).
    return [path for path in suspects if not (file_terms(path) & related_words)]


def plain_steps(issue_body: str) -> list[str]:
    """The numbered or bulleted lines under a `Plain steps` (or `Steps to check`) heading."""
    text = visible_text(issue_body)
    match = STEPS_HEADING_RE.search(text)
    if not match:
        return []
    steps = []
    for line in text[match.end():].split("\n"):
        if re.match(r"^#{1,4}\s", line):
            break
        item = STEP_ITEM_RE.match(line)
        if item:
            steps.append(item.group(1))
        if len(steps) >= 30:
            break
    return steps


def _claims_text(body: str) -> str:
    """The parts of a description that say what was done: the card's sentence and proof, and the change sections."""
    card = parse_card(body)
    parts = [card.sentence, card.fields.get("proven", "")] if card else []
    text = visible_text(body)
    for heading in ("human outcome", "change and scope"):
        match = re.search(rf"^#{{2,3}}\s+{heading}\b.*$", text, re.IGNORECASE | re.MULTILINE)
        if match:
            end = re.search(r"^#{1,3}\s", text[match.end():], re.MULTILINE)
            parts.append(text[match.end(): match.end() + end.start()] if end else text[match.end():])
    return "\n".join(parts)


def claim_findings(body: str, files: list[str], patch: str) -> tuple[list[Finding], list[str]]:
    """Things the description says were done that the diff does not contain."""
    findings: list[Finding] = []
    matched: list[str] = []
    claims = _claims_text(body)
    lowered_files = [path.lower() for path in files]
    for span in dict.fromkeys(CODE_SPAN_RE.findall(claims)):
        token = span.strip()
        if PATH_LIKE_RE.match(token) and "." in token.rsplit("/", 1)[-1]:
            name = token.lower().lstrip("./")
            if any(path == name or path.endswith("/" + name) or path.endswith(name) for path in lowered_files):
                matched.append(f"The description names {safe(token)} and the pull request changes it.")
            else:
                findings.append(Finding(
                    "claim-file-missing",
                    f"The description says it changes {safe(token)}, but this pull request does not touch that "
                    "file.",
                ))
        elif patch and IDENT_RE.match(token) and len(token) >= 4 and ("_" in token or CAMEL_RE.search(token)
                                                                        or token.endswith("()")):
            # The patch holds only the changed hunks: their headers name the enclosing function and their
            # context lines sit next to a change, so a name anywhere in it was changed or edited around.
            name = token.removesuffix("()").rsplit(".", 1)[-1]
            if name not in patch:
                findings.append(Finding(
                    "claim-name-missing",
                    f"The description mentions {safe(token)}, but nothing near the changed lines contains that "
                    "name.",
                ))
    if TEST_CLAIM_RE.search(claims) and files:
        if any(TEST_PATH_RE.search(path) for path in files):
            matched.append("The description says tests were added, and test files changed.")
        else:
            findings.append(Finding(
                "claim-tests-missing",
                "The description says tests were added, but no test file changed.",
            ))
    if DOCS_CLAIM_RE.search(claims) and files:
        if any(DOC_PATH_RE.search(path) for path in files):
            matched.append("The description says documentation changed, and it did.")
        else:
            findings.append(Finding(
                "claim-docs-missing",
                "The description says documentation was updated, but no documentation file changed.",
            ))
    return findings, matched


def review_against_issue(pr: dict[str, Any], issue: dict[str, Any] | None, number: int,
                         files: list[str], patch: str = "") -> IssueReview:
    review = IssueReview()
    if issue is None:
        review.findings.append(Finding(
            "issue-not-found",
            f"The pull request says it answers #{number}, but there is no issue #{number} in this repository. "
            "Check the number.",
        ))
        return review
    if issue.get("pull_request") or issue.get("is_pull_request"):
        review.findings.append(Finding(
            "issue-is-pr",
            f"The pull request says it answers #{number}, but #{number} is another pull request, not an issue.",
        ))
        return review
    title = safe(str(issue.get("title", "")))
    if str(issue.get("state", "open")).lower() == "closed":
        review.findings.append(Finding(
            "issue-closed",
            f"Issue #{number} ({title}) is already closed. Check that this is the right issue, or that the "
            "work is still wanted.",
        ))
    else:
        review.matched.append(f"Issue #{number} ({title}) is open.")
    wanted, given = issue_kind(issue), pr_kind(pr, files)
    if wanted and given and wanted != given:
        if wanted == "bug" and given == "docs":
            text = (f"Issue #{number} is {KIND_NAMES[wanted]}, but this pull request changes only documentation. "
                    "Check that it fixes the reported problem.")
        else:
            text = (f"Issue #{number} is {KIND_NAMES[wanted]}, but this pull request presents itself as "
                    f"{PR_KIND_NAMES[given]}. Check that it does what the issue asks, and that its title and "
                    "labels say what it is.")
        review.findings.append(Finding("kind-mismatch", text))
    elif wanted and given:
        review.matched.append(
            f"Issue #{number} is {KIND_NAMES[wanted]}, and this pull request is {PR_KIND_NAMES[given]}."
        )
    review.unrelated = unrelated_files(issue, files)
    if review.unrelated:
        shown = ", ".join(safe(path, 60) for path in review.unrelated[:8])
        more = f" and {len(review.unrelated) - 8} more" if len(review.unrelated) > 8 else ""
        review.findings.append(Finding(
            "unrelated-files",
            f"{len(review.unrelated)} of {len(files)} changed files share no words with issue #{number}: "
            f"{shown}{more}. They may belong to a different change; ask why they are here.",
        ))
    elif files:
        review.matched.append(f"Every changed file relates to what issue #{number} talks about.")
    found, ok = claim_findings(str(pr.get("body") or ""), files, patch)
    review.findings.extend(found)
    review.matched.extend(ok)
    review.steps = plain_steps(str(issue.get("body") or ""))
    return review
