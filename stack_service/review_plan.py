"""Resolve a local review enrollment with read-only GitHub project and issue data."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from pathlib import Path
from urllib.parse import quote

from .bridge import project
from .delivery import checked
from .key_broker import scrub_secret_variants
from .workspace_store import normalize_handle, normalize_org_id, normalize_repo


_TEXT = {"check", "evidence", "before", "assumption", "question", "unchanged"}
_REQUIRED = _TEXT | {
    "root", "apps", "repo", "org", "github_user", "branch_prefixes",
    "files", "verifier", "verifier_sha256",
}
_OPTIONAL = {"pictures", "decision_file", "require", "auto_start", "portable_scope", "checkpoints"}
_BINDINGS = {"repo", "org", "verifier_sha256"}
_TEMPLATE_PATH = ".github/acs-review.json"
_SCOPE_PATH = ".github/acs-enrollment.json"
_SCOPE_REQUIRED = _BINDINGS | {"branch_prefixes", "files", "auto_start"}
_SCOPE_OPTIONAL = {"require", "pictures", "decision_file", "checkpoints"}
_ISSUE_FIELDS = "{id,number,repository_url,state,pull_request,sub_issues_summary}"


def _strings(values) -> bool:
    return (isinstance(values, list) and bool(values)
            and all(isinstance(x, str) and x for x in values) and len(set(values)) == len(values))


def _review_text(data: dict, *, portable: bool = False) -> dict:
    for field in _TEXT:
        text = data[field]
        if (not isinstance(text, str) or not text.strip() or len(text) > 500
                or re.search(r"[\x00-\x1f|<>@#]|!\[", text) or scrub_secret_variants(text) != text):
            raise ValueError("Expected plain review text")
        if portable and (not re.fullmatch(r"[^\W_](?:[^\W_]|[ .,?!'’“”()-])*", text)
                         or re.search(r"\.[^\W\d_]{2,}\b", text)):
            raise ValueError("Expected plain project wording without links or markup")
    return {key: data[key] for key in _TEXT}


def _policy(p: dict, root: Path, app: str) -> None:
    if "checkpoints" in p and p["checkpoints"] is not True:
        raise ValueError("Checkpoints require explicit approval")
    if "auto_start" in p and p["auto_start"] not in ("assigned", "single-open"):
        raise ValueError("Expected an explicit assignment policy")
    portable = p.get("portable_template") is True
    if "portable_scope" in p and (
        not portable or p["portable_scope"] is not True or "auto_start" not in p
    ):
        raise ValueError("Portable scope requires protected wording and automatic assignment")
    required = (_REQUIRED - _TEXT) | {"portable_template"} if portable else _REQUIRED
    if not required <= p.keys() or p.keys() - required - _OPTIONAL:
        raise ValueError("Expected a complete project review template")
    if (not root.is_absolute() or root != root.resolve() or str(root) != p["root"]
            or not (root / ".git").exists() or (root / ".git").is_symlink()
            or not _strings(p["apps"]) or app not in p["apps"]
            or app not in {"codex", "claude", "gemini", "dsh", "vibe", "antigravity"}
            or normalize_repo(p["repo"]) != p["repo"]
            or normalize_org_id(p["org"]) != p["org"]
            or normalize_handle(p["github_user"]) != p["github_user"]
            or os.environ.get("GH_HOST", "github.com") != "github.com"):
        raise PermissionError("Unenrolled checkout, project, account or app")
    if not _strings(p["branch_prefixes"]) or any(
        not re.fullmatch(r"[a-zA-Z0-9]+/", prefix) for prefix in p["branch_prefixes"]
    ):
        raise ValueError("Use explicit review branch prefixes")
    if not portable:
        _review_text(p)
    if p.get("require", []) != [] and not _strings(p["require"]):
        raise ValueError("Expected a list of required project sources")
    if not isinstance(p["verifier"], str):
        raise ValueError("Expected an absolute verifier path")
    verifier = Path(p["verifier"])
    if (not verifier.is_absolute() or verifier.resolve() != verifier or verifier.is_relative_to(root)
            or not verifier.is_file() or hashlib.sha256(verifier.read_bytes()).hexdigest() != p["verifier_sha256"]):
        raise ValueError("Expected the owner's pinned external verifier")
    if not _strings(p["files"]):
        raise ValueError("Expected an exact file allowlist")
    for name in p["files"]:
        path = root / name
        if (not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_./-]*", name)
                or any(not part or part.startswith(".") for part in name.split("/"))
                or name == "checkpoints/CURRENT.md" or path.resolve() != path
                or path.exists() and not path.is_file()):
            raise ValueError("Expected individual files in the approved checkout")
    if "decision_file" in p and (
        p["decision_file"] not in p["files"] or not p["decision_file"].endswith(".md")
    ):
        raise ValueError("Expected an approved decision file")
    pictures = p.get("pictures", [])
    if not isinstance(pictures, list) or any(
        not _strings(pair) or len(pair) != 2
        or not all(name in p["files"] and name.endswith(".png") for name in pair)
        for pair in pictures
    ):
        raise ValueError("Expected approved pairs of before and after files")


def _unique_fields(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Ambiguous project template")
    return data


def _protected_tip(read, default: str) -> str:
    if not isinstance(default, str) or not default or ".." in default or default == ".":
        raise ValueError("Expected a default branch")
    branch = read(f"/branches/{quote(default, safe='')}", "{name,protected,commit:{sha:.commit.sha}}")
    if (not isinstance(branch, dict) or branch.get("name") != default or branch.get("protected") is not True
            or not isinstance(branch.get("commit"), dict)):
        raise PermissionError("The project's protected default branch is required")
    sha = branch["commit"].get("sha")
    if not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", sha):
        raise ValueError("The protected revision is missing")
    return sha


def _protected_json(read, sha: str, path: str) -> dict:
    entry = read(f"/contents/{path}?ref={sha}", "{type,path,encoding,size,content,target,submodule_git_url}")
    if (not isinstance(entry, dict) or entry.get("type") != "file" or entry.get("path") != path
            or entry.get("target") or entry.get("submodule_git_url")
            or entry.get("encoding") != "base64" or type(entry.get("size")) is not int
            or not 0 < entry["size"] <= 32768 or not isinstance(entry.get("content"), str)
            or len(entry["content"]) > 49152):
        raise ValueError("Expected a small project review template")
    raw = base64.b64decode("".join(entry["content"].split()), validate=True)
    if len(raw) != entry["size"]:
        raise ValueError("Incomplete project review template")
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    return data


def project_scope(p: dict) -> dict:
    """Only these choices can be proposed for a collaborator's local approval."""
    return {key: p[key] for key in _SCOPE_REQUIRED | _SCOPE_OPTIONAL if key in p}


