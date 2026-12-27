"""Resolve inert GitHub documents. Never execute package or repository code."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

MAX = 1_000_000
EVENTS = (
    "sessionStart",
    "designTask",
    "writingTask",
    "issueTask",
    "uiChanged",
    "reviewTask",
    "handoffTask",
)
ID = re.compile(r"[a-z][a-z0-9-]{0,62}")
VERSION = re.compile(r"(0|[1-9][0-9]{0,7})\.(0|[1-9][0-9]{0,7})\.(0|[1-9][0-9]{0,7})")
REPO = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+")
FIELDS = {"version", "repository", "repositoryId", "commit", "path", "dependencies"}
LOCKED = FIELDS | {"sha256"}


class Invalid(ValueError):
    pass


def require(ok, why):
    if not ok:
        raise Invalid(why)


def encoded(value):
    return (
        json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n"
    ).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def pairs(items):
    out = {}
    for key, value in items:
        require(key not in out, "Duplicate key: " + key)
        out[key] = value
    return out


def parse(raw):
    require(len(raw) <= MAX, "Document exceeds size limit")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=pairs)


def read(path):
    require(
        not path.is_symlink() and path.is_file(),
        "Expected a regular file: " + str(path),
    )
    with path.open("rb") as f:
        raw = f.read(MAX + 1)
    require(len(raw) <= MAX, "Document exceeds size limit")
    return raw


def write(path, data, *, replace=False):
    """Create a complete file or leave the old one alone."""
    require(not path.is_symlink(), "Refusing symlink: " + str(path))
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        stage = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        except BaseException:
            stage.unlink()
            raise
    try:
        if replace:
            os.replace(stage, path)
        else:
            os.link(stage, path)
    finally:
        stage.unlink(missing_ok=True)


def version(v):
    require(
        isinstance(v, str) and VERSION.fullmatch(v), "Expected a stable X.Y.Z version"
    )
    return tuple(map(int, v.split(".")))


def matches(v, constraint):
    actual = version(v)
    require(isinstance(constraint, str) and constraint, "Invalid constraint")
    prefix = constraint[0] if constraint[0] in "^~" else ""
    want = version(constraint[len(prefix) :])
    if not prefix:
        return actual == want
    length = 2 if prefix == "~" else (1 if want[0] else 2 if want[1] else 3)
    return actual >= want and actual[:length] == want[:length]


def dependencies(deps):
    require(isinstance(deps, dict) and len(deps) <= 64, "Expected up to 64 modules")
    for name, constraint in deps.items():
        require(ID.fullmatch(name), "Invalid module name")
        matches("0.0.0", constraint)


def manifest(data):
    require(
        isinstance(data, dict) and set(data) == {"modules", "automation"},
        "Expected modules and automation in agent.json",
    )
    dependencies(data["modules"])
    require(
        data["modules"] and isinstance(data["automation"], dict),
        "Empty or invalid project",
    )
    for event, names in data["automation"].items():
        require(event in EVENTS, f"Unsupported event: {event}")
        require(
            isinstance(names, list)
            and names
            and all(isinstance(n, str) and n in data["modules"] for n in names)
            and len(set(names)) == len(names),
            f"Unknown or duplicate module for {event}",
        )
    return data


def release(row, locked=True):
    require(
        isinstance(row, dict) and set(row) == (LOCKED if locked else FIELDS),
        "Unexpected release fields",
    )
    version(row["version"])
    dependencies(row["dependencies"])
    repo, path = row["repository"], row["path"]
    require(
        isinstance(repo, str)
        and REPO.fullmatch(repo)
        and repo.split("/")[1] not in (".", ".."),
        "Use a GitHub owner/repository",
    )
    require(
        type(row["repositoryId"]) is int and row["repositoryId"] > 0,
        "Invalid GitHub repository ID",
    )
    require(
        isinstance(row["commit"], str) and re.fullmatch("[a-f0-9]{40}", row["commit"]),
        "Pin a full Git commit",
    )
    require(
        isinstance(path, str)
        and path.endswith((".md", ".json", ".yml", ".yaml", ".txt"))
        and all(
            re.fullmatch(r"[A-Za-z0-9._-]+", p) and p not in (".", "..")
            for p in path.split("/")
        ),
        "Expected a relative document path",
    )
    if locked:
        require(
            isinstance(row["sha256"], str)
            and re.fullmatch("[a-f0-9]{64}", row["sha256"]),
            "Missing document digest",
        )
    return row


def catalog(data, locked=True):
    require(
        isinstance(data, dict)
        and set(data) == {"format", "packages"}
        and data["format"] == 1
        and isinstance(data["packages"], dict),
        "Unsupported catalog",
    )
    for name, rows in data["packages"].items():
        require(
            ID.fullmatch(name) and isinstance(rows, list) and rows, "Invalid package"
        )
        for row in rows:
            release(row, locked)
        require(
            len({r["version"] for r in rows}) == len(rows),
            f"Duplicate release of {name}",
        )
        require(
            len({r["repositoryId"] for r in rows}) == 1, f"Publisher changed for {name}"
        )
    return data


def closure(project, selected, *, complete):
    constraints = {k: [v] for k, v in project["modules"].items()}
    visiting, done = set(), set()

    def visit(n):
        require(n not in visiting, f"Dependency cycle at {n}")
        if n in done or n not in selected:
            return
        visiting.add(n)
        for target, spec in selected[n]["dependencies"].items():
            constraints.setdefault(target, []).append(spec)
            require(len(constraints) <= 64, "Dependency graph too large")
            visit(target)
        visiting.remove(n)
        done.add(n)

    for n in project["modules"]:
        visit(n)
    if complete:
        require(
            set(constraints) == set(selected),
            "Unexpected or missing dependency in lock",
        )
        for n, specs in constraints.items():
            require(
                all(matches(selected[n]["version"], c) for c in specs),
                f"Conflicting pin for {n}",
            )
    return constraints


def resolve(project, index):
    """Highest compatible stable versions first, backtracking across shared requirements."""
    manifest(project)
    packages = catalog(index)["packages"]
    budget = 10000

    def solve(chosen):
        nonlocal budget
        budget -= 1
        require(budget >= 0, "Resolution limit reached. Narrow the requested versions.")
        try:
            needed = closure(project, chosen, complete=False)
        except Invalid:
            return None
        for n in chosen:
            if not all(matches(chosen[n]["version"], rule) for rule in needed[n]):
                return None
        pending = sorted(set(needed) - set(chosen))
        if not pending:
            return chosen
        n = pending[0]
        for candidate in sorted(
            packages.get(n, []), key=lambda r: version(r["version"]), reverse=True
        ):
            if all(matches(candidate["version"], rule) for rule in needed[n]):
                answer = solve({**chosen, n: candidate})
                if answer is not None:
                    return answer
        return None

    answer = solve({})
    require(
        answer,
        "No compatible set of releases. Check dependencies, cycles and requested versions.",
    )
    return {"format": 1, "manifest": digest(encoded(project)), "packages": answer}


def validate(project, lock):
    manifest(project)
    require(
        isinstance(lock, dict)
        and set(lock) == {"format", "manifest", "packages"}
        and lock["format"] == 1
        and lock["manifest"] == digest(encoded(project)),
        "agent.json changed. Review a new lock.",
    )
    selected = lock["packages"]
    require(isinstance(selected, dict) and len(selected) <= 64, "Invalid lock")
    for name, item in selected.items():
        require(ID.fullmatch(name), "Invalid locked module")
        release(item)
    closure(project, selected, complete=True)
    return lock


def github(route):
    """Use the user's existing GitHub access, never ACS or a package-supplied URL."""
    result = subprocess.run(
        ["gh", "api", "--hostname", "github.com", "--method", "GET", route],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=40,
        cwd=Path.home(),
    )
    require(
        result.returncode == 0,
        "GitHub access denied or source unavailable: " + route.split("?")[0],
    )
    return json.loads(result.stdout)


