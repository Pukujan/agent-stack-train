"""Bind private ACS review policy to one local checkout. No discovery by walking a user's projects."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

from .bridge import _REMOTE
from .review_plan import _policy, _strings, _unique_fields
from .workspace_store import normalize_repo


def _owned(path: Path, *, directory: bool = False) -> None:
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise PermissionError("Expected a user-owned path without shared write access")


def _profiles(policy: Path) -> list[dict]:
    if not os.path.lexists(policy):
        return []
    if policy.resolve() != policy:
        raise PermissionError("Enrollment must be outside symlinks")
    _owned(policy.parent.parent, directory=True)
    _owned(policy.parent, directory=True)
    _owned(policy)
    plans = json.loads(
        policy.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields
    )
    if not isinstance(plans, list):
        raise TypeError("Expected an array of enrollment profiles")
    for plan in plans:
        if (
            not isinstance(plan, dict)
            or ("root" in plan) == ("clone_parent" in plan)
            or not _strings(plan.get("apps"))
        ):
            raise ValueError("Use one checkout root or clone parent and an app list")
        name = plan.get("root", plan.get("clone_parent"))
        if (
            not isinstance(name, str)
            or not Path(name).is_absolute()
            or ".." in Path(name).parts
        ):
            raise ValueError("Use an absolute enrollment path")
        if "clone_parent" in plan and (
            "branch" in plan
            or not isinstance(plan.get("repo"), str)
            or normalize_repo(plan["repo"]) != plan["repo"]
        ):
            raise ValueError("A clone parent requires a project template")
    return plans


def _matching_clones(root: Path, plans: list[dict], home: Path) -> list[dict]:
    """Inspect only local Git metadata. No fetch, credential helper, shell or repository hooks."""
    gitdir = root / ".git"
    _owned(root.parent, directory=True)
    _owned(gitdir, directory=True)
    _owned(gitdir / "config")
    if os.path.lexists(gitdir / "commondir") or any(
        os.path.lexists(p / ".git") for p in root.parents
    ):
        raise PermissionError("Use a standalone clone outside other repositories")

    def git(*args):
        result = subprocess.run(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.fsmonitor=false",
                *args,
            ],
            cwd=root,
            timeout=5,
            capture_output=True,
            text=True,
            check=False,
            env={
                "PATH": os.defpath,
                "HOME": str(home),
                "GIT_ALLOW_PROTOCOL": "",
                "GIT_TERMINAL_PROMPT": "0",
            },
        )
        if result.returncode:
            raise PermissionError("Could not verify local Git metadata")
        return result.stdout.splitlines()

    if git("rev-parse", "--show-toplevel", "--absolute-git-dir") != [
        str(root),
        str(gitdir),
    ]:
        raise PermissionError("Unexpected Git working tree")
    if "origin" not in git("remote"):
        return []
    fetch = git("remote", "get-url", "--all", "origin")
    push = git("remote", "get-url", "--push", "--all", "origin")
    repos = {
        match[1].lower() for url in fetch + push if (match := _REMOTE.fullmatch(url))
    }
    matching = [p for p in plans if p["repo"] in repos]
    if matching and (len(fetch) != 1 or fetch != push):
        raise PermissionError("Expected one matching GitHub fetch and push origin")
    return matching


def resolve_enrollment(cwd: Path, app: str, home: Path) -> tuple[Path, dict] | None:
    """Resolve an event's original absolute cwd, retaining exact checkout restrictions."""
    policy = home / ".config/acs/review.json"
    plans = _profiles(policy)
    if not plans:
        return None
    resolved = cwd.resolve()
    exact, reusable = [], []
    for plan in plans:
        base = Path(plan.get("root", plan.get("clone_parent")))
        if not (cwd.is_relative_to(base) or resolved.is_relative_to(base.resolve())):
            continue
        if cwd != resolved or base != base.resolve() or not cwd.is_dir():
            raise PermissionError("Expected a real directory without symlinks")
        if "root" in plan:
            exact.append((base, plan))
        elif base != cwd:
            reusable.append((base / cwd.relative_to(base).parts[0], plan))

    # A checkout-specific denial always wins, even when the parent would permit this app.
    candidates = exact or reusable
    if not candidates:
        return None
    root = candidates[0][0]
    if any(other != root for other, _ in candidates) or policy.is_relative_to(root):
        raise PermissionError(
            "Overlapping checkout boundaries or policy inside project"
        )
    here = cwd
    while here != root:
        if here.name == ".git" or os.path.lexists(here / ".git"):
            raise PermissionError(
                "Cannot inherit enrollment through a nested repository"
            )
        here = here.parent
    gitdir = root / ".git"
    if not os.path.lexists(gitdir) and not exact:
        return None
    _owned(root, directory=True)
    if gitdir.is_symlink() or not (gitdir.is_dir() or gitdir.is_file()):
        raise PermissionError("Expected a real Git checkout")
    matches = [p for _, p in candidates]
    if not exact:
        matches = _matching_clones(root, matches, home)
        if not matches:
            return None
    if len(matches) != 1 or app not in matches[0]["apps"]:
        raise PermissionError("Unenrolled app or ambiguous checkout")
    profile = dict(matches[0])
    if not exact:
        del profile["clone_parent"]
        profile["root"] = str(root)
        _policy(profile, root, app)
        verifier = Path(profile["verifier"])
        if verifier.is_relative_to(root.parent):
            raise PermissionError(
                "Keep the verifier outside the directory used for clones"
            )
        _owned(verifier)
    return root, profile
