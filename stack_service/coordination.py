"""Runner-owned work on a GitHub issue, shared by clients of one ACS workspace.

The latest accepted revision owns the task. Rejected requests have no revision
but still consume their request IDs so a delayed retry can never acquire work.
All checks, the revision change and the audit entry share one SQLite transaction.
Heartbeats extend a single live claim without changing its revision or task history.
"""

from __future__ import annotations

import hmac
import json
import re
from typing import Any

from .workspace_store import (
    AuthenticationError,
    AuthorizationError,
    ValidationError,
    WorkspaceStore,
    hash_token,
    normalize_repo,
)

_STATES = {"claim": "claimed", "checkpoint": "claimed", "block": "blocked", "release": "released", "complete": "completed"}
_WRITERS = {"owner", "admin", "collaborator"}
_LEASE_SECONDS = 15 * 60
_MAX_ID = 2**53 - 1  # Keep GitHub IDs and revisions exact in JSON clients.
_ID = {"type": "integer", "minimum": 1, "maximum": _MAX_ID}
_REQUEST_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}$"
_PROPERTIES = {
    "repo": {"type": "string", "description": "owner/name matching the authenticated project", "maxLength": 160},
    "issue_number": _ID,
    "action": {"type": "string", "enum": ["status", "heartbeat", "report", *_STATES]},
    "parent_issue": {**_ID, "description": "The native parent of a prepared child, for report only"},
    "request_id": {"type": "string", "pattern": _REQUEST_PATTERN},
    "expected_revision": {"type": "integer", "minimum": 0, "maximum": _MAX_ID},
    "handoff_comment_id": {**_ID, "description": "An existing comment on this GitHub issue"},
    "pr_number": {**_ID, "description": "A pull request in this repository"},
    "draft_head": {"type": "string", "pattern": "^[a-f0-9]{40}$"},
    "draft_fingerprint": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
}
TOOL_DEFINITION = {
    "name": "stack_coordinate_task",
    "description": (
        "Check status before working on a GitHub issue. Each write needs the observed "
        "expected_revision (initially 0) and a fresh request_id reused only for exact retries. "
        "Only work while owned_by_me is true. Claims expire after 15 minutes without a heartbeat. "
        "The runner renews a live claim using heartbeat and its unchanged revision. "
        "Reading status never renews. Only the claiming runner can block, release "
        "or complete work. Attach handoff_comment_id or pr_number to those actions. "
        "Blocking, releasing or a reclaimable owner allow a new claim. Completion is final for coordination only. "
        "Use report with parent_issue, pr_number and handoff_comment_id to count a prepared child "
        "while still owning it. The parent's status includes reported children. This is a report, "
        "never approval. Use checkpoint with draft_head, draft_fingerprint and matching report links "
        "to save a draft and keep the same runner assigned at the next revision. Release can also attach a draft. "
        "GitHub references are supplied by the caller. This tool does not read or change GitHub."
    ),
    "inputSchema": {
        "type": "object",
        "properties": _PROPERTIES,
        "required": ["repo", "issue_number", "action"],
        "additionalProperties": False,
    },
}

# A NULL revision marks a conflict. SQLite enforces uniqueness for all accepted
# revisions and indexes the same key used to find the latest one.
_SCHEMA = """
    CREATE TABLE IF NOT EXISTS task_requests (
        org_id TEXT NOT NULL,
        repo TEXT NOT NULL,
        issue_number INTEGER NOT NULL,
        revision INTEGER,
        session_id TEXT NOT NULL,
        runner_hash TEXT NOT NULL,
        handle TEXT NOT NULL,
        request_hash TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        action TEXT NOT NULL,
        handoff_comment_id INTEGER,
        pr_number INTEGER,
        created_at REAL NOT NULL,
        PRIMARY KEY (org_id, repo, runner_hash, request_hash),
        UNIQUE (org_id, repo, issue_number, revision),
        FOREIGN KEY (org_id, repo) REFERENCES projects(org_id, repo) ON DELETE CASCADE
    )
"""