def fetch(item):
    repo = item["repository"]
    meta = github("repos/" + repo)
    require(
        meta.get("id") == item["repositoryId"]
        and meta.get("full_name", "").lower() == repo.lower()
        and not meta.get("archived")
        and not meta.get("disabled"),
        f"Repository moved, retired or mismatched: {repo}",
    )
    file = github(f"repos/{repo}/contents/{item['path']}?ref={item['commit']}")
    require(
        isinstance(file, dict)
        and file.get("type") == "file"
        and file.get("encoding") == "base64"
        and file.get("path") == item["path"]
        and file.get("size", MAX + 1) <= MAX,
        "Expected a small GitHub document",
    )
    try:
        data = base64.b64decode(file["content"].replace("\n", ""), validate=True)
    except (binascii.Error, KeyError) as exc:
        raise Invalid("Missing GitHub document bytes") from exc
    require(len(data) == file["size"], "Incomplete document")
    return data


def build(sources, loader=fetch):
    """For the catalog owner only. Byte hashes are computed from pinned upstream files."""
    packages = catalog(sources, locked=False)["packages"]
    result = {}
    for name, rows in packages.items():
        result[name] = []
        for item in rows:
            blob = loader(item)
            require(blob and len(blob) <= MAX, "Invalid package size")
            blob.decode()
            result[name].append(dict(item, sha256=digest(blob)))
    return catalog({"format": 1, "packages": result})


def sync(project, lock, cache, *, offline=False, loader=fetch):
    validate(project, lock)
    result = {}
    for name, item in sorted(lock["packages"].items()):
        path = cache / item["sha256"]
        if path.exists():
            data = read(path)
        else:
            require(not offline, "Offline cache miss: " + name)
            data = loader(item)
            require(
                data and len(data) <= MAX and digest(data) == item["sha256"],
                "Wrong digest: " + name,
            )
            data.decode()
            try:
                write(path, data)
            except FileExistsError:
                pass  # A simultaneous install may have completed first.
            data = read(path)
        require(digest(data) == item["sha256"], "Cache verification failed: " + name)
        result[name] = data.decode()
    return result
