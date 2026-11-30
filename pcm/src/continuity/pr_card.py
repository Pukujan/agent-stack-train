"""Check the plain card at the top of a pull request, and that it shows something.

The card is a short table a person who never reads code can act on: what
changed and why (the sentence above the table), who opened it and in what
role, whether a person or an agent wrote it and with which model, what is
proven, assumed and not done, what feedback the author wants, and the issue it
answers. Below it the pull request shows the change: a picture, a recording, a
diagram or a table, sized to the change.

Everything here is a warning. A warning never fails a check; it tells the
author, in plain words, what a reader will miss. A contributor's text is read
as data and is never run or followed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
FENCE_RE = re.compile(r"^(```|~~~)(?P<lang>[^\n`]*)\n(?P<body>.*?)^\1[ \t]*$", re.DOTALL | re.MULTILINE)
TABLE_ROW_RE = re.compile(r"^\s*\|.*\|\s*$")
TABLE_SEPARATOR_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")
IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)\s]+[^)]*\)|<img\s[^>]*src=", re.IGNORECASE)
VIDEO_RE = re.compile(
    r"https?://\S+?\.(?:mp4|mov|webm|gif)\b|<video\s|github\.com/user-attachments/assets/", re.IGNORECASE
)
UPLOAD_RE = re.compile(
    r"https?://(?:github\.com/user-attachments/|(?:private-)?user-images\.githubusercontent\.com/)", re.IGNORECASE
)
HEADING_RE = re.compile(r"^#{2,3}\s+(.+?)\s*$", re.MULTILINE)
LOGIN_RE = re.compile(r"@([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))")

# Words that name a model or its maker. An agent-written card should name one.
MODEL_RE = re.compile(
    r"\b(?:claude|opus|sonnet|haiku|fable|gpt|o[1-9](?:-mini)?|codex|gemini|llama|deepseek|qwen|mistral|grok|"
    r"kimi|glm|copilot|devin|model)\b",
    re.IGNORECASE,
)
AGENT_RE = re.compile(r"\b(?:agent|ai|assistant|bot|model|claude|codex|copilot|gpt|gemini|cursor|devin)\b", re.I)
PERSON_RE = re.compile(r"\b(?:a person|person|human|by hand|myself|me)\b", re.IGNORECASE)

# The card's rows. Each has the label a reader sees and the words that also
# count for it, so a card written by hand in slightly different words is read.
CARD_FIELDS: dict[str, tuple[str, ...]] = {
    "opened_by": ("opened by", "who", "author"),
    "written_by": ("written by", "made by", "built with", "human or agent"),
    "proven": ("proven", "checked", "verified"),
    "assumed": ("assumed", "not checked"),
    "not_done": ("not done", "left for later", "left out"),
    "feedback": ("feedback wanted", "feedback", "what i need from you"),
    "answers": ("answers", "issue", "closes"),
}
FIELD_NAMES = {
    "opened_by": "Opened by",
    "written_by": "Written by",
    "proven": "Proven",
    "assumed": "Assumed",
    "not_done": "Not done",
    "feedback": "Feedback wanted",
    "answers": "Answers",
}
# The generated template's prompts. A card that still holds one was not filled in.
CARD_PROMPTS = (
    "your GitHub login, then owner, collaborator or community",
    "a person, or an agent for a person: name the model and the tool",
    "what you ran or looked at and saw work",
    "what you believe but did not check",
    "what this leaves for later, or nothing",
    "the one kind of feedback you want",
    "Closes #N or Refs #N",
)
ROLES = ("owner", "collaborator", "community")
# GitHub's author_association, read as the plane a person belongs to.
ASSOCIATION_ROLES = {
    "OWNER": "owner",
    "MEMBER": "collaborator",
    "COLLABORATOR": "collaborator",
    "CONTRIBUTOR": "community",
    "FIRST_TIME_CONTRIBUTOR": "community",
    "FIRST_TIMER": "community",
    "MANNEQUIN": "community",
    "NONE": "community",
}
ROLE_RANK = {"community": 0, "collaborator": 1, "owner": 2}
# Files whose change a person sees on a screen.
SCREEN_SUFFIXES = (
    ".tsx", ".jsx", ".vue", ".svelte", ".astro", ".html", ".css", ".scss", ".sass", ".less",
    ".swift", ".storyboard", ".xib", ".dart", ".kt",
)
BOOKKEEPING_HEADINGS = ("continuity closeout", "evidence and provenance")


@dataclass(frozen=True)
class Finding:
    """One warning: a stable code for tests and a sentence for people."""

    code: str
    text: str


@dataclass
class Card:
    sentence: str
    fields: dict[str, str]
    table_end: int  # offset in the visible text just after the card table


def safe(text: str, limit: int = 70) -> str:
    """Contributor text made inert for a comment: no backticks, tags, mentions or line breaks, then quoted as code."""
    cleaned = re.sub(r"[`\r\n<>]", " ", str(text))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > limit:
        cleaned = cleaned[: limit - 1] + "…"
    return f"`{cleaned}`" if cleaned else "`(empty)`"


def visible_text(body: str) -> str:
    return COMMENT_RE.sub("", body or "").replace("\r\n", "\n")


def _cells(line: str) -> list[str]:
    inner = line.strip()
    inner = inner[1:] if inner.startswith("|") else inner
    inner = inner[:-1] if inner.endswith("|") else inner
    return [cell.strip() for cell in inner.split("|")]


def _plain_label(cell: str) -> str:
    return re.sub(r"[*_`:]", "", cell).strip().lower()


def _field_for(label: str) -> str | None:
    for key, words in CARD_FIELDS.items():
        if any(label == word or label.startswith(word) for word in words):
            return key
    return None


def _tables(text: str) -> list[tuple[int, int, list[str]]]:
    """Every markdown table outside code fences: (start, end, lines)."""
    fenced = [(m.start(), m.end()) for m in FENCE_RE.finditer(text)]
    found: list[tuple[int, int, list[str]]] = []
    lines = text.split("\n")
    offset = 0
    i = 0
    starts = []
    for line in lines:
        starts.append(offset)
        offset += len(line) + 1
    while i < len(lines) - 1:
        if TABLE_ROW_RE.match(lines[i]) and TABLE_SEPARATOR_RE.match(lines[i + 1]):
            start = starts[i]
            if any(a <= start < b for a, b in fenced):
                i += 1
                continue
            j = i + 2
            while j < len(lines) and TABLE_ROW_RE.match(lines[j]):
                j += 1
            end = starts[j] if j < len(lines) else len(text)
            found.append((start, end, lines[i:j]))
            i = j
        else:
            i += 1
    return found


def parse_card(body: str) -> Card | None:
    """The card: the sentence above the first table and that table's labelled rows."""
    text = visible_text(body)
    first_heading = HEADING_RE.search(text)
    limit = first_heading.start() if first_heading else len(text)
    for start, end, lines in _tables(text):
        if start > limit:
            break
        fields: dict[str, str] = {}
        for line in [lines[0], *lines[2:]]:
            cells = _cells(line)
            if len(cells) < 2:
                continue
            key = _field_for(_plain_label(cells[0]))
            if key and key not in fields:
                fields[key] = " | ".join(cells[1:]).strip()
        if len(fields) >= 3:
            sentence = " ".join(line.strip() for line in text[:start].strip().splitlines() if line.strip())
            return Card(sentence=sentence, fields=fields, table_end=end)
    return None