# Heartbeat receipts are deliberately separate from the issue's revision log.
# A NULL revision remembers a rejected request without extending any lease.
_HEARTBEATS = """
    CREATE TABLE IF NOT EXISTS task_heartbeats (
        org_id TEXT NOT NULL,
        repo TEXT NOT NULL,
        issue_number INTEGER NOT NULL,
        revision INTEGER,
        runner_hash TEXT NOT NULL,
        request_hash TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        renewed_at REAL,
        PRIMARY KEY (org_id, repo, runner_hash, request_hash),
        FOREIGN KEY (org_id, repo) REFERENCES projects(org_id, repo) ON DELETE CASCADE
    )
"""


_REPORTS = """
    CREATE TABLE IF NOT EXISTS task_reports (
        org_id TEXT NOT NULL, repo TEXT NOT NULL, issue_number INTEGER NOT NULL,
        parent_issue INTEGER NOT NULL, revision INTEGER, handle TEXT NOT NULL,
        runner_hash TEXT NOT NULL, request_hash TEXT NOT NULL, payload_hash TEXT NOT NULL,
        pr_number INTEGER NOT NULL, comment_id INTEGER NOT NULL, reported_at REAL NOT NULL,
        PRIMARY KEY (org_id, repo, runner_hash, request_hash),
        FOREIGN KEY (org_id, repo) REFERENCES projects(org_id, repo) ON DELETE CASCADE
    )
"""


_HANDOFFS = """
    CREATE TABLE IF NOT EXISTS task_review_handoffs (
        org_id TEXT NOT NULL, repo TEXT NOT NULL, issue_number INTEGER NOT NULL,
        revision INTEGER NOT NULL, parent_issue INTEGER NOT NULL,
        opened_by TEXT NOT NULL, writer TEXT NOT NULL, pr_number INTEGER NOT NULL,
        comment_id INTEGER NOT NULL, draft_head TEXT NOT NULL, fingerprint TEXT NOT NULL,
        PRIMARY KEY (org_id, repo, issue_number, revision),
        FOREIGN KEY (org_id, repo) REFERENCES projects(org_id, repo) ON DELETE CASCADE
    )
"""


