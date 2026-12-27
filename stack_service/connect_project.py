"""Connect a trusted coding app to a private project's automatic review policy.

Read-only unless the user accepts the digest of an exact preview. GitHub can
propose file names, never a command, local path, credential, app or account.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from contextlib import closing
import sqlite3
import sys
import tempfile
from pathlib import Path

from . import review_plan as plan
from .bridge import Bridge, project
from .checkout_start import _status
from .delivery import checked
from .enrollment import _matching_clones, _owned, _profiles, resolve_enrollment
from .review_hook import _APPS
from .workspace_store import normalize_handle, normalize_repo


class ConnectionErrorMessage(Exception):
    """Only fixed descriptions from this module are suitable for terminal display."""


def _connection(root, home):
    if (
        root != root.resolve()
        or os.environ.get("GH_HOST", "github.com") != "github.com"
    ):
        raise ConnectionErrorMessage("Use the real checkout root and GitHub.com.")
    target = project(root)
    if not target or normalize_repo(target[0]) != target[0]:
        raise ConnectionErrorMessage("Open a GitHub project with a single origin.")
    repo = target[0]
    _owned(root, directory=True)
    if checked(root, "git", "rev-parse", "--show-toplevel") != str(root) or (
        checked(root, "git", "remote", "get-url", "--all", "origin").splitlines()
        != [checked(root, "git", "remote", "get-url", "--push", "--all", "origin")]
    ):
        raise ConnectionErrorMessage(
            "The checkout and its push destination must match."
        )
    if home.is_relative_to(root) or (home / ".config/acs").is_relative_to(root):
        raise ConnectionErrorMessage("Personal sign-in must live outside the checkout.")
    token = home / ".config/acs/token"
    try:
        if token.resolve() != token:
            raise ValueError
        _owned(token.parent.parent, directory=True)
        _owned(token.parent, directory=True)
        _owned(token)
        if token.stat().st_mode & 0o077:
            raise ValueError
        bridge = Bridge(token.read_text().strip(), root)
    except (ValueError, OSError):
        raise ConnectionErrorMessage(
            "A private, saved ACS sign-in is required."
        ) from None
    try:
        actor = normalize_handle(checked(root, "gh", "api", "user", "--jq", ".login"))

        def read(suffix, fields):
            data = json.loads(
                checked(root, "gh", "api", f"repos/{repo}{suffix}", "--jq", fields)
            )
            if not suffix and isinstance(data, dict) and str(data.get("full_name", "")).lower() != repo:
                raise ConnectionErrorMessage(
                    "GitHub returned a different repository name. After a move or rename, "
                    "the checkout and ACS project must both match the current GitHub repository."
                )
            return data

        meta = plan._review_project(read, repo)
    except (RuntimeError, OSError, ValueError):
        raise ConnectionErrorMessage(
            "GitHub must confirm the account and push permission for this private project."
        ) from None
    listed = (
        bridge.send(
            {"jsonrpc": "2.0", "id": "connect", "method": "tools/list", "params": {}}
        )
        or {}
    )
    offered = {t["name"]: t for t in listed.get("result", {}).get("tools", [])}
    if "error" in listed or not offered:
        raise ConnectionErrorMessage(
            "GitHub confirmed this checkout, but ACS did not confirm its tools for the current "
            "repository name. Check project access and your ACS sign-in."
        )
    if "stack_coordinate_task" not in offered:
        raise ConnectionErrorMessage(
            "The connected ACS service cannot coordinate claims. Shared task ownership is unavailable."
        )
    if not {"stack_start_task", "stack_get_governance_and_scope"} <= offered.keys():
        raise ConnectionErrorMessage(
            "The connected ACS service lacks project startup or access checks."
        )
    # Verify the live account before reading project-controlled setup files.
    grant = bridge.project_scope(repo)
    if (
        grant.get("repo") != repo
        or not grant.get("org_id") or grant.get("allowed") is not True
    ):
        raise ConnectionErrorMessage(
            "GitHub confirmed this checkout, but ACS could not confirm access under its current "
            "repository name. Check the ACS project connection and personal sign-in."
        )
    if grant.get("handle") != actor:
        raise ConnectionErrorMessage("The local GitHub account and ACS account differ.")
    if grant.get("role") not in ("owner", "admin", "collaborator"):
        raise ConnectionErrorMessage("This ACS role cannot claim work in this project.")
    return repo, actor, meta, read, bridge, offered


def _verified_tip(read, default):
    try:
        return plan._protected_tip(read, default)
    except (KeyError, RuntimeError, OSError, ValueError, TypeError):
        raise ConnectionErrorMessage(
            "Portable enrollment requires a protected default branch. "
            "GitHub did not confirm protection and its exact revision."
        ) from None


def _check_delivery(scope, offered):
    if "decision_file" in scope and "stack_record_decision" not in offered:
        raise ConnectionErrorMessage(
            "Decision recording is unavailable for this enrollment."
        )
    if scope.get("checkpoints"):
        schema = offered["stack_coordinate_task"].get("inputSchema", {})
        actions = schema.get("properties", {}).get("action", {}).get("enum", [])
        if not isinstance(actions, list) or "checkpoint" not in actions:
            raise ConnectionErrorMessage(
                "This ACS service cannot save work during a task."
            )


def export(root: Path, home: Path, app: str, part: str) -> dict:
    """Prepare reviewable project files from an existing trusted enrollment."""
    match = resolve_enrollment(root, app, home)
    if not match or match[0] != root:
        raise ConnectionErrorMessage("Use the enrolled checkout root.")
    p = match[1]
    plan._policy(p, root, app)
    if not plan._SCOPE_REQUIRED <= p.keys() or project(root)[0] != p["repo"]:
        raise ConnectionErrorMessage(
            "Use an enrolled project with automatic assignment."
        )
    if part == "scope":
        return plan.project_scope(p)
    return {k: p[k] for k in plan._BINDINGS} | plan._review_text(p, portable=True)


def proposal(
    root: Path, home: Path, apps: list[str], verifier: Path, reuse_clones: bool = False
) -> dict:
    if not plan._strings(apps) or set(apps) - _APPS.keys():
        raise ConnectionErrorMessage("Choose supported coding apps once each.")
    repo, actor, meta, read, bridge, offered = _connection(root, home)
    try:
        tip = _verified_tip(read, meta["default_branch"])
        scope = plan._protected_json(read, tip, plan._SCOPE_PATH)
        if (
            not plan._SCOPE_REQUIRED <= scope.keys()
            or scope != plan.project_scope(scope)
            or scope["repo"] != repo
        ):
            raise ValueError
        _check_delivery(scope, offered)
        if not set(scope.get("require", [])) <= {
            "project_goal",
            "issue",
            "pcm_current",
            "studio_kit",
            "editorial",
            "decisions",
            "affected_tasks",
        }:
            raise ValueError
        profile = dict(
            scope,
            root=str(root),
            github_user=actor,
            apps=sorted(apps),
            verifier=str(verifier),
            portable_template=True,
            portable_scope=True,
        )
        plan._policy(profile, root, apps[0])
        _owned(verifier)
        if reuse_clones and verifier.is_relative_to(root.parent):
            raise ConnectionErrorMessage(
                "Keep the approved verifier outside the directory used for clones."
            )
        wording = plan._portable_text(read, profile, meta["default_branch"], tip=tip)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        raise ConnectionErrorMessage(
            "Check the protected project files, approved paths and installed verifier."
        ) from None
    try:
        _status(bridge, profile)
    except (OSError, ValueError, KeyError):
        raise ConnectionErrorMessage(
            "ACS did not confirm this GitHub account's writing role on the project."
        ) from None
    if reuse_clones:
        if not _matching_clones(root, [profile], home):
            raise ConnectionErrorMessage(
                "Use a dedicated clone with a matching origin."
            )
        profile["clone_parent"] = str(root.parent)
        del profile["root"]
    data = {"profile": profile, "review": wording, "protected_revision": tip}
    data["confirmation"] = hashlib.sha256(
        json.dumps(data, sort_keys=True).encode()
    ).hexdigest()
    return data


def _save(home: Path, profile: dict) -> str:
    """Append only. Never replace a narrower authorization or an existing app."""
    path = home / ".config/acs/review.json"
    lock = path.with_suffix(".lock")
    if os.path.lexists(lock):
        _owned(lock)
    with closing(sqlite3.connect(lock, timeout=5)) as db:
        db.execute("BEGIN IMMEDIATE")
        plans = _profiles(path)
        slot = "root" if "root" in profile else "clone_parent"
        for p in plans:
            if p == profile:
                return "already connected"
            if (
                slot in p
                and Path(p[slot]) == Path(profile[slot])
                and (slot == "root" or p["repo"] == profile["repo"])
            ):
                raise ConnectionErrorMessage(
                    "This enrollment already exists with different settings. It was preserved."
                )
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as stream:
            temp = Path(stream.name)
            try:
                json.dump(plans + [profile], stream, indent=2, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
                temp.replace(path)
            finally:
                temp.unlink(missing_ok=True)
    return "connected"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", choices=sorted(_APPS), action="append", required=True)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Read-only check of project, account and service prerequisites",
    )
    parser.add_argument(
        "--verifier",
        type=Path,
        help="Trusted, preinstalled verifier outside the checkout",
    )
    parser.add_argument(
        "--reuse-clones",
        action="store_true",
        help="Include other direct clones under this parent directory",
    )
    parser.add_argument(
        "--accept",
        metavar="SHA256",
        help="Save only the exact previously reviewed proposal",
    )
    parser.add_argument(
        "--export",
        choices=("scope", "wording"),
        help="Print one project file from existing local settings",
    )
    args = parser.parse_args(argv)
    root, home = Path.cwd(), Path.home()
    try:
        if args.check:
            if any(
                (args.export, args.accept is not None, args.verifier, args.reuse_clones)
            ):
                parser.error("Check uses the current checkout and saved sign-in only.")
            repo, actor, meta, read, bridge, offered = _connection(root, home)
            tip = _verified_tip(read, meta["default_branch"])
            existing = [resolve_enrollment(root, app, home) for app in args.app]
            if not all(existing):
                raise ConnectionErrorMessage(
                    "This project needs local enrollment for the selected apps."
                )
            for app, (base, p) in zip(args.app, existing):
                if (
                    base != root
                    or p.get("github_user") != actor
                    or p.get("repo") != repo
                ):
                    raise ConnectionErrorMessage(
                        "The account or checkout differs from enrollment."
                    )
                plan._policy(p, root, app)
                if p.get("portable_template"):
                    plan._portable_text(read, p, meta["default_branch"], tip=tip)
                _check_delivery(p, offered)
                _status(bridge, p)
            result = {
                "project": repo,
                "enrollment": "verified",
                "apps": args.app,
                "untested": ["app hook activation", "live claim", "delivery"],
            }
        elif args.export:
            if args.accept or args.verifier or args.reuse_clones or len(args.app) != 1:
                parser.error("Export takes one app and no enrollment options.")
            result = export(root, home, args.app[0], args.export)
        else:
            if not args.verifier:
                parser.error("A trusted local --verifier is required.")
            result = proposal(root, home, args.app, args.verifier, args.reuse_clones)
            if args.accept is not None:
                if args.accept != result["confirmation"]:
                    raise ConnectionErrorMessage(
                        "The project or confirmation changed. Nothing was saved."
                    )
                result = {
                    "enrollment": _save(home, result["profile"]),
                    "hooks": "App hooks are configured separately. No task was claimed.",
                }
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    except ConnectionErrorMessage as exc:
        print(str(exc), file=sys.stderr)
    except Exception:
        print(
            "Project enrollment could not be confirmed. Check the local account, project and verifier.",
            file=sys.stderr,
        )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