def _inside_details(text: str, position: int) -> bool:
    before = text[:position].lower()
    return before.count("<details") > before.count("</details>")


def has_visual(body: str, card: Card | None = None) -> bool:
    """A picture, a recording, a diagram, a table or a before-and-after diff, outside the card."""
    text = visible_text(body)
    if card is None:
        card = parse_card(body)
    rest = text[card.table_end:] if card else text
    if IMAGE_RE.search(rest) or VIDEO_RE.search(rest):
        return True
    for match in FENCE_RE.finditer(rest):
        if match.group("lang").strip().lower() in {"mermaid", "diff"}:
            return True
    return bool(_tables(rest))


def _is_prompt(value: str) -> bool:
    return any(prompt.lower() in value.lower() for prompt in CARD_PROMPTS)


def check_pr_card(
    body: str,
    *,
    author: str | None = None,
    association: str | None = None,
    files: list[str] | None = None,
    private: bool = False,
) -> list[Finding]:
    """Warnings for the card and the visual. Never an error."""
    findings: list[Finding] = []
    text = visible_text(body)
    card = parse_card(body)
    if card is None:
        findings.append(
            Finding(
                "card-missing",
                "There is no plain card at the top. Start with one or two sentences on what changed for a person "
                "and why, then the short table from the pull-request template (who opened it, who or what wrote "
                "it, what is proven, assumed and not done, what feedback you want, and the issue it answers).",
            )
        )
    else:
        if not card.sentence:
            findings.append(
                Finding(
                    "card-no-sentence",
                    "The card has no plain sentence above its table. Say what changed for a person and why, "
                    "in words someone who never reads code can follow.",
                )
            )
        for key, name in FIELD_NAMES.items():
            value = card.fields.get(key, "")
            if not value:
                findings.append(Finding(f"card-{key.replace('_', '-')}-missing", f"The card has no “{name}” line."))
            elif _is_prompt(value):
                findings.append(
                    Finding(
                        f"card-{key.replace('_', '-')}-unfilled",
                        f"The card's “{name}” line still holds the template's prompt; replace it with the answer.",
                    )
                )
        findings.extend(_role_findings(card, author, association))
        findings.extend(_writer_findings(card))

    if not has_visual(body, card):
        findings.append(
            Finding(
                "visual-missing",
                "Nothing here shows the change. Add one thing a reader can look at, sized to the change: a "
                "before-and-after screenshot or a small before/now table for a tiny fix, real screenshots for a "
                "screen change, screenshots or a short recording plus a step diagram for a new flow, a diagram "
                "of where data goes for data handling, or a before-and-after table for numbers.",
            )
        )
    if files and any(path.lower().endswith(SCREEN_SUFFIXES) for path in files):
        rest = text[card.table_end:] if card else text
        if not (IMAGE_RE.search(rest) or VIDEO_RE.search(rest)):
            findings.append(
                Finding(
                    "screen-without-picture",
                    "This changes files that draw what people see, but there is no screenshot or recording. Add "
                    "the screen before and after, taken from the running app.",
                )
            )
    if private and UPLOAD_RE.search(text):
        findings.append(
            Finding(
                "public-upload",
                "A picture or video was dragged into the description. In a private repository GitHub gives such "
                "uploads a link that anyone can open without signing in. Put pictures on this repository's "
                "pr-assets branch instead (the publish workflow does it), and delete the upload.",
            )
        )
    for match in HEADING_RE.finditer(text):
        title = match.group(1).strip().lower()
        if any(title.startswith(name) for name in BOOKKEEPING_HEADINGS) and not _inside_details(text, match.start()):
            findings.append(
                Finding(
                    "bookkeeping-open",
                    f"The “{match.group(1).strip()}” section is stack bookkeeping. Move it to the bottom, inside "
                    "the collapsed “Stack bookkeeping” block, so the card and the change come first.",
                )
            )
            break
    return findings


