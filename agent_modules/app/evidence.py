"""Assemble known screenshots without executing a project's app or tests."""

import struct
from base64 import b64encode
from zlib import crc32

from modules import read, require


def dimensions(png):
    require(png.startswith(b"\x89PNG\r\n\x1a\n"), "Expected PNG")
    offset, size, content = 8, None, False
    while offset + 12 <= len(png):
        count, kind = struct.unpack_from(">I4s", png, offset)
        end = offset + 8 + count
        require(end + 4 <= len(png), "Truncated PNG")
        require(
            crc32(png[offset + 4 : end]) == struct.unpack_from(">I", png, end)[0],
            "Bad PNG checksum",
        )
        if size is None:
            require(kind == b"IHDR" and count == 13, "Missing PNG header")
            size = struct.unpack_from(">II", png, offset + 8)
            require(min(size) > 0 and max(size) <= 8192, "Unsupported image size")
        elif kind == b"IDAT" and count:
            content = True
        elif kind == b"IEND":
            require(count == 0 and content and end + 4 == len(png), "Incomplete PNG")
            return size
        offset = end + 4
    raise ValueError("Missing PNG end")


def comparison(root, lock):
    require("visual-review" in lock["packages"], "Enable visual-review first")
    folder = root / "evidence"
    require(
        folder.is_dir() and not folder.is_symlink(), "Expected an evidence directory"
    )
    groups = []
    for device in ("mobile", "desktop"):
        pair = [read(folder / f"{state}-{device}.png") for state in ("before", "after")]
        require(pair[0] != pair[1], "Pictures must differ")
        w, h = dimensions(pair[0])
        require(dimensions(pair[1]) == (w, h), "Use the same viewport for each pair")
        images = "".join(
            f'<figure><figcaption>{label}</figcaption><img alt="{device} dashboard, {label.lower()}" '
            f'width="{w}" height="{h}" src="data:image/png;base64,{b64encode(img).decode()}"></figure>'
            for label, img in zip(("Before", "After"), pair)
        )
        groups.append(
            f'<section class="{device}"><h2>{device.capitalize()} · {w} × {h}</h2>'
            f"<div>{images}</div></section>"
        )
    return f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none';img-src data:;style-src 'unsafe-inline'">
<title>Before and after | Agent Modules</title>
<style>body{{font:16px/1.5 system-ui;color:#1d1a4a;margin:4vh auto;padding:0 4%;max-width:1200px}}
header,.mobile{{max-width:800px;margin:auto}}h1{{font:italic 900 clamp(2rem,6vw,3.5rem)/1 "Avenir Next",system-ui;letter-spacing:-.04em;margin:12px 0}}
h2{{border-top:1px solid #dddcee;margin:32px 0 12px;padding-top:18px;font-size:19px}}p{{color:#545173}}
div{{display:grid;grid-template-columns:1fr 1fr;gap:16px}}figure{{margin:0}}figcaption{{font-weight:650;margin-bottom:8px}}
img{{display:block;width:100%;height:auto;outline:1px solid #dddcee;border-radius:12px}}
@media(max-width:670px){{div{{grid-template-columns:1fr}}}}@media print{{section{{break-inside:avoid}}}}</style>
<header><b>AGENT MODULES / VISUAL REVIEW</b><h1>Before and after</h1>
<p>Each pair uses the same screen size and different PNG files. A person still needs to judge the change.</p></header>
{"".join(groups)}</html>"""
