"""Trusted catalog I/O and local update reports. No project scanning without explicit paths."""

from __future__ import annotations

from datetime import datetime, timezone
from html import escape
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

from automation import locked
from modules import (
    MAX,
    Invalid,
    catalog,
    digest,
    parse,
    read,
    require,
    resolve,
    version,
)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise Invalid("Catalog redirects are not allowed")


def get_index(source, expected=None):
    if "://" not in source:
        value = read(Path(source))
    else:
        url = urlsplit(source)
        require(
            url.scheme == "https"
            or (url.scheme == "http" and url.hostname in ("127.0.0.1", "::1")),
            "Use HTTPS or loopback HTTP",
        )
        require(
            url.hostname
            and not url.username
            and not url.password
            and not url.query
            and not url.fragment,
            "Specify a catalog URL without credentials or parameters",
        )
        require(
            expected, "Provide the trusted remote catalog digest with --catalog-sha256"
        )
        with build_opener(ProxyHandler({}), NoRedirect()).open(
            source, timeout=10
        ) as response:
            value = response.read(MAX + 1)
    if expected:
        require(digest(value) == expected, "Catalog digest mismatch")
    return catalog(parse(value))


def listed(lock, index):
    for name, row in lock["packages"].items():
        require(
            row in index["packages"].get(name, []),
            f"Unrecognized or changed release: {name}",
        )


def compare(old, new):
    previous = old.get("packages", {})
    result = []
    for name, row in new["packages"].items():
        existing = previous.get(name)
        if existing == row:
            continue
        if existing:
            require(
                row["repositoryId"] == existing["repositoryId"],
                "Unexpected publisher change",
            )
            require(
                version(row["version"]) > version(existing["version"]),
                f"Refusing downgrade or redefinition of {name}. Restore a reviewed Git revision.",
            )
        result.append(
            {
                "module": name,
                "from": existing["version"] if existing else None,
                "to": row["version"],
            }
        )
    for name in previous.keys() - new["packages"].keys():
        result.append({"module": name, "from": previous[name]["version"], "to": None})
    return result


def inventory(projects, index):
    summary = []
    for root in projects:
        name = root.name
        try:
            project, lock = locked(root)
            listed(lock, index)
            proposal = resolve(project, index)
            changes = compare(lock, proposal)
            summary.append(
                {
                    "project": name,
                    "status": "Update available" if changes else "Current",
                    "versions": {n: r["version"] for n, r in lock["packages"].items()},
                    "changes": changes,
                }
            )
        except (ValueError, OSError, RecursionError):
            summary.append(
                {
                    "project": name,
                    "status": "Needs review",
                    "versions": {},
                    "changes": [],
                }
            )
    return {
        "checked": datetime.now(timezone.utc).strftime("%d %b %Y at %H:%M UTC"),
        "projects": summary,
    }


def dashboard(report, index):
    rows = []
    for project in report["projects"]:
        changes = {v["module"]: v for v in project["changes"]}
        modules = []
        for name, v in project["versions"].items():
            target = changes.get(name)
            modules.append(
                f"{name} <b>{v}</b>"
                + (" → " + (target["to"] or "removed") if target else "")
            )
        modules.extend(
            c["module"] + " → " + c["to"] for c in changes.values() if not c["from"]
        )
        rows.append(
            '<tr><th scope="row">'
            + escape(project["project"])
            + "</th><td>"
            + "<br>".join(escape(m) if "<b>" not in m else m for m in modules)
            + "</td><td>"
            + project["status"]
            + "</td></tr>"
        )
    packages = "".join(
        f"<li><strong>{escape(n)}</strong> {len(entries)} {'release' if len(entries) == 1 else 'releases'}</li>"
        for n, entries in sorted(index["packages"].items())
    )
    return f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>Agent Modules | Projects</title>
<style>body{{max-width:900px;margin:6vh auto;padding:0 5%;font:16px/1.55 system-ui;color:#1d1a4a}}
h1{{font:italic 900 clamp(2.4rem,6vw,4rem)/1 'Avenir Next',system-ui;letter-spacing:-.055em;margin:.35em 0}}
p{{color:#535170}}table{{border-collapse:collapse;width:100%;text-align:left}}
th,td{{padding:16px 10px;border-bottom:1px solid #dcdbea;overflow-wrap:anywhere}}thead{{background:#efeeff}}
ul{{padding:0;list-style:none}}li{{padding:6px 0}}strong{{margin-right:10px}}
@media(max-width:600px){{thead{{display:none}}td,th{{border:0;display:block;padding:3px 0}}th{{margin-top:20px}}
td:last-child{{border-bottom:1px solid #dcdbea;padding-bottom:10px;color:#5340bd}}}}</style>
<b>AGENT MODULES</b><h1>Project updates</h1><p>Checked {report["checked"]}. Versions come from project locks.
An arrow shows a proposed change. Nothing updates automatically.</p>
<table><thead><tr><th>Project</th><th>Locked versions</th><th>Catalog check</th></tr></thead>
<tbody>{"".join(rows)}</tbody></table><h2>Available guidance</h2><ul>{packages}</ul></html>"""