def _portable_text(read, p: dict, default: str, *, tip: str | None = None) -> dict:
    """Read labels at one protected revision and stop if the approved scope changed."""
    sha = tip or _protected_tip(read, default)
    if p.get("portable_scope") and _protected_json(read, sha, _SCOPE_PATH) != project_scope(p):
        raise PermissionError("The project's approved file or verification scope changed")
    data = _protected_json(read, sha, _TEMPLATE_PATH)
    if (not isinstance(data, dict) or data.keys() != _BINDINGS | _TEXT
            or any(data[key] != p[key] for key in _BINDINGS)):
        raise PermissionError("Template scope does not match local enrollment")
    return _review_text(data, portable=True)


def _checkout(root: Path, p: dict, opening: dict | None = None) -> tuple[str, int]:
    actual = checked(root, "git", "branch", "--show-current")
    branch = opening["branch"] if opening else actual
    parsed = re.fullmatch(r"[a-zA-Z0-9]+/(?:[a-z]+-)?([1-9][0-9]{0,8})(?:-[A-Za-z0-9_-]+)?", branch)
    if (not parsed or not branch.startswith(tuple(p["branch_prefixes"]))
            or opening and (not p.get("auto_start") or actual != opening["default"]
                            or int(parsed[1]) != opening["issue"]
                            or checked(root, "git", "rev-parse", "HEAD") != opening["base"])
            or checked(root, "git", "rev-parse", "--show-toplevel") != str(root)
            or project(root) != (p["repo"], None if opening else int(parsed[1]))
            or checked(root, "git", "remote", "get-url", "--push", "--all", "origin")
            != checked(root, "git", "remote", "get-url", "origin")):
        raise PermissionError("Expected an enrolled issue branch and matching upstream")
    return branch, int(parsed[1])


def _review_project(read, repo: str) -> dict:
    """An ACS writing role alone cannot establish GitHub push permission."""
    meta = read("", "{full_name,private,archived,disabled,default_branch,permissions:{push:.permissions.push}}")
    if (not isinstance(meta, dict) or str(meta.get("full_name", "")).lower() != repo
            or meta.get("private") is not True or meta.get("archived") is not False
            or meta.get("disabled") is not False):
        raise PermissionError("Expected an active private project")
    if not isinstance(meta.get("permissions"), dict) or meta["permissions"].get("push") is not True:
        raise PermissionError("GitHub push permission is unconfirmed for this project")
    return meta


