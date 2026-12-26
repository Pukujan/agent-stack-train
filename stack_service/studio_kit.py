"""Read-only Studio Kit resource loader and compact rule matcher.

Exposes curated UX, content, and brand resources from a mounted or configured
``studio-kit`` directory through MCP Resources and compact ``stack_start_task``
guidance without blowing the session startup token budget.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

_STATIC_RESOURCES: tuple[tuple[str, str, str, str, str], ...] = (
    ("studio-kit://marketing/skill", "marketing/SKILL.md", "Marketing", "Brand and campaign craft.", "text/markdown"),
    ("studio-kit://ux/examples", "ux/exemplars/README.md", "UX examples", "Review status and references.", "text/markdown"),
    *(
        (f"studio-kit://ux/examples/{slug}", f"ux/exemplars/{slug}/NOTES.md",
         f"{slug} design notes", "Reviewed examples. Use as references only.", "text/markdown")
        for slug in ("octo", "nyc-map-agent", "design-bakery")
    ),
    (
        "studio-kit://ux/skill",
        "ux/SKILL.md",
        "Studio Kit UX Skill",
        "Core product UX and visual craft workflow guide.",
        "text/markdown",
    ),
    (
        "studio-kit://ux/rules",
        "ux/rules.json",
        "Studio Kit UX Rules",
        "Structured UI copy, layout, form, and interaction rules.",
        "application/json",
    ),
    (
        "studio-kit://ux/patterns",
        "ux/patterns.json",
        "Studio Kit UX Patterns",
        "Reusable interface pattern definitions and exemplars.",
        "application/json",
    ),
    (
        "studio-kit://ux/screens",
        "ux/screens.json",
        "Studio Kit Screens",
        "Screen structure and template rules.",
        "application/json",
    ),
    (
        "studio-kit://content/skill",
        "content/SKILL.md",
        "Studio Kit Content Skill",
        "Learning-content and curriculum writing rules.",
        "text/markdown",
    ),
)

_BRAND_EXTENSIONS = frozenset({".md", ".json"})


def resolve_studio_kit_dir(override: str | Path | None = None) -> Path | None:
    """Return the readable Studio Kit root directory, or ``None`` if unavailable."""
    if override is not None:
        candidate = Path(override).expanduser()
        return candidate if candidate.is_dir() else None

    env_dir = os.environ.get("STUDIO_KIT_DIR", "").strip()
    if env_dir:
        candidate = Path(env_dir).expanduser()
        if candidate.is_dir():
            return candidate

    default_mount = Path("/studio-kit")
    if default_mount.is_dir():
        return default_mount
    return None


def _brand_files(base: Path) -> list[Path]:
    brands_dir = base / "shared" / "brands"
    if not brands_dir.is_dir():
        return []
    resolved_brands = brands_dir.resolve()
    if not resolved_brands.is_relative_to(base.resolve()):
        return []
    files: list[Path] = []
    for entry in sorted(brands_dir.iterdir(), key=lambda p: p.name):
        if entry.suffix.lower() not in _BRAND_EXTENSIONS or not entry.is_file():
            continue
        if entry.resolve().is_relative_to(resolved_brands):
            files.append(entry)
    return files


def list_studio_kit_resources(base_dir: str | Path | None = None) -> list[dict[str, str]]:
    """List available MCP Resource descriptors from Studio Kit."""
    base = resolve_studio_kit_dir(base_dir)
    if base is None:
        return []

    resolved_base = base.resolve()
    items: list[dict[str, str]] = []
    for uri, rel_path, name, description, mime_type in _STATIC_RESOURCES:
        target = base / rel_path
        if target.is_file() and target.resolve().is_relative_to(resolved_base):
            items.append(
                {
                    "uri": uri,
                    "name": name,
                    "description": description,
                    "mimeType": mime_type,
                }
            )

    for brand_file in _brand_files(base):
        mime = "application/json" if brand_file.suffix.lower() == ".json" else "text/markdown"
        items.append(
            {
                "uri": f"studio-kit://brands/{brand_file.name}",
                "name": f"Studio Kit Brand: {brand_file.name}",
                "description": f"Shared brand token/config file ({brand_file.name}).",
                "mimeType": mime,
            }
        )
    return items


def read_studio_kit_resource(uri: str, base_dir: str | Path | None = None) -> dict[str, str]:
    """Read one Studio Kit MCP Resource safely (blocks path traversal)."""
    if not isinstance(uri, str) or not uri.startswith("studio-kit://"):
        raise KeyError(f"Unknown Studio Kit resource: {uri}")

    base = resolve_studio_kit_dir(base_dir)
    if base is None:
        raise KeyError("Studio Kit is not configured on this server")
    resolved_base = base.resolve()

    for static_uri, rel_path, _, _, mime_type in _STATIC_RESOURCES:
        if uri == static_uri:
            target = (base / rel_path).resolve()
            if not target.is_relative_to(resolved_base) or not target.is_file():
                raise KeyError(f"Studio Kit resource missing: {uri}")
            return {"uri": uri, "mimeType": mime_type, "text": target.read_text(encoding="utf-8")}

    brand_prefix = "studio-kit://brands/"
    if uri.startswith(brand_prefix):
        filename = uri[len(brand_prefix) :]
        if (
            not filename
            or "/" in filename
            or "\\" in filename
            or ".." in filename
            or Path(filename).name != filename
        ):
            raise ValueError(f"Invalid Studio Kit brand resource path: {uri}")
        if Path(filename).suffix.lower() not in _BRAND_EXTENSIONS:
            raise KeyError(f"Unsupported Studio Kit brand resource: {uri}")
        brands_dir = (base / "shared" / "brands").resolve()
        target = (brands_dir / filename).resolve()
        if not brands_dir.is_relative_to(resolved_base) or not target.is_relative_to(brands_dir) or not target.is_file():
            raise KeyError(f"Studio Kit brand resource not found: {uri}")
        mime_type = "application/json" if target.suffix.lower() == ".json" else "text/markdown"
        return {"uri": uri, "mimeType": mime_type, "text": target.read_text(encoding="utf-8")}

    raise KeyError(f"Unknown Studio Kit resource: {uri}")


def _truncate(text: str, limit: int = 140) -> str:
    clean = " ".join((text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: max(0, limit - 3)].rstrip() + "..."


def _extract_rules(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [r for r in raw if isinstance(r, dict)]
    if isinstance(raw, dict):
        nested = raw.get("rules")
        if isinstance(nested, list):
            return [r for r in nested if isinstance(r, dict)]
    return []


def _usable_rules(base: Path) -> list[dict[str, Any]]:
    try:
        if not read_studio_kit_resource("studio-kit://ux/skill", base)["text"].strip():
            return []
        raw = read_studio_kit_resource("studio-kit://ux/rules", base)["text"]
        return [item for item in _extract_rules(json.loads(raw))
                if any(item.get(k) for k in ("instead", "summary", "rule", "never"))]
    except (OSError, ValueError, KeyError):
        return []


def studio_kit_ready(base_dir: str | Path | None = None) -> bool:
    base = resolve_studio_kit_dir(base_dir)
    return bool(base and _usable_rules(base))


def workflow_routes(query: str, kit: dict[str, Any]) -> dict[str, str]:
    """Select the relevant discipline. Routing an editorial draft never grants a publishing role."""
    routes = {"continuity": "PCM", "issue": "OIO", "github_writing": "CGM"}
    text = query.casefold()
    if re.search(r"\b(?:design|dashboard|interface|ui|ux|form|charts?|branding|layout|mobile|screen|website|homepage)\b", text):
        routes["design"] = "studio-ux" if kit["available"] else "unavailable"
    from .editorial import wants_editorial
    if wants_editorial(query):
        routes["editorial"] = "command-center-editorial (draft only)"
        routes["brand"] = "studio-kit://marketing/skill" if "studio-kit://marketing/skill" in kit["resources"] else "unavailable"
    if re.search(r"\b(?:lesson|curriculum|tutorial|course|quiz)\b", text):
        routes["learning"] = "studio-kit://content/skill" if "studio-kit://content/skill" in kit["resources"] else "unavailable"
    return routes


def match_studio_kit_rules(
    query: str,
    *,
    base_dir: str | Path | None = None,
    limit: int = 3,
) -> dict[str, Any]:
    """Return compact UX rule matches + Studio Kit resource URIs for ``stack_start_task``."""
    base = resolve_studio_kit_dir(base_dir)
    if base is None:
        return {"available": False, "resources": [], "matched_rules": []}

    resources = [item["uri"] for item in list_studio_kit_resources(base)]
    rules = _usable_rules(base)
    if not rules:
        return {"available": False, "resources": resources, "matched_rules": []}
    tokens = [tok for tok in re.findall(r"[a-z0-9]{3,}", (query or "").lower())]

    scored: list[tuple[int, int, dict[str, Any]]] = []
    for idx, rule in enumerate(rules):
        searchable = " ".join(
            str(rule.get(k) or "")
            for k in ("id", "category", "principle", "title", "never", "instead", "summary", "rule")
        ).lower()
        score = sum(1 for tok in tokens if tok in searchable)
        scored.append((score, -idx, rule))

    scored.sort(reverse=True)
    resources.sort(key=lambda uri: (uri not in ("studio-kit://ux/skill", "studio-kit://ux/rules"),
                                    uri != "studio-kit://ux/examples"))
    selected = [item[2] for item in scored[: max(0, limit)]]
    references = []
    if re.search(r"\b(?:dashboards?|charts?|design|interface|ui|ux|homepage|website|mobile|layout|branding|map)\b", query, re.I):
        examples = [uri for uri in resources if uri.startswith("studio-kit://ux/examples/")]
        priority = "nyc-map-agent" if re.search(r"\b(?:map|nyc|transit)\b", query, re.I) else "octo"
        for uri in sorted(examples, key=lambda x: not x.endswith("/" + priority)):
            try:
                text = read_studio_kit_resource(uri, base)["text"].strip()
            except (OSError, KeyError, ValueError):
                continue
            if text:
                references.append({"uri": uri, "notes": _truncate(text, 300)})
            if len(references) == 2:
                break
    compact: list[dict[str, str]] = []
    for rule in selected:
        guidance = str(rule.get("instead") or rule.get("summary") or rule.get("rule") or rule.get("never") or "")
        compact.append(
            {
                "id": str(rule.get("id") or "rule"),
                "category": str(rule.get("category") or rule.get("principle") or ""),
                "guidance": _truncate(guidance, 140),
            }
        )

    return {
        "available": True,
        "resources": resources,
        "matched_rules": compact,
        **({"references": references} if references else {}),
    }