def _save_handoff(db, key, args, current, runner, handle, revision):
    # Only an existing report from this particular claim may be released. Neither
    # the caller nor a later no-op release can name the previous writer or opener.
    report = db.execute(
        """SELECT parent_issue FROM task_reports WHERE org_id=? AND repo=? AND issue_number=?
           AND revision=? AND runner_hash=? AND handle=? AND pr_number=? AND comment_id=?""",
        (*key, current["revision"], runner, handle, args["pr_number"], args["handoff_comment_id"]),
    ).fetchone()
    if not report:
        raise ValidationError("A draft handoff requires the matching child report")
    previous = current.get("draft_handoff")
    opener = handle
    if previous and previous["pr_number"] == args["pr_number"]:
        if previous["parent_issue"] != report["parent_issue"]:
            raise ValidationError("The review belongs to a different parent")
        opener = previous["opened_by"]
    db.execute(
        """INSERT INTO task_review_handoffs
           (org_id, repo, issue_number, revision, parent_issue, opened_by, writer, pr_number,
            comment_id, draft_head, fingerprint) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (*key, revision, report["parent_issue"], opener, handle, args["pr_number"],
         args["handoff_comment_id"], args["draft_head"], args["draft_fingerprint"]),
    )


def _reported(db, org_id, repo, parent):
    return db.execute(
        """SELECT count(DISTINCT issue_number) FROM task_reports
           WHERE org_id=? AND repo=? AND parent_issue=? AND revision IS NOT NULL""",
        (org_id, repo, parent),
    ).fetchone()[0]


def _validate(args: dict[str, Any]) -> None:
    if not isinstance(args, dict) or args.keys() - _PROPERTIES.keys():
        raise ValidationError("Unexpected task coordination fields")
    action = args.get("action")
    if action not in _PROPERTIES["action"]["enum"]:
        raise ValidationError("Unknown task action")
    if action == "status":
        if args.keys() - {"action", "repo", "issue_number"}:
            raise ValidationError("Status accepts only repo and issue_number")
    elif not isinstance(args.get("request_id"), str) or not re.fullmatch(_REQUEST_PATTERN, args["request_id"]):
        raise ValidationError("Use a stable request_id of 1 to 128 letters, digits or . _ : -")
    if action in {"claim", "heartbeat"} and {"pr_number", "handoff_comment_id"} & args.keys():
        raise ValidationError("Attach links when blocking, releasing or completing work")
    if action == "report":
        parent = args.get("parent_issue")
        if (type(parent) is not int or not 1 <= parent <= _MAX_ID or parent == args.get("issue_number")
                or not {"pr_number", "handoff_comment_id"} <= args.keys()):
            raise ValidationError("Report the native parent, draft and issue receipt")
    elif "parent_issue" in args:
        raise ValidationError("A parent belongs to a preparation report")
    if action == "checkpoint" or {"draft_head", "draft_fingerprint"} & args.keys():
        if (action not in {"release", "checkpoint"} or not {"pr_number", "handoff_comment_id"} <= args.keys()
                or any(not isinstance(args.get(k), str) or not re.fullmatch(_PROPERTIES[k]["pattern"], args[k])
                       for k in ("draft_head", "draft_fingerprint"))):
            raise ValidationError("A draft requires its commit, fingerprint, PR and comment")
    for field in ("issue_number", "expected_revision", "handoff_comment_id", "pr_number"):
        if field == "expected_revision" and action == "status":
            continue
        if field in {"handoff_comment_id", "pr_number"} and field not in args:
            continue
        value = args.get(field)
        if type(value) is not int or not _PROPERTIES[field]["minimum"] <= value <= _MAX_ID:
            raise ValidationError(f"Missing or invalid integer {field}")


def _active(store: WorkspaceStore, session_id: str, handle: str) -> bool:
    return store._conn.execute(
        """SELECT 1 FROM sessions WHERE session_id = ? AND handle = ?
           AND revoked_at IS NULL AND expires_at > ?""",
        (session_id, handle, store.now()),
    ).fetchone() is not None


def _runner_hash(session_id: str, token: str | None, action: str) -> str | None:
    # Each bridge process keeps its random proof outside the model's context.
    # The proof grants no access by itself and dies with the ACS session.
    if token is None and action == "status":
        return None
    if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{64}", token):
        raise AuthenticationError("Task changes require a per-runner ACS connection")
    return hash_token(f"{session_id}:{token}")


def _authorize(store: WorkspaceStore, session_id: str, handle: str, repo: str, action: str) -> str:
    if not _active(store, session_id, handle):
        raise AuthenticationError("A live ACS session is required")
    live = store.resolve_effective_access(handle, repo)
    if not live["allowed"] or not live["org_id"]:
        raise AuthorizationError("One unambiguous ACS project is required")
    role = live["role"]
    if role not in _WRITERS and not (role == "reviewer" and action == "status"):
        raise AuthorizationError("Your current project role does not allow this action")
    return live["org_id"]


def _status(store: WorkspaceStore, key: tuple[str, str, int], runner: str | None, now: float) -> dict[str, Any]:
    org_id, repo, number = key
    # A status read must also work before the first claim or on a workspace
    # from before heartbeats, without creating tables as a side effect.
    tables = {r[0] for r in store._conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('task_requests', 'task_heartbeats', 'task_review_handoffs')"
    )}
    row = store._conn.execute(
        """SELECT * FROM task_requests
           WHERE org_id = ? AND repo = ? AND issue_number = ? AND revision IS NOT NULL
           ORDER BY revision DESC LIMIT 1""",
        key,
    ).fetchone() if "task_requests" in tables else None
    state = _STATES[row["action"]] if row else "available"
    owner = row["handle"] if state == "claimed" else None
    reclaimable = False
    expires_at = None
    if owner:
        grant = store.resolve_effective_access(owner, repo, org_id=org_id)
        last = row["created_at"]
        if "task_heartbeats" in tables:
            renewed = store._conn.execute(
                """SELECT MAX(renewed_at) FROM task_heartbeats
                   WHERE org_id = ? AND repo = ? AND issue_number = ? AND revision = ?""",
                (*key, row["revision"]),
            ).fetchone()[0]
            if renewed is not None:
                last = max(last, renewed)
        expires_at = last + _LEASE_SECONDS
        reclaimable = (now >= expires_at or not _active(store, row["session_id"], owner)
                       or grant["role"] not in _WRITERS)
    issue_url = f"https://github.com/{repo}/issues/{number}"
    comment = row["handoff_comment_id"] if row else None
    pr = row["pr_number"] if row else None
    handoff = None
    if pr and comment and "task_review_handoffs" in tables:
        handoff = store._conn.execute(
            """SELECT * FROM task_review_handoffs WHERE org_id=? AND repo=? AND issue_number=?
               ORDER BY revision DESC LIMIT 1""", key,
        ).fetchone()
        if handoff and (handoff["pr_number"], handoff["comment_id"]) != (pr, comment):
            handoff = None
    return {
        **({"draft_handoff": dict(handoff)} if handoff else {}),
        "org_id": org_id,
        "repo": repo,
        "issue_number": number,
        "issue_url": issue_url,
        "state": state,
        "supports_checkpoints": True,
        "revision": row["revision"] if row else 0,
        "owner": owner,
        "owned_by_me": bool(owner and runner and hmac.compare_digest(row["runner_hash"], runner) and not reclaimable),
        "reclaimable": reclaimable,
        "lease_expires_at": expires_at,
        "last_actor": row["handle"] if row else None,
        "updated_at": row["created_at"] if row else None,
        "handoff_comment_id": comment,
        "pr_number": pr,
        "handoff_url": f"{issue_url}#issuecomment-{comment}" if comment else None,
        "pr_url": f"https://github.com/{repo}/pull/{pr}" if pr else None,
    }


def stack_coordinate_task(
    args: dict[str, Any], *, access: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply one runner-scoped request, always returning the live owner on retries."""
    ctx = access or {}
    store = ctx.get("_workspace_store")
    handle = ctx.get("github_user")
    session_id = ctx.get("_session_id")
    if not isinstance(store, WorkspaceStore) or not handle or not session_id:
        raise AuthenticationError("An authenticated ACS workspace session is required")
    _validate(args)
    repo = normalize_repo(args.get("repo"))
    if len(repo) > 160:
        raise ValidationError("Repository slug is too long")
    if ctx.get("github_repo") is not None and normalize_repo(ctx["github_repo"]) != repo:
        raise AuthorizationError("The requested repository must match the authenticated project")
    action = args["action"]
    runner = _runner_hash(session_id, ctx.get("_runner_token"), action)
    issue = args["issue_number"]
    if action == "status":
        with store._lock, store._conn as db:
            db.execute("BEGIN")
            org_id = _authorize(store, session_id, handle, repo, action)
            current = _status(store, (org_id, repo, issue), runner, store.now())
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_reports'").fetchone():
                count = _reported(db, org_id, repo, issue)
                if count:
                    current["reported_children"] = count
            return {**current, "outcome": "status", "replayed": False}
    # The lock serializes this connection. BEGIN IMMEDIATE also excludes writers
    # on other connections/processes until authorization and the change commit.
    with store._access_transaction():
        db = store._conn
        org_id = _authorize(store, session_id, handle, repo, action)
        db.execute(_SCHEMA)
        db.execute(_HEARTBEATS)
        db.execute(_REPORTS)
        db.execute(_HANDOFFS)
        db.execute("""CREATE INDEX IF NOT EXISTS task_reports_parent
                      ON task_reports(org_id, repo, parent_issue, issue_number) WHERE revision IS NOT NULL""")
        db.execute("""CREATE INDEX IF NOT EXISTS task_heartbeat_time
                      ON task_heartbeats(org_id, repo, issue_number, revision, renewed_at)""")
        key = (org_id, repo, issue)
        now = store.now()
        current = _status(store, key, runner, now)

        request_hash = hash_token(args["request_id"])
        fingerprint = hash_token(json.dumps({**args, "repo": repo}, sort_keys=True))
        prior = db.execute(
            """SELECT payload_hash, revision FROM task_requests
               WHERE org_id = ?1 AND repo = ?2 AND runner_hash = ?3 AND request_hash = ?4
               UNION ALL
               SELECT payload_hash, revision FROM task_heartbeats
               WHERE org_id = ?1 AND repo = ?2 AND runner_hash = ?3 AND request_hash = ?4
               UNION ALL
               SELECT payload_hash, revision FROM task_reports
               WHERE org_id = ?1 AND repo = ?2 AND runner_hash = ?3 AND request_hash = ?4""",
            (org_id, repo, runner, request_hash),
        ).fetchone()
        if prior:
            if prior["payload_hash"] != fingerprint:
                raise ValidationError("This request_id was already used for a different operation")
            # Never report an old successful claim as permission to start again.
            outcome = "conflict"
            if prior["revision"] == current["revision"] and not current["reclaimable"]:
                outcome = "renewed" if action == "heartbeat" else "applied"
                if action == "report":
                    current["reported_children"] = _reported(db, org_id, repo, args["parent_issue"])
            return {**current, "outcome": outcome, "replayed": True}

        claimable = current["state"] in {"available", "released", "blocked"} or current["reclaimable"]
        allowed = claimable if action == "claim" else current["owned_by_me"]
        accepted = allowed and args["expected_revision"] == current["revision"]
        if action == "report":
            parent = args["parent_issue"]
            db.execute(
                """INSERT INTO task_reports
                   (org_id,repo,issue_number,parent_issue,revision,handle,runner_hash,request_hash,
                    payload_hash,pr_number,comment_id,reported_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (*key, parent, current["revision"] if accepted else None, handle, runner, request_hash,
                 fingerprint, args["pr_number"], args["handoff_comment_id"], now),
            )
            if not accepted:
                return {**current, "outcome": "conflict", "replayed": False}
            store._audit(org_id, handle, "task.report", f"{repo}#{issue}",
                         {"parent": parent, "pr": args["pr_number"], "revision": current["revision"]})
            return {**current, "outcome": "applied", "replayed": False,
                    "reported_children": _reported(db, org_id, repo, parent)}
        if action == "heartbeat":
            db.execute(
                """INSERT INTO task_heartbeats
                   (org_id, repo, issue_number, revision, runner_hash, request_hash, payload_hash, renewed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (*key, current["revision"] if accepted else None, runner, request_hash,
                 fingerprint, now if accepted else None),
            )
            if accepted:
                return {**_status(store, key, runner, now), "outcome": "renewed", "replayed": False}
            return {**current, "outcome": "conflict", "replayed": False}

        revision = current["revision"] + 1 if accepted else None
        db.execute(
            """INSERT INTO task_requests
               (org_id, repo, issue_number, revision, session_id, runner_hash, handle, request_hash,
                payload_hash, action, handoff_comment_id, pr_number, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (*key, revision, session_id, runner, handle, request_hash, fingerprint, action,
             args.get("handoff_comment_id", current["handoff_comment_id"]),
             args.get("pr_number", current["pr_number"]), now),
        )
        if not accepted:
            return {**current, "outcome": "conflict", "replayed": False}
        if action in {"checkpoint", "release"} and "draft_head" in args:
            # Advance the same runner in this transaction. The receipt belongs to
            # the revision just verified, strictly before the next active claim.
            saved_at = current["revision"] if action == "checkpoint" else revision
            _save_handoff(db, key, args, current, runner, handle, saved_at)
        store._audit(org_id, handle, f"task.{action}", f"{repo}#{issue}", {"revision": revision})
        return {**_status(store, key, runner, now), "outcome": "applied", "replayed": False}