def _issue(row, repo: str) -> int:
    if (not isinstance(row, dict) or type(row.get("number")) is not int or row["number"] <= 0
            or type(row.get("id")) is not int or row["id"] <= 0
            or row.get("pull_request") is not None or row.get("state") not in ("open", "closed")
            or str(row.get("repository_url", "")).lower() != f"https://api.github.com/repos/{repo}"):
        raise ValueError("Expected an issue in the enrolled repository")
    return row["number"]


def _count(row: dict) -> int:
    summary = row.get("sub_issues_summary")
    total = summary.get("total") if isinstance(summary, dict) else None
    if type(total) is not int or total < 0:
        raise ValueError("Expected native issue counts")
    return total


def _summary(issue: dict) -> str:
    # Only a short quoted label can enter the review title. Bodies, comments, links,
    # commands, closing references and Markdown never supply settings or actions.
    title = issue.get("title")
    label = ""
    if (isinstance(title, str) and len(title) <= 80
            and re.fullmatch(r"[^\W_]+(?:[ ,'-][^\W_]+)*", title) and scrub_secret_variants(title) == title):
        label = f' “{title}”'
    return f"Issue {issue['number']}{label} is ready for review."


def resolve_plan(profile: dict, root: Path, app: str, *, opening: dict | None = None) -> dict:
    """Keep pinned plans intact. Expand a project template using only authenticated reads."""
    if "branch" in profile and "branch_prefixes" not in profile and "portable_template" not in profile and "auto_start" not in profile:
        return profile
    root = Path(root)
    _policy(profile, root, app)
    branch, number = _checkout(root, profile, opening)
    repo = profile["repo"]
    actor = checked(root, "gh", "api", "user", "--jq", ".login")
    if actor.lower() != profile["github_user"]:
        raise PermissionError("The GitHub account differs from enrollment")

    def read(suffix: str, fields: str):
        return json.loads(checked(root, "gh", "api", f"repos/{repo}{suffix}", "--jq", fields))

    meta = _review_project(read, repo)
    if (not meta.get("default_branch") or meta["default_branch"] == branch
            or opening and meta["default_branch"] != opening["default"]):
        raise PermissionError("Expected an active private project and a review branch")
    if profile.get("portable_template") is True:
        profile = {**profile, **_portable_text(read, profile, meta["default_branch"])}
    fields = _ISSUE_FIELDS + " + {title}"
    if profile.get("auto_start"):
        fields += " + {assignees:(.assignees|map({login}))}"
    leaf = read(f"/issues/{number}", fields)
    if _issue(leaf, repo) != number or leaf["state"] != "open" or _count(leaf) != 0:
        raise ValueError("Expected an open leaf issue")
    if profile.get("auto_start"):
        assigned = leaf.get("assignees")
        if (not isinstance(assigned,list) or not all(
                isinstance(row,dict) and isinstance(row.get("login"),str) and row["login"] for row in assigned)
                or not (profile["auto_start"] == "single-open" and not assigned
                        or actor.lower() in {row["login"].lower() for row in assigned})):
            raise PermissionError("Issue assignment changed")
    parent = read(f"/issues/{number}/parent", _ISSUE_FIELDS)
    parent_id = _issue(parent, repo)
    if parent_id == number or parent["state"] != "open":
        raise ValueError("Expected an open native parent")
    total = _count(parent)
    siblings = {}
    for offset in range(0, total, 100):
        path = f"/issues/{parent_id}/sub_issues?per_page=100&page={offset // 100 + 1}"
        children = read(path, f"map({_ISSUE_FIELDS})")
        if not isinstance(children, list) or len(children) != min(100, total - offset):
            raise ValueError("Incomplete sibling list")
        for child in children:
            n = _issue(child, repo)
            if n in siblings or n == parent_id:
                raise ValueError("Ambiguous native issue hierarchy")
            siblings[n] = child
    if (number not in siblings or siblings[number]["id"] != leaf["id"]
            or siblings[number]["state"] != "open" or _count(siblings[number]) != 0):
        raise ValueError("Native parent and child links disagree")
    ordered = sorted(siblings)
    if _checkout(root, profile, opening) != (branch, number):
        raise PermissionError("Checkout changed during plan resolution")
    # The hook pins this plan for the whole turn. A teammate can finish a sibling
    # at any time, including after the checkpoint is written.
    return {
        **profile, "branch": branch, "parent": parent_id, "slice": ordered.index(number) + 1,
        "total": total, "summary": _summary(leaf),
        "task": f"Issue {number} under parent issue {parent_id}.",
        "next": f"Review the draft for issue {number}, then check parent issue {parent_id} for remaining work.",
    }
