"""Start an enrolled issue on the first tool that needs its worktree.

A prompt only reads project state. The user profile and the live issue choose
the branch. No PR body, issue text or model output can name a ref to fetch.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from .assignment import select_assignment, verify_assignment
from .bridge import project
from .delivery import _fingerprint, checked
from .review_plan import _policy


def _api(root, repo, suffix):
    return json.loads(checked(root, "gh", "api", f"repos/{repo}{suffix}"))


def _status(bridge, p, number=None):
    scope = number is None
    tool = "stack_get_governance_and_scope" if scope else "stack_coordinate_task"
    args = {"repo": p["repo"]}
    if not scope:
        args.update(action="status", issue_number=number)
    reply = (
        bridge.send(
            {
                "jsonrpc": "2.0",
                "id": "startup",
                "method": "tools/call",
                "params": {"name": tool, "arguments": args},
            }
        )
        or {}
    )
    result = reply.get("result", {})
    data = result.get("structuredContent") or {}
    if (
        result.get("isError")
        or data.get("org_id") != p["org"]
        or data.get("repo") != p["repo"]
        or scope
        and (
            data.get("allowed") is not True
            or data.get("handle") != p["github_user"]
            or data.get("role") not in {"owner", "admin", "collaborator"}
        )
        or not scope
        and (data.get("issue_number") != number or data.get("outcome") != "status")
    ):
        raise PermissionError("Project or task access is unconfirmed")
    return data


def _clean(root: Path, profile: dict, default: str, base: str) -> None:
    def git(*args):
        return checked(root, "git", *args)

    if (
        not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9._-]*", default)
        or project(root) != (profile["repo"], None)
        or git("rev-parse", "--show-toplevel") != str(root)
        or git("branch", "--show-current") != default
        or git("rev-parse", "HEAD") != base
        or git("remote", "get-url", "--push", "--all", "origin")
        != git("remote", "get-url", "origin")
        or git("status", "--porcelain", "--untracked-files=all")
    ):
        raise PermissionError(
            "Expected an unchanged default checkout with one GitHub origin"
        )
    git_dir = Path(git("rev-parse", "--absolute-git-dir"))
    for marker in (
        "MERGE_HEAD",
        "REVERT_HEAD",
        "CHERRY_PICK_HEAD",
        "rebase-apply",
        "rebase-merge",
        "sequencer",
        "BISECT_LOG",
    ):
        if (git_dir / marker).exists():
            raise PermissionError("An existing Git operation needs this checkout")


def _issue_ref(branch, issue):
    return isinstance(branch, str) and re.fullmatch(
        rf"[a-zA-Z0-9]+/(?:[a-z]+-)?{issue}(?:-[a-zA-Z0-9_-]+)?", branch
    )


def _candidate(root, p, n, default, handoff):
    repo = p["repo"]
    if not handoff:
        # A draft from before shared claims must never be silently duplicated.
        pulls = _api(root, repo, "/pulls?state=open&per_page=100")
        if (
            not isinstance(pulls, list)
            or len(pulls) >= 100
            or any(_issue_ref(pr["head"]["ref"], n) for pr in pulls)
        ):
            raise PermissionError(
                "An existing or unverified review needs reconciliation"
            )
        return f"{p['branch_prefixes'][0]}{n}-work"
    number = handoff["pr_number"]
    if (
        type(number) is not int
        or number <= 0
        or handoff["repo"] != repo
        or handoff["org_id"] != p["org"]
        or handoff["issue_number"] != n
    ):
        raise PermissionError("The handoff is not for this issue")
    draft = _api(root, repo, f"/pulls/{number}")
    head = draft["head"]
    branch = head["ref"]
    if (
        not _issue_ref(branch, n)
        or not branch.startswith(tuple(p["branch_prefixes"]))
        or draft.get("number") != number
        or draft.get("draft") is not True
        or draft.get("state") != "open"
        or draft.get("merged_at")
        or draft.get("merged")
        or draft["base"]["ref"] != default
        or draft["base"]["repo"]["full_name"].lower() != repo
        or head["repo"]["full_name"].lower() != repo
        or head.get("sha") != handoff["draft_head"]
        or draft["user"]["login"].lower() != handoff["opened_by"]
        or _fingerprint(draft) != handoff["fingerprint"]
    ):
        raise PermissionError("The draft no longer matches the released revision")
    reviews = _api(root, repo, f"/pulls/{number}/reviews?per_page=100&page=1")
    if (
        not isinstance(reviews, list)
        or len(reviews) >= 100
        or any(x.get("state") == "APPROVED" for x in reviews)
    ):
        raise PermissionError("The draft is approved or its review is incomplete")
    comment = handoff["comment_id"]
    if type(comment) is not int or comment <= 0:
        raise PermissionError("Invalid issue receipt")
    row = _api(root, repo, f"/issues/comments/{comment}")
    evidence = re.search(
        r"\n<!-- ACS-Draft: [1-9][0-9]* ([0-9a-f]{40}) ([1-9][0-9]*) ([0-9a-f]{64}) -->"
        r"\n\n<!-- acs-[0-9a-f]{64} -->\Z",
        row.get("body") or "",
    )
    if (
        row.get("id") != comment
        or row["user"]["login"].lower() != handoff["writer"]
        or row["issue_url"].lower() != f"https://api.github.com/repos/{repo}/issues/{n}"
        or not evidence
        or evidence.groups() != (head["sha"], str(number), handoff["fingerprint"])
    ):
        raise PermissionError(
            "The previous writer's issue receipt is missing or changed"
        )
    return branch


def choose(bridge, p: dict, app: str, prompt: str) -> dict:
    root = bridge.cwd
    _policy(p, root, app)
    default = checked(root, "git", "branch", "--show-current")
    base = checked(root, "git", "rev-parse", "HEAD")
    _clean(root, p, default, base)
    _status(bridge, p)
    n = select_assignment(
        root,
        p["repo"],
        p["github_user"],
        prompt,
        allow_unassigned=p["auto_start"] == "single-open",
    )
    if _api(root, p["repo"], "")["default_branch"] != default:
        raise PermissionError("Expected the GitHub default branch")
    status = _status(bridge, p, n)
    prior = status.get("draft_handoff")
    if not prior and (status.get("pr_number") or status.get("handoff_comment_id")):
        raise PermissionError("Missing verified handoff")
    branch = _candidate(root, p, n, default, prior)
    head = prior["draft_head"] if prior else base
    if not re.fullmatch(r"[a-f0-9]{40}", head):
        raise PermissionError("Unknown checkout revision")
    return {
        "branch": branch,
        "issue": n,
        "base": base,
        "default": default,
        "head": head,
        "handoff": prior,
    }


def check_ready(work, opening, *, fetch=False):
    root, p = work.root, work.plan
    default, base = opening["default"], opening["base"]
    n, branch, head = opening["issue"], opening["branch"], opening["head"]
    _clean(root, p, default, base)
    _status(work.bridge, p)
    if not fetch:
        verify_assignment(
            root,
            p["repo"],
            p["github_user"],
            n,
            allow_unassigned=p["auto_start"] == "single-open",
        )
    prior = opening["handoff"]
    status = work.coord()
    if (
        status.get("draft_handoff") != prior
        or not prior
        and (status.get("pr_number") or status.get("handoff_comment_id"))
        or prior
        and prior["parent_issue"] != p["parent"]
        or _candidate(root, p, n, default, prior) != branch
    ):
        raise PermissionError("The previous review changed")
    refs = {}
    for row in work.git("ls-remote", "--heads", "origin").splitlines():
        sha, ref = row.split()
        if ref.startswith("refs/heads/"):
            refs[ref[11:]] = sha
    if (
        refs.get(default) != base
        or refs.get(branch) != (head if prior else None)
        or any(_issue_ref(ref, n) and ref != branch for ref in refs)
    ):
        raise PermissionError("A different remote branch or head exists")
    local = work.git("for-each-ref", "--format=%(objectname) %(refname)", "refs/heads")
    existing = False
    for entry in local.splitlines():
        sha, ref = entry.split()
        name = ref.removeprefix("refs/heads/")
        if _issue_ref(name, n):
            if name != branch or sha != head:
                raise PermissionError("An existing local branch cannot be replaced")
            existing = True
    if not fetch:
        return
    if prior:
        # Fetch only the selected ref, without updating a local branch or FETCH_HEAD.
        work.git(
            "-c",
            "core.hooksPath=/dev/null",
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--no-write-fetch-head",
            "--refmap=",
            "origin",
            f"refs/heads/{branch}",
        )
        if work.git("rev-parse", "--verify", head + "^{commit}") != head:
            raise PermissionError("Unavailable draft commit")
        remote = work.git("ls-remote", "--heads", "origin", "refs/heads/" + branch)
        if remote.split() != [head, "refs/heads/" + branch]:
            raise PermissionError("The draft moved while fetching it")
        changed = work.git(
            "diff",
            "--no-ext-diff",
            "--no-renames",
            "--name-only",
            base + "..." + head,
            "--",
        ).splitlines()
        if not changed or set(changed) - set(p["files"]) - {"checkpoints/CURRENT.md"}:
            raise PermissionError("The draft changes files outside enrollment")
        for row in work.git("ls-tree", "-r", head, "--", *changed).splitlines():
            if not row.startswith(("100644 blob ", "100755 blob ")):
                raise PermissionError("Only regular files can be resumed")
    _clean(root, p, default, base)
    if not work.owns(work.load()["claim"]):
        raise PermissionError("Ownership changed before checkout")
    args = [branch] if existing else ["--no-track", "-c", branch, head]
    # Mark the transition before Git is invoked. A later clean main can mean
    # someone switched away from local commits that still need to be sent.
    state = work.load()
    state["switch_started"] = True
    work.save(state)
    work.git(
        "-c",
        "core.hooksPath=/dev/null",
        "switch",
        "--no-guess",
        "--no-overwrite-ignore",
        "--no-recurse-submodules",
        *args,
    )
    if (
        project(root) != (p["repo"], n)
        or work.git("branch", "--show-current") != branch
        or work.git("rev-parse", "HEAD") != head
        or work.git("status", "--porcelain")
    ):
        raise PermissionError("Selected checkout changed")
