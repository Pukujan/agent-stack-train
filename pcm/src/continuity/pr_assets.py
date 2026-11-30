"""Pictures for a pull request, kept on the repository's own `pr-assets/<number>` branch.

An adopter's browser tests save screenshots (and, when the issue has plain
steps, a `verdict.json` of how each step went). The capture runs without
secrets, because it runs the pull request's code. A separate, trusted workflow
then checks the files here, commits them to `pr-assets/<number>` under the
head commit's folder, and links them by commit-pinned URLs, so a picture never
changes after it is posted and needs no outside storage.

The files came from untrusted code. Only real images pass (read from their
first bytes, not their names), with a size and count limit, under safe names.

`STORAGE_BACKENDS` is the hook for a private-repository store; only the
branch store is built.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .pr_issue import safe

MAX_FILES = 40
MAX_BYTES = 5 * 1024 * 1024
MAX_TOTAL = 40 * 1024 * 1024
SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"\xff\xd8\xff", ".jpg"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
)
SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
STORAGE_BACKENDS = {
    "branch": "commits pictures to pr-assets/<number> in this repository (built)",
    "octo-files": "a private file store for private repositories (not built; see issue #134)",
}
VISUALS_MARKER = "<!-- continuity:pr-visuals -->"


@dataclass
class Capture:
    images: list[tuple[str, Path]] = field(default_factory=list)  # (safe name, source)
    rejected: list[str] = field(default_factory=list)
    verdict: list[dict[str, Any]] | None = None


def image_suffix(head: bytes) -> str | None:
    for signature, suffix in SIGNATURES:
        if head.startswith(signature):
            return suffix
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    return None


def safe_name(name: str, suffix: str) -> str:
    stem = SAFE_NAME_RE.sub("-", Path(name).stem).strip("-.")[:60] or "picture"
    return f"{stem}{suffix}"


def validate_capture(folder: Path) -> Capture:
    """Accept real images from a capture folder; read its verdict.json if there is one."""
    capture = Capture()
    total = 0
    used: set[str] = set()
    root = folder.resolve()
    for path in sorted(folder.rglob("*")):
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            capture.rejected.append(f"{path.name}: a link, not a file")
            continue
        if not path.is_file() or path.name == "verdict.json":
            continue
        size = path.stat().st_size
        with path.open("rb") as handle:
            suffix = image_suffix(handle.read(16))
        if suffix is None:
            capture.rejected.append(f"{path.name}: not a PNG, JPEG, GIF or WebP picture")
            continue
        if size > MAX_BYTES:
            capture.rejected.append(f"{path.name}: larger than {MAX_BYTES // (1024 * 1024)} MB")
            continue
        if len(capture.images) >= MAX_FILES or total + size > MAX_TOTAL:
            capture.rejected.append(f"{path.name}: over the limit of {MAX_FILES} pictures or 40 MB in all")
            continue
        name = safe_name(path.name, suffix)
        base, n = name, 2
        while name in used:
            name = f"{Path(base).stem}-{n}{suffix}"
            n += 1
        used.add(name)
        capture.images.append((name, path))
        total += size
    verdict_path = folder / "verdict.json"
    if verdict_path.is_file() and not verdict_path.is_symlink() and verdict_path.stat().st_size < 200_000:
        try:
            raw = json.loads(verdict_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            capture.rejected.append("verdict.json: not readable JSON")
        else:
            capture.verdict = _clean_verdict(raw, {Path(src).name: name for name, src in capture.images})
    return capture


def _clean_verdict(raw: Any, names: dict[str, str]) -> list[dict[str, Any]] | None:
    steps = raw.get("steps") if isinstance(raw, dict) else raw
    if not isinstance(steps, list):
        return None
    cleaned = []
    for step in steps[:30]:
        if not isinstance(step, dict):
            continue
        result = str(step.get("result", "")).lower()
        entry: dict[str, Any] = {
            "step": str(step.get("step", ""))[:200],
            "result": result if result in {"pass", "fail", "skip"} else "fail",
        }
        if step.get("note"):
            entry["note"] = str(step["note"])[:200]
        shot = Path(str(step.get("screenshot", ""))).name
        if shot in names:
            entry["picture"] = names[shot]
        cleaned.append(entry)
    return cleaned


def asset_url(repo: str, asset_commit: str, folder: str, name: str) -> str:
    return f"https://github.com/{repo}/blob/{asset_commit}/{folder}/{name}?raw=true"


def _pairs(names: list[str]) -> tuple[list[tuple[str, str, str]], list[str]]:
    """Pictures named before-X and after-X (or X-before, X-after) side by side; the rest alone."""
    def key(name: str, word: str) -> str | None:
        stem = Path(name).stem.lower()
        for pattern in (rf"^{word}[-_.](.+)$", rf"^(.+)[-_.]{word}$"):
            match = re.match(pattern, stem)
            if match:
                return match.group(1)
        return None

    before = {key(n, "before"): n for n in names if key(n, "before")}
    after = {key(n, "after"): n for n in names if key(n, "after")}
    pairs = [(k, before[k], after[k]) for k in before if k in after and k is not None]
    paired = {n for _, b, a in pairs for n in (b, a)}
    return pairs, [n for n in names if n not in paired]


def render_visuals_comment(repo: str, asset_commit: str, folder: str, head_sha: str,
                           capture: Capture) -> str:
    names = [name for name, _ in capture.images]
    lines = [
        VISUALS_MARKER,
        "## Screens from this change",
        "",
        (f"Taken by this repository's own browser tests on commit `{head_sha[:7]}` and stored on its "
         "`pr-assets` branch, so the pictures don't change after they're posted."),
    ]
    pairs, alone = _pairs(names)
    if pairs:
        lines += ["", "| Screen | Before | Now |", "| --- | --- | --- |"]
        for key, before, after in pairs:
            lines.append(f"| {safe(key, 40)} | ![before]({asset_url(repo, asset_commit, folder, before)}) "
                         f"| ![now]({asset_url(repo, asset_commit, folder, after)}) |")
    for name in alone:
        url = asset_url(repo, asset_commit, folder, name)
        lines += ["", f"**{safe(Path(name).stem, 60)}**", "", f"![{Path(name).stem}]({url})"]
    if capture.verdict:
        lines += ["", "### The issue's plain steps, run by the tests", "",
                  "| Step | Result | Screen |", "| --- | --- | --- |"]
        for i, step in enumerate(capture.verdict, 1):
            result = {"pass": "worked", "skip": "skipped"}.get(step["result"], "**did not work**")
            note = f" {safe(step['note'], 80)}" if step.get("note") else ""
            shot = (f"![step {i}]({asset_url(repo, asset_commit, folder, step['picture'])})"
                    if step.get("picture") else "")
            lines.append(f"| {i}. {safe(step['step'], 90)} | {result}{note} | {shot} |")
    if not names and not capture.verdict:
        lines += ["", "The tests produced no pictures for this commit."]
    if capture.rejected:
        lines += ["", "<details>", "<summary>Files that were not published</summary>", ""]
        lines += [f"- {safe(item, 100)}" for item in capture.rejected[:20]]
        lines += ["", "</details>"]
    return "\n".join(lines) + "\n"
