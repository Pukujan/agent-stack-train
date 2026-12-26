"""Select a single assigned GitHub leaf without sending the user's prompt."""

import json
import os
import re
from pathlib import Path

from .delivery import checked
from .workspace_store import ValidationError, normalize_handle, normalize_repo


_PAGES = 5
_FIELDS = (
    "{id,number,state,repository_url,pull_request,sub_issues_summary,parent_issue_url,"
    "assignees:(if .assignees then .assignees|map({login}) else null end)}"
)


def issue_reference(prompt: str) -> int | None:
    """Ignore design examples and explicit CSS colors, never guess a task from a URL."""
    if not isinstance(prompt, str) or re.search(
        r"(?i)\bgithub\.com/|/(?:issues?|pulls?)/\d|\b[\w.-]+/[\w.-]+\s*(?:(?:issue|pr)\s+)?#|\b(?:issue|pr)\s+\d",
        prompt,
    ):
        raise ValueError("Use one local issue reference")
    # Do not interpret URL fragments as local issues. No link is ever followed.
    if re.search(r"(?i)(?:\w+://|www\.)\S*#", prompt):
        raise ValueError("Ambiguous issue fragment")
    prompt = re.sub(
        r"(?i)\b(?:colou?r|accent|background|fill|stroke|hex)\s*(?:to\s+|:\s*|=\s*)?"
        r"#(?:[0-9a-f]{3,4}|[0-9a-f]{6}|[0-9a-f]{8})(?!\w)", " ", prompt
    )
    if "#" not in prompt:
        return None
    match = re.search(r"(?:^|[\s(])#([1-9][0-9]{0,8})(?=[).,!?:;]*(?:\s|$))", prompt)
    if not match or prompt.count("#") != 1:
        raise ValueError("Expected a single local issue reference")
    return int(match[1])


def select_assignment(root: Path, repo: str, actor: str, prompt: str, *, allow_unassigned: bool = False) -> int:
    """Require an authenticated, unambiguous assignment and recheck its live parent."""
    from .review_plan import _count, _issue, _review_project

    wanted = issue_reference(prompt)
    if type(allow_unassigned) is not bool:
        raise ValueError("An explicit assignment policy is required")
    try:
        repo, actor = normalize_repo(repo), normalize_handle(actor)
    except ValidationError:
        raise ValueError("Invalid project or account") from None
    if (os.environ.get("GH_HOST", "github.com") != "github.com"
            or checked(root, "gh", "api", "user", "--jq", ".login").lower() != actor):
        raise PermissionError("The GitHub account differs from enrollment")

    def read(suffix: str, fields: str):
        return json.loads(checked(root, "gh", "api", f"repos/{repo}{suffix}", "--jq", fields))

    _review_project(read, repo)

    def eligible(row, *, unassigned: bool):
        if not isinstance(row, dict):
            raise ValueError("Missing GitHub issue")
        if row.get("pull_request") is not None:
            return None
        number = _issue(row, repo)
        assignees = row.get("assignees")
        if "parent_issue_url" not in row or not isinstance(assignees, list) or not all(
            isinstance(user, dict) and isinstance(user.get("login"), str) and user["login"] for user in assignees
        ):
            raise ValueError("Missing assignment information")
        matches = not assignees if unassigned else any(user["login"].lower() == actor for user in assignees)
        if (row["state"] != "open" or not matches
                or _count(row) or row.get("parent_issue_url") is None):
            return None
        link = re.fullmatch(rf"https://api\.github\.com/repos/{re.escape(repo)}/issues/([1-9][0-9]*)",
                            str(row["parent_issue_url"]).lower())
        if not link or int(link[1]) == number or number > 999_999_999:
            raise ValueError("Expected a local native parent")
        return number, row["id"], int(link[1])

    def collect(unassigned: bool):
        assignee = "none" if unassigned else actor
        candidates, seen = [], set()
        for page in range(1, _PAGES + 1):
            rows = read(f"/issues?state=open&assignee={assignee}&sort=created&direction=asc&per_page=100&page={page}",
                        f"map({_FIELDS})")
            if not isinstance(rows, list) or len(rows) > 100:
                raise ValueError("Invalid GitHub issue page")
            for row in rows:
                candidate = eligible(row, unassigned=unassigned)
                if type(row.get("number")) is not int or row["number"] <= 0 or row["number"] in seen:
                    raise ValueError("Assignments changed during pagination")
                seen.add(row["number"])
                if candidate:
                    candidates.append(candidate)
            if len(rows) < 100:
                return candidates
        raise ValueError("The assignment list is incomplete")

    candidates = collect(False)
    unassigned = allow_unassigned and not candidates
    if unassigned:
        candidates = collect(True)
    elif wanted is not None:
        candidates = [item for item in candidates if item[0] == wanted]
    if len(candidates) != 1 or wanted is not None and candidates[0][0] != wanted:
        raise ValueError("Expected exactly one eligible assignment")
    number, _, parent_number = candidates[0]
    if eligible(read(f"/issues/{number}", _FIELDS), unassigned=unassigned) != candidates[0]:
        raise ValueError("The assignment changed")
    parent = read(f"/issues/{number}/parent", "{id,number,state,repository_url,pull_request,sub_issues_summary}")
    if _issue(parent, repo) != parent_number or parent["state"] != "open" or not _count(parent):
        raise ValueError("Expected an open native parent")
    return number


def verify_assignment(root: Path, repo: str, actor: str, number: int, *, allow_unassigned: bool = False) -> int:
    """Reapply the complete selection policy to the branch issue before editing."""
    if type(number) is not int or not 1 <= number <= 999_999_999:
        raise ValueError("Expected a local issue number")
    return select_assignment(root, repo, actor, f"#{number}", allow_unassigned=allow_unassigned)
