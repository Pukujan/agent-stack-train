"""Suggest project guidance and create a new manifest/lock pair after review."""

from __future__ import annotations

from modules import digest, encoded, read, require, resolve, version, write

# Only include guidance requested by the caller. Dependencies are resolved separately.
ROUTES = {
    "github-writing": ("writingTask", "reviewTask"),
    "handoff": ("handoffTask",),
    "issue-form": ("issueTask",),
    "studio-ux": ("designTask",),
    "visual-review": ("uiChanged", "reviewTask"),
}


def starter(names, index):
    packages = index["packages"]
    require(names and len(set(names)) == len(names), "Select unique modules")
    project = {"modules": {}, "automation": {}}
    for name in sorted(names):
        require(
            name in ROUTES, f"No default routes for {name}. Review agent.json manually."
        )
        require(
            name in packages,
            f"{name} is missing from this catalog. No substitute selected.",
        )
        releases = packages[name]
        latest = max(releases, key=lambda row: version(row["version"]))
        project["modules"][name] = "^" + latest["version"]
        for event in ROUTES[name]:
            project["automation"].setdefault(event, []).append(name)
    return project, resolve(project, index)


def initialize(root, names, index, acceptance):
    """Bind consent to one directory, one selection and its exact resolution."""
    require(root.is_dir(), "Choose an existing project directory")
    project, lock = starter(names, index)
    target, pinned = root / "agent.json", root / "agent.lock"
    result = {"project": str(root), "manifest": project, "lock": lock}
    fingerprint = digest(encoded(result))
    result.update(proposal=fingerprint, written=False)
    if acceptance:
        require(
            acceptance == fingerprint, "Project or proposal changed. Preview again."
        )
    raw, frozen = encoded(project), encoded(lock)
    if target.is_symlink() or pinned.is_symlink() or target.exists() or pinned.exists():
        require(
            target.is_file()
            and pinned.is_file()
            and read(target) == raw
            and read(pinned) == frozen,
            "Existing project files. Preserve them and follow the existing project path in AGENTS.md.",
        )
        return dict(result, status="already configured")
    if not acceptance:
        return dict(result, status="preview")
    # Neither write replaces existing files. A competing initializer must retry.
    write(target, raw)
    created = target.stat()
    try:
        write(pinned, frozen)
    except OSError:
        if target.exists() and target.lstat() == created and read(target) == raw:
            target.unlink()
        raise
    return dict(result, status="created", written=True)
