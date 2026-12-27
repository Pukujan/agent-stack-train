"""Use: python3 -I /trusted/path/to/agent-modules.pyz --help"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from automation import APPS, config, context, hook, locked, project_at
from catalogs import compare, dashboard, get_index, inventory, listed
from evidence import comparison
from modules import (
    EVENTS,
    MAX,
    build,
    catalog,
    digest,
    encoded,
    parse,
    read,
    require,
    resolve,
    sync,
    write,
)
from onboarding import ROUTES, initialize


def args():
    cli = argparse.ArgumentParser(
        description="Install GitHub guidance without an ACS account."
    )
    commands = cli.add_subparsers(dest="command", required=True)

    def command(name, help, *, project=True, index=False, cache=False, trust=False):
        p = commands.add_parser(name, help=help)
        if project:
            p.add_argument(
                "--project", type=Path, required=name == "init", default=Path.cwd()
            )
        if index:
            p.add_argument(
                "--catalog", required=not trust, help="Trusted catalog file or URL"
            )
            p.add_argument("--catalog-sha256", help="Required for a remote catalog")
        if cache:
            p.add_argument(
                "--cache", type=Path, default=Path.home() / ".cache" / "agent-modules"
            )
        if trust:
            p.add_argument(
                "--trust-lock",
                required=not index,
                help="Previously approved lock digest",
            )
        return p

    b = command(
        "build", "Build a catalog from approved GitHub document pins", project=False
    )
    b.add_argument("sources", type=Path)
    b.add_argument("output", type=Path)
    new = command(
        "init",
        "Preview guidance for a new project. Write only with --accept DIGEST",
        index=True,
    )
    new.add_argument("--use", required=True, nargs="+", choices=sorted(ROUTES))
    new.add_argument("--accept", metavar="PROPOSAL_SHA256")
    for action in ("lock", "update"):
        p = command(
            action, "Preview a resolution. Write only with --accept DIGEST", index=True
        )
        p.add_argument("--accept", metavar="PROPOSAL_SHA256")
    i = command(
        "install",
        "Verify and cache locked documents",
        index=True,
        cache=True,
        trust=True,
    )
    i.add_argument("--offline", action="store_true")
    b = command(
        "brief",
        "Route a request locally using approved cached documents",
        cache=True,
        trust=True,
    )
    b.add_argument("--prompt", default="")
    b.add_argument("--event", choices=EVENTS, action="append", default=[])
    for name in ("hooks", "hook"):
        h = command(
            name,
            "Print app settings"
            if name == "hooks"
            else "Handle a trusted app event on stdin",
            trust=True,
        )
        h.add_argument("--app", choices=APPS, required=True)
    review = command(
        "review", "Compare mobile and desktop screenshots", trust=True, cache=True
    )
    review.add_argument("--html", type=Path, required=True)
    report = command(
        "report",
        "Compare explicitly selected projects with a catalog",
        project=False,
        index=True,
    )
    report.add_argument("roots", type=Path, nargs="+")
    report.add_argument("--html", type=Path)
    return cli.parse_args()


def proposal(a, root, index):
    project = project_at(root)
    target = root / "agent.lock"
    updating = a.command == "update"
    previous = {}
    if updating:
        previous = parse(read(target))
        require(
            isinstance(previous, dict) and isinstance(previous.get("packages"), dict),
            "Invalid previous lock",
        )
        catalog(
            {"format": 1, "packages": {n: [r] for n, r in previous["packages"].items()}}
        )
    else:
        require(
            not target.exists(), "A lock already exists. Use update for a proposal."
        )
    result = resolve(project, index)
    changes = compare(previous, result)
    fingerprint = digest(encoded({"base": previous, "next": result}))
    output = {
        "changes": changes,
        "proposal": fingerprint,
        "lock": result,
        "written": False,
    }
    if a.accept:
        require(a.accept == fingerprint, "The proposal changed. Review it again.")
        if previous != result:
            require(project_at(root) == project, "Manifest changed during resolution")
            if updating:
                require(
                    parse(read(target)) == previous, "Lock changed during resolution"
                )
            write(target, encoded(result), replace=updating)
            output["written"] = True
    return output


def run(a):
    if a.command == "build":
        index = build(parse(read(a.sources)))
        raw = encoded(index)
        require(len(raw) <= MAX, "Catalog too large")
        write(a.output, raw)
        return {"catalog": str(a.output), "sha256": digest(raw)}
    if a.command == "report":
        index = get_index(a.catalog, a.catalog_sha256)
        report = inventory([r.resolve() for r in a.roots], index)
        if a.html:
            write(a.html, dashboard(report, index).encode())
        return report
    root = a.project.resolve(strict=True)
    if a.command == "init":
        return initialize(root, a.use, get_index(a.catalog, a.catalog_sha256), a.accept)
    if a.command in ("lock", "update"):
        return proposal(a, root, get_index(a.catalog, a.catalog_sha256))
    default_cache = Path.home() / ".cache" / "agent-modules"
    if a.command == "hook":
        return hook(
            a.app,
            root,
            a.trust_lock,
            parse(sys.stdin.buffer.read(MAX + 1)),
            default_cache,
        )
    project, lock = locked(root)
    approval = digest(encoded(lock))
    if a.trust_lock:
        require(a.trust_lock == approval, "Lock digest differs from approval")
    if a.command == "install":
        require(
            a.trust_lock or a.catalog,
            "Supply a trusted --catalog or --trust-lock digest",
        )
        if a.catalog:
            require(
                not a.offline or "://" not in a.catalog,
                "Use a local catalog or approved lock offline",
            )
            listed(lock, get_index(a.catalog, a.catalog_sha256))
        sync(project, lock, a.cache, offline=a.offline)
        return {"verified": sorted(lock["packages"]), "lockSha256": approval}
    docs = sync(project, lock, getattr(a, "cache", default_cache), offline=True)
    if a.command == "review":
        write(a.html, comparison(root, lock).encode())
        return {"review": str(a.html), "automaticApproval": False}
    if a.command == "hooks":
        program = [
            str(Path(sys.executable).resolve()),
            "-I",
            str(Path(sys.argv[0]).resolve()),
        ]
        return config(a.app, program, root, approval)
    return context(project, lock, docs, prompt=a.prompt, events=a.event)


if __name__ == "__main__":
    try:
        answer = run(args())
        print(
            answer
            if isinstance(answer, str)
            else json.dumps(answer, indent=2, sort_keys=True)
        )
    except (
        OSError,
        ValueError,
        subprocess.SubprocessError,
        RecursionError,
        TypeError,
        KeyError,
    ) as err:
        print("Agent Modules:", err, file=sys.stderr)
        sys.exit(2)