def _role_findings(card: Card, author: str | None, association: str | None) -> list[Finding]:
    findings: list[Finding] = []
    value = card.fields.get("opened_by", "")
    if not value or _is_prompt(value):
        return findings
    lowered = value.lower()
    roles = [role for role in ROLES if role in lowered]
    if not roles:
        findings.append(
            Finding(
                "card-role-missing",
                "The card's “Opened by” line does not say the person's role: owner, collaborator or community.",
            )
        )
    logins = [login.lower() for login in LOGIN_RE.findall(value)]
    if author and logins and author.lower() not in logins:
        findings.append(
            Finding(
                "card-author-mismatch",
                f"The card says it was opened by {safe('@' + logins[0])}, but GitHub shows {safe('@' + author)} "
                "opened this pull request.",
            )
        )
    actual = ASSOCIATION_ROLES.get((association or "").upper())
    if roles and actual and ROLE_RANK[roles[0]] > ROLE_RANK[actual]:
        findings.append(
            Finding(
                "card-role-mismatch",
                f"The card says the author is {roles[0]}, but GitHub lists them as {actual} in this repository. "
                f"Treat this as {actual} work.",
            )
        )
    return findings


def _writer_findings(card: Card) -> list[Finding]:
    value = card.fields.get("written_by", "")
    if not value or _is_prompt(value):
        return []
    if AGENT_RE.search(value) and not MODEL_RE.search(value):
        return [
            Finding(
                "card-model-missing",
                "The card says an agent wrote this but not which model. Name the model and the tool, as in "
                "`an agent for <login>: Claude Opus in Claude Code`.",
            )
        ]
    if not AGENT_RE.search(value) and not PERSON_RE.search(value):
        return [
            Finding(
                "card-writer-unclear",
                "The card's “Written by” line does not say whether a person or an agent wrote this.",
            )
        ]
    return []
