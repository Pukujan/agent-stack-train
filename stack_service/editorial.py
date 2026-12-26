"""Draft-only Command Center context. Task text is used only for local routing."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .key_broker import scrub_secret_variants
from .workspace_store import VALID_ROLES, ValidationError, normalize_org_id, normalize_repo


_STORY_PACK = "https://content.design-bakery.com/api/editorial/story-pack"
_SITES = {"design-bakery", "nyc-map-agent", "octo", "owlswift"}
_PUBLIC_FORMAT = re.compile(
    r"\b(?:articles?|blog(?: posts?)?|editorial|release notes?|newsletters?|recaps?|"
    r"(?:public|marketing|website|landing page|homepage|social(?: media)?) copy|"
    r"(?:social(?: media)?|linkedin|instagram|launch) posts?|video scripts?|press releases?|tweets?|"
    r"(?:product|customer|launch|release) (?:announcements?|updates?))\b", re.I
)
_WRITING = re.compile(
    r"\b(?:write|rewrite|draft|compose|word|edit|revise|polish|shorten|share|post|"
    r"publish|turn|make|create|prepare|put together|help)\b.{0,100}?"
    r"\b(?:posts?(?!\s+/)|copy|stories|story|announcement|linkedin|social media|instagram|"
    r"(?:short |public |project )update|"
    r"(?:to|for) (?:our |the )?(?:readers|customers|users|audience))\b|"
    r"\b(?:announce|tell (?:our |the )?(?:readers|customers|users|audience))\b", re.I
)


def wants_editorial(query: str) -> bool:
    """Recognize ordinary writing requests without requiring a command or skill name."""
    text = " ".join(query.split())
    return bool(_PUBLIC_FORMAT.search(text) or _WRITING.search(text))


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Ambiguous editorial mapping")
    return result


def _valid(project: Any) -> bool:
    if not isinstance(project, dict) or set(project) != {"site", "slug", "vault_item", "roles", "source_hosts"}:
        return False
    roles, hosts = project["roles"], project["source_hosts"]
    return bool(
        isinstance(project["site"], str) and project["site"] in _SITES
        and isinstance(project["slug"], str)
        and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,159}", project["slug"])
        and isinstance(project["vault_item"], str)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", project["vault_item"])
        and isinstance(roles, list) and roles
        and all(isinstance(r, str) and r in VALID_ROLES for r in roles)
        and isinstance(hosts, list) and hosts
        and all(isinstance(h, str) and re.fullmatch(
            r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", h
        ) and not h.endswith((".local", ".localhost", ".internal")) for h in hosts)
    )


def _story_pack(project: dict[str, Any]) -> dict[str, Any]:
    # No user text, repository contents or GitHub metadata leaves ACS here.
    payload = {"slug": project["slug"], "sites": [project["site"]], "storyMode": "spotlight", "ragTopK": 1}
    response = subprocess.run(
        [str(Path.home() / ".local/bin/octo-vault"), "proxy", project["vault_item"],
         "POST", _STORY_PACK, "--data", json.dumps(payload)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        timeout=8, check=True,
    )
    body = json.loads(response.stdout, object_pairs_hook=_unique)
    if not isinstance(body, dict) or body.get("ok") is not True or not isinstance(body.get("pack"), dict):
        raise ValueError("Invalid story pack")
    return body["pack"]


def _safe_text(text: str) -> bool:
    return "octo_tmp_" not in text and scrub_secret_variants(text) == text


def _excerpt(value: Any) -> str:
    if not isinstance(value, str) or re.search(r"(?i)://|www\.|@|[<>]|\]\(", value):
        return ""
    text = " ".join(value.split())
    if not _safe_text(text):
        return ""
    return text if len(text) <= 240 else text[:239].rsplit(" ", 1)[0] + "…"


def _sources(moment: dict[str, Any], backstage: Any, hosts: list[str]) -> list[str]:
    verified = backstage.get("verifiedUrls") if isinstance(backstage, dict) else None
    sources = moment.get("sources")
    if not isinstance(verified, list) or not isinstance(sources, list):
        return []
    urls = []
    for entry in sources:
        url = entry.get("url") if isinstance(entry, dict) else None
        if not isinstance(url, str) or url not in verified or url in urls or len(url) > 320:
            continue
        if not re.fullmatch(r"https://[A-Za-z0-9.-]+(?:/[A-Za-z0-9._~/-]*)?", url):
            continue
        if urlsplit(url).hostname in hosts and _safe_text(url):
            urls.append(url)
        if len(urls) == 3:
            break
    return urls


def editorial_context(repo: str, query: str, *, live: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Use a trusted live access result and the server's explicit project mapping only."""
    if not wants_editorial(query):
        return None
    result = {
        "status": "denied",
        "guidance": [
            "Draft only. Verify each claim against its source. Never imply attendance or publish.",
            "Lead with what changed for the reader. Use concrete details and plain language.",
        ],
        "facts": [],
        "sources": [],
    }
    if not isinstance(live, dict) or live.get("allowed") is not True:
        return result
    try:
        org = normalize_org_id(live.get("org_id"))
        repo = normalize_repo(repo)
    except ValidationError:
        return result
    if org != live["org_id"] or repo != live.get("repo"):
        return result
    try:
        projects = json.loads(os.environ.get("ACS_EDITORIAL_PROJECTS") or "{}", object_pairs_hook=_unique)
        key = f"{org}:{repo}"
        if not isinstance(projects, dict):
            raise ValueError("Expected project map")
        if key not in projects:
            return {**result, "status": "unconfigured"}
        project = projects[key]
        if not _valid(project) or live.get("role") not in project["roles"]:
            return result
        pack = _story_pack(project)
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        return {**result, "status": "unavailable"}

    site, moment, sites = project["site"], pack.get("moment"), pack.get("sites")
    if moment is None:
        return {**result, "status": "empty"}
    if (pack.get("storyMode") != "spotlight" or not isinstance(moment, dict)
            or moment.get("slug") != project["slug"] or moment.get("project_id") != site
            or not isinstance(sites, dict) or not isinstance(sites.get(site), dict)):
        return result
    brief = sites[site]
    guidance = result["guidance"]
    if site == "design-bakery":
        guidance.append("Write in first-person singular. Use “I” and avoid hype.")
    for field, label in (("reader", "Reader"), ("angle", "Angle"), ("voiceFromBrandGuide", "Voice")):
        if text := _excerpt(brief.get(field)):
            guidance.append(f"[{label}] {text}")
    sources = _sources(moment, pack.get("backstage"), project["source_hosts"])
    facts = [text for field in ("title", "summary") if (text := _excerpt(moment.get(field)))]
    if not sources or not facts:
        return {**result, "status": "empty"}
    return {**result, "status": "ok", "site": site, "facts": facts, "sources": sources}
