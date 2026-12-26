"""SQLite-backed multitenant workspace store for ACS.

Stores organizations, project bindings, per-project collaborator permissions,
direct teammate invites, hashed session/lease credentials, visual review cards,
decision ledger entries, and immutable audit events. Pure Python 3.11+ stdlib.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

ROLE_RANK: dict[str, int] = {
    "reviewer": 1,
    "collaborator": 2,
    "admin": 3,
    "owner": 4,
}
VALID_ROLES = frozenset(ROLE_RANK.keys())
ASSIGNABLE_INVITE_ROLES = frozenset({"reviewer", "collaborator", "admin"})
VALID_LANES = frozenset({"dev_test", "prod"})
VALID_LEASE_ACTIONS = ("read", "write", "edit", "delete")
VALID_LEASE_ACTION_SET = frozenset(VALID_LEASE_ACTIONS)
VALID_REVIEW_DECISIONS = frozenset({"approve_and_merge", "approve_visual", "request_changes"})
VALID_APP_STATUSES = frozenset({"connected", "not_linked", "revoked"})

_HANDLE_RE = re.compile(r"^[a-z0-9](?:[a-z0-9_-]{0,37}[a-z0-9])?$")
_EMAIL_RE = re.compile(r"^[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}$")
_ORG_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_LEASE_COL_PATTERN_RE = re.compile(r"^(?:\*|[a-z0-9][a-z0-9_.-]{0,62}\*?)$")


def _normalize_lease_actions(
    raw: Any,
    *,
    is_reviewer: bool = False,
    default: tuple[str, ...] = VALID_LEASE_ACTIONS,
) -> list[str]:
    """Validate per-member or group lease actions; reviewers stay strictly read-only."""
    if is_reviewer:
        return ["read"]
    if raw is None:
        return sorted(default)
    if not isinstance(raw, (list, tuple, set)):
        raise ValidationError("Lease actions must be a list of actions")
    cleaned = sorted({str(item or "").strip().lower() for item in raw if str(item or "").strip()})
    if not cleaned:
        raise ValidationError("At least one lease action is required")
    if any(act not in VALID_LEASE_ACTION_SET for act in cleaned):
        raise ValidationError("Lease actions may only include read, write, edit, or delete")
    return cleaned


def _normalize_lease_collections(raw: Any, *, default_all: bool = True) -> list[str]:
    """Validate per-member or group collection allowlist patterns (`*`, slug, or `prefix_*`)."""
    if raw is None:
        return ["*"] if default_all else []
    if isinstance(raw, str):
        parts = [part.strip().lower() for part in raw.split(",")]
    elif isinstance(raw, (list, tuple, set)):
        parts = [str(item or "").strip().lower() for item in raw]
    else:
        raise ValidationError("Lease collections must be a comma-separated string or list")
    cleaned = [p for p in parts if p]
    if not cleaned:
        raise ValidationError("At least one collection pattern or * is required")
    for pat in cleaned:
        if ".." in pat or "/" in pat or "\\" in pat or "%" in pat or not _LEASE_COL_PATTERN_RE.match(pat):
            raise ValidationError(f"Invalid collection pattern: {pat}")
    if "*" in cleaned:
        return ["*"]
    return sorted(set(cleaned))


def pattern_covers(parent: str, child: str) -> bool:
    if parent == "*" or parent == child:
        return True
    if parent.endswith("*"):
        return child.startswith(parent[:-1])
    return False


def intersect_collection_patterns(binding_cols: Sequence[str], member_cols: Sequence[str]) -> list[str]:
    """Return the narrowest collection patterns simultaneously covered by both binding and member/group."""
    if list(binding_cols) == ["*"]:
        return list(member_cols)
    if list(member_cols) == ["*"]:
        return list(binding_cols)
    overlap: list[str] = []
    for mc in member_cols:
        if any(pattern_covers(bc, mc) for bc in binding_cols):
            overlap.append(mc)
    for bc in binding_cols:
        if any(pattern_covers(mc, bc) for mc in member_cols):
            overlap.append(bc)
    deduped = sorted(set(overlap))
    if not deduped:
        raise AuthorizationError("Teammate group collections do not overlap project key scopes")
    return deduped


def _normalize_lease_ttl(raw: Any, *, default: int = 3600) -> int:
    """Validate auto-lease lifetime in seconds (1 minute to 24 hours)."""
    if raw is None or raw == "":
        return default
    try:
        ttl = int(raw)
    except (TypeError, ValueError):
        raise ValidationError("Lease lifetime must be an integer number of seconds") from None
    if ttl < 60 or ttl > 86400:
        raise ValidationError("Lease lifetime must be between 60 and 86400 seconds")
    return ttl


def _has_repo_scope(scopes: str) -> bool:
    """Return True if an OAuth scope string includes repo or public_repo."""
    tokens = {part.strip().lower() for part in re.split(r"[\s,]+", scopes or "") if part.strip()}
    return bool(tokens & {"repo", "public_repo"})


class WorkspaceError(Exception):
    """Base error for ACS workspace and key-broker operations."""

    status_code = 400
    error_code = "workspace_error"

    def __init__(self, message: str = "", *, error_code: str | None = None) -> None:
        super().__init__(message)
        if error_code:
            self.error_code = error_code


class ValidationError(WorkspaceError):
    """Input failed strict syntactic or semantic validation."""

    status_code = 400
    error_code = "validation_error"


class AuthenticationError(WorkspaceError):
    """Caller credential is missing, expired, revoked, or unrecognized."""

    status_code = 401
    error_code = "unauthorized"


class AuthorizationError(WorkspaceError):
    """Authenticated caller lacks permission for the requested tenant or scope."""

    status_code = 403
    error_code = "forbidden"


class NotFoundError(WorkspaceError):
    """Requested resource does not exist inside the caller's visible scope."""

    status_code = 404
    error_code = "not_found"


def normalize_handle(raw: str) -> str:
    """Normalize a GitHub handle (`@MayaC ` -> `mayac`) or raise ValidationError."""
    if not isinstance(raw, str):
        raise ValidationError("GitHub handle must be a string")
    cleaned = raw.strip().lstrip("@").strip().lower()
    if not cleaned or not _HANDLE_RE.match(cleaned):
        raise ValidationError("Invalid GitHub handle")
    return cleaned


def normalize_invite_target(raw: str) -> tuple[str, str]:
    """Normalize an invite recipient into `('handle'|'email', value)`."""
    if not isinstance(raw, str):
        raise ValidationError("Invite target must be a string")
    trimmed = raw.strip()
    if "@" in trimmed and not trimmed.startswith("@"):
        email = trimmed.lower()
        if not _EMAIL_RE.match(email):
            raise ValidationError("Invalid email address")
        return "email", email
    return "handle", normalize_handle(trimmed)


def normalize_repo(raw: str) -> str:
    """Normalize an `owner/repo` slug and reject traversal or invalid segments."""
    if not isinstance(raw, str):
        raise ValidationError("Repository must be a string")
    cleaned = raw.strip().lower()
    if not cleaned or ".." in cleaned or "\\" in cleaned or "%" in cleaned:
        raise ValidationError("Invalid repository format")
    if not _REPO_RE.match(cleaned):
        raise ValidationError("Repository must use owner/repo format")
    owner, name = cleaned.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        raise ValidationError("Invalid repository segment")
    return cleaned


def normalize_org_id(raw: str) -> str:
    """Normalize and validate an organization/workspace slug."""
    if not isinstance(raw, str):
        raise ValidationError("Organization ID must be a string")
    cleaned = raw.strip().lower()
    if not cleaned or not _ORG_ID_RE.match(cleaned):
        raise ValidationError("Invalid organization ID")
    return cleaned


def hash_token(raw: str) -> str:
    """Compute SHA-256 hex digest for session and lease tokens."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _schema_sql() -> str:
    return """
    PRAGMA foreign_keys = ON;

    CREATE TABLE IF NOT EXISTS organizations (
        org_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        owner_handle TEXT NOT NULL,
        created_at REAL NOT NULL
    );

    CREATE TABLE IF NOT EXISTS org_members (
        org_id TEXT NOT NULL,
        handle TEXT NOT NULL,
        email TEXT,
        base_role TEXT NOT NULL,
        joined_at REAL NOT NULL,
        PRIMARY KEY (org_id, handle),
        FOREIGN KEY (org_id) REFERENCES organizations(org_id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS projects (
        org_id TEXT NOT NULL,
        repo TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        dev_workspace_label TEXT NOT NULL DEFAULT '',
        prod_workspace_label TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        PRIMARY KEY (org_id, repo),
        FOREIGN KEY (org_id) REFERENCES organizations(org_id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS scope_groups (
        group_id TEXT PRIMARY KEY,
        org_id TEXT NOT NULL,
        name TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        base_role TEXT NOT NULL DEFAULT 'collaborator',
        dev_ledger_and_test_data INTEGER NOT NULL DEFAULT 1,
        live_app_data INTEGER NOT NULL DEFAULT 0,
        publisher INTEGER NOT NULL DEFAULT 0,
        working_key_lease INTEGER NOT NULL DEFAULT 1,
        lease_actions_json TEXT NOT NULL DEFAULT '["read","write","edit"]',
        lease_collections_json TEXT NOT NULL DEFAULT '["*"]',
        lease_ttl_seconds INTEGER NOT NULL DEFAULT 3600,
        created_by TEXT NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        FOREIGN KEY (org_id) REFERENCES organizations(org_id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS project_permissions (
        org_id TEXT NOT NULL,
        repo TEXT NOT NULL,
        handle TEXT NOT NULL,
        role TEXT,
        group_id TEXT,
        dev_ledger_and_test_data INTEGER NOT NULL DEFAULT 0,
        live_app_data INTEGER NOT NULL DEFAULT 0,
        publisher INTEGER NOT NULL DEFAULT 0,
        working_key_lease INTEGER NOT NULL DEFAULT 0,
        lease_actions_json TEXT NOT NULL DEFAULT '["read","write","edit","delete"]',
        lease_collections_json TEXT NOT NULL DEFAULT '["*"]',
        lease_ttl_seconds INTEGER NOT NULL DEFAULT 3600,
        updated_at REAL NOT NULL,
        PRIMARY KEY (org_id, repo, handle),
        FOREIGN KEY (org_id, repo) REFERENCES projects(org_id, repo) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS invites (
        invite_id TEXT PRIMARY KEY,
        org_id TEXT NOT NULL,
        target_kind TEXT NOT NULL,
        target_value TEXT NOT NULL,
        repos_json TEXT NOT NULL,
        base_role TEXT NOT NULL,
        group_id TEXT,
        dev_ledger_and_test_data INTEGER NOT NULL DEFAULT 0,
        live_app_data INTEGER NOT NULL DEFAULT 0,
        publisher INTEGER NOT NULL DEFAULT 0,
        working_key_lease INTEGER NOT NULL DEFAULT 0,
        lease_actions_json TEXT NOT NULL DEFAULT '["read","write","edit","delete"]',
        lease_collections_json TEXT NOT NULL DEFAULT '["*"]',
        lease_ttl_seconds INTEGER NOT NULL DEFAULT 3600,
        status TEXT NOT NULL,
        github_dispatched INTEGER NOT NULL DEFAULT 0,
        created_by TEXT NOT NULL,
        created_at REAL NOT NULL,
        claimed_by TEXT,
        claimed_at REAL,
        revoked_at REAL,
        FOREIGN KEY (org_id) REFERENCES organizations(org_id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS sessions (
        session_id TEXT PRIMARY KEY,
        token_hash TEXT NOT NULL UNIQUE,
        handle TEXT NOT NULL,
        email TEXT,
        default_org_id TEXT,
        github_access_token TEXT,
        github_scopes TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        revoked_at REAL
    );

    CREATE TABLE IF NOT EXISTS key_bindings (
        binding_id TEXT PRIMARY KEY,
        org_id TEXT NOT NULL,
        repo TEXT NOT NULL,
        lane TEXT NOT NULL,
        target_ref TEXT NOT NULL,
        secret_ciphertext TEXT NOT NULL,
        secret_fingerprint TEXT NOT NULL,
        allowed_actions_json TEXT NOT NULL,
        allowed_collections_json TEXT NOT NULL DEFAULT '["*"]',
        upstream_url TEXT NOT NULL DEFAULT '',
        created_by TEXT NOT NULL,
        created_at REAL NOT NULL,
        UNIQUE (org_id, repo, lane),
        FOREIGN KEY (org_id, repo) REFERENCES projects(org_id, repo) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS key_leases (
        lease_id TEXT PRIMARY KEY,
        token_hash TEXT NOT NULL UNIQUE,
        org_id TEXT NOT NULL,
        repo TEXT NOT NULL,
        handle TEXT NOT NULL,
        lane TEXT NOT NULL,
        scopes_json TEXT NOT NULL,
        collections_json TEXT NOT NULL DEFAULT '["*"]',
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        revoked_at REAL,
        FOREIGN KEY (org_id, repo) REFERENCES projects(org_id, repo) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS connected_apps (
        handle TEXT NOT NULL,
        app_name TEXT NOT NULL,
        status TEXT NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY (handle, app_name)
    );

    CREATE TABLE IF NOT EXISTS review_cards (
        review_id TEXT PRIMARY KEY,
        org_id TEXT NOT NULL,
        repo TEXT NOT NULL,
        title TEXT NOT NULL,
        author_handle TEXT NOT NULL,
        harness TEXT NOT NULL,
        summary TEXT NOT NULL,
        before_label TEXT NOT NULL DEFAULT 'Before',
        after_label TEXT NOT NULL DEFAULT 'After',
        checks_json TEXT NOT NULL,
        status TEXT NOT NULL,
        decided_by TEXT,
        decision_note TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        FOREIGN KEY (org_id, repo) REFERENCES projects(org_id, repo) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS decisions (
        decision_id TEXT PRIMARY KEY,
        org_id TEXT NOT NULL,
        repo TEXT NOT NULL,
        title TEXT NOT NULL,
        rationale TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL DEFAULT 'manual',
        status TEXT NOT NULL,
        supersedes_id TEXT,
        created_by TEXT NOT NULL,
        created_at REAL NOT NULL,
        FOREIGN KEY (org_id, repo) REFERENCES projects(org_id, repo) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS audit_events (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        org_id TEXT NOT NULL,
        actor_handle TEXT NOT NULL,
        action TEXT NOT NULL,
        target TEXT NOT NULL,
        detail_json TEXT NOT NULL,
        created_at REAL NOT NULL
    );
    """


class WorkspaceStore:
    """Thread-safe SQLite store governing multitenant orgs, roles, invites, and leases."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        now_fn: Callable[[], float] | None = None,
    ) -> None:
        resolved = db_path if db_path is not None else os.environ.get("AGENT_STACK_WORKSPACE_DB") or ":memory:"
        self._db_path = str(resolved)
        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._now = now_fn or time.time
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys = ON;")
            self._conn.executescript(_schema_sql())
            for tbl in ("project_permissions", "invites"):
                cols = {r[1] for r in self._conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
                if "live_app_data" not in cols:
                    self._conn.execute(f"ALTER TABLE {tbl} ADD COLUMN live_app_data INTEGER NOT NULL DEFAULT 0")
                if "group_id" not in cols:
                    self._conn.execute(f"ALTER TABLE {tbl} ADD COLUMN group_id TEXT")
                if "lease_actions_json" not in cols:
                    self._conn.execute(
                        f"""ALTER TABLE {tbl} ADD COLUMN lease_actions_json TEXT NOT NULL DEFAULT '["read","write","edit","delete"]'"""
                    )
                if "lease_collections_json" not in cols:
                    self._conn.execute(
                        f"""ALTER TABLE {tbl} ADD COLUMN lease_collections_json TEXT NOT NULL DEFAULT '["*"]'"""
                    )
                if "lease_ttl_seconds" not in cols:
                    self._conn.execute(
                        f"ALTER TABLE {tbl} ADD COLUMN lease_ttl_seconds INTEGER NOT NULL DEFAULT 3600"
                    )
            sess_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(sessions)").fetchall()}
            if "startup_parent" not in sess_cols:
                self._conn.execute("ALTER TABLE sessions ADD COLUMN startup_parent TEXT")
            if "github_access_token" not in sess_cols:
                self._conn.execute("ALTER TABLE sessions ADD COLUMN github_access_token TEXT")
            if "github_scopes" not in sess_cols:
                self._conn.execute("ALTER TABLE sessions ADD COLUMN github_scopes TEXT NOT NULL DEFAULT ''")
            bind_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(key_bindings)").fetchall()}
            if "allowed_collections_json" not in bind_cols:
                self._conn.execute("ALTER TABLE key_bindings ADD COLUMN allowed_collections_json TEXT NOT NULL DEFAULT '[\"*\"]'")
            if "upstream_url" not in bind_cols:
                self._conn.execute("ALTER TABLE key_bindings ADD COLUMN upstream_url TEXT NOT NULL DEFAULT ''")
            lease_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(key_leases)").fetchall()}
            if "collections_json" not in lease_cols:
                self._conn.execute("ALTER TABLE key_leases ADD COLUMN collections_json TEXT NOT NULL DEFAULT '[\"*\"]'")
            self._conn.commit()

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self._conn.close()

    def now(self) -> float:
        """Return current epoch timestamp from configured clock."""
        return float(self._now())

    @contextmanager
    def _access_transaction(self) -> Iterator[None]:
        """Serialize authorization checks and grants across SQLite connections."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            yield

    def record_audit(
        self,
        org_id: str,
        actor_handle: str,
        action: str,
        target: str,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """Persist one workspace audit event outside an existing store transaction."""
        norm_org = normalize_org_id(org_id)
        norm_actor = normalize_handle(actor_handle)
        with self._lock:
            self._audit(norm_org, norm_actor, action, target, detail)
            self._conn.commit()

    def _audit(
        self,
        org_id: str,
        actor_handle: str,
        action: str,
        target: str,
        detail: dict[str, Any] | None = None,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO audit_events (org_id, actor_handle, action, target, detail_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (org_id, actor_handle, action, target, json.dumps(detail or {}, sort_keys=True), self.now()),
        )

    def _require_org(self, org_id: str) -> sqlite3.Row:
        norm_org = normalize_org_id(org_id)
        row = self._conn.execute(
            "SELECT org_id, name, owner_handle, created_at FROM organizations WHERE org_id = ?",
            (norm_org,),
        ).fetchone()
        if row is None:
            raise NotFoundError("Organization not found")
        return row

    def _require_member(self, org_id: str, handle: str) -> sqlite3.Row:
        norm_org = normalize_org_id(org_id)
        norm_handle = normalize_handle(handle)
        self._require_org(norm_org)
        row = self._conn.execute(
            "SELECT org_id, handle, email, base_role, joined_at FROM org_members WHERE org_id = ? AND handle = ?",
            (norm_org, norm_handle),
        ).fetchone()
        if row is None:
            raise AuthorizationError("Caller is not a member of this organization")
        return row

    def _require_project(self, org_id: str, repo: str) -> sqlite3.Row:
        norm_org = normalize_org_id(org_id)
        norm_repo = normalize_repo(repo)
        row = self._conn.execute(
            "SELECT * FROM projects WHERE org_id = ? AND repo = ?",
            (norm_org, norm_repo),
        ).fetchone()
        if row is None:
            raise NotFoundError("Project not found in organization")
        return row

    # ------------------------------------------------------------------
    # Organizations & Projects
    # ------------------------------------------------------------------

    def create_organization(self, org_id: str, name: str, owner_handle: str) -> dict[str, Any]:
        """Create a tenant organization and seat its initial owner."""
        norm_org = normalize_org_id(org_id)
        norm_owner = normalize_handle(owner_handle)
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValidationError("Organization name is required")
        ts = self.now()
        with self._lock:
            existing = self._conn.execute(
                "SELECT org_id FROM organizations WHERE org_id = ?", (norm_org,)
            ).fetchone()
            if existing is not None:
                raise ValidationError("Organization already exists")
            self._conn.execute(
                "INSERT INTO organizations (org_id, name, owner_handle, created_at) VALUES (?, ?, ?, ?)",
                (norm_org, clean_name, norm_owner, ts),
            )
            self._conn.execute(
                "INSERT INTO org_members (org_id, handle, base_role, joined_at) VALUES (?, ?, 'owner', ?)",
                (norm_org, norm_owner, ts),
            )
            self._audit(norm_org, norm_owner, "org.created", norm_org, {"name": clean_name})
            self._conn.commit()
        return {"org_id": norm_org, "name": clean_name, "owner_handle": norm_owner}

    def update_organization(self, actor_handle: str, org_id: str, *, name: str) -> dict[str, Any]:
        """Rename an organization (strictly `owner` only)."""
        norm_actor = normalize_handle(actor_handle)
        norm_org = normalize_org_id(org_id)
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValidationError("Organization name is required")
        with self._lock:
            org = self._require_org(norm_org)
            member = self._require_member(norm_org, norm_actor)
            if member["base_role"] != "owner":
                raise AuthorizationError("Only an organization owner can rename an organization")
            self._conn.execute(
                "UPDATE organizations SET name = ? WHERE org_id = ?",
                (clean_name, norm_org),
            )
            self._audit(norm_org, norm_actor, "org.updated", norm_org, {"name": clean_name})
            self._conn.commit()
        return {"org_id": norm_org, "name": clean_name, "owner_handle": org["owner_handle"]}

    def delete_organization(self, actor_handle: str, org_id: str) -> dict[str, Any]:
        """Delete an organization and all dependent workspace records (`owner` only)."""
        norm_actor = normalize_handle(actor_handle)
        norm_org = normalize_org_id(org_id)
        with self._lock:
            self._require_org(norm_org)
            member = self._require_member(norm_org, norm_actor)
            if member["base_role"] != "owner":
                raise AuthorizationError("Only an organization owner can delete an organization")
            self._conn.execute(
                "UPDATE sessions SET default_org_id = NULL WHERE default_org_id = ?",
                (norm_org,),
            )
            self._conn.execute("DELETE FROM audit_events WHERE org_id = ?", (norm_org,))
            self._conn.execute("DELETE FROM organizations WHERE org_id = ?", (norm_org,))
            self._conn.commit()
        return {"org_id": norm_org, "deleted": True}

    def require_org_admin(self, actor_handle: str, org_id: str) -> None:
        """Verify caller is an owner or admin in `org_id`."""
        norm_org = normalize_org_id(org_id)
        norm_actor = normalize_handle(actor_handle)
        with self._lock:
            member = self._require_member(norm_org, norm_actor)
            if ROLE_RANK[member["base_role"]] < ROLE_RANK["admin"]:
                raise AuthorizationError("Only owners or admins can add projects")

    def remove_org_member(self, actor_handle: str, org_id: str, target_handle: str) -> dict[str, Any]:
        """Revoke a teammate's access to this organization without signing them out elsewhere."""
        actor = normalize_handle(actor_handle)
        org = normalize_org_id(org_id)
        target = normalize_handle(target_handle)
        with self._access_transaction():
            role = self._require_member(org, actor)["base_role"]
            if role not in {"owner", "admin"}:
                raise AuthorizationError("Only owners or admins can remove teammates")
            member = self._conn.execute(
                "SELECT base_role, email FROM org_members WHERE org_id = ? AND handle = ?",
                (org, target),
            ).fetchone()
            if member is None:
                raise NotFoundError("Teammate not found in organization")
            if member["base_role"] == "owner" or self._require_org(org)["owner_handle"] == target:
                raise AuthorizationError("The organization owner cannot be removed")
            if role == "admin" and member["base_role"] not in {"collaborator", "reviewer"}:
                raise AuthorizationError("Only the owner can remove an admin")

            ts = self.now()
            leases = self._conn.execute(
                """
                UPDATE key_leases SET revoked_at = ?
                WHERE org_id = ? AND handle = ? AND revoked_at IS NULL
                RETURNING lease_id, repo, lane
                """,
                (ts, org, target),
            ).fetchall()
            # A pending grant to an old sign-in email or issued by a departing
            # admin must not restore access on a later sign-in.
            invites = self._conn.execute(
                """
                UPDATE invites SET status = 'revoked', revoked_at = ?
                WHERE org_id = ? AND status = 'pending' AND (
                    created_by = ? OR (target_kind = 'handle' AND target_value = ?)
                    OR (target_kind = 'email' AND (
                        target_value = ? OR target_value IN (SELECT email FROM sessions WHERE handle = ?)
                    ))
                )
                RETURNING invite_id
                """,
                (ts, org, target, target, member["email"], target),
            ).fetchall()
            removed = self._conn.execute(
                "DELETE FROM project_permissions WHERE org_id = ? AND handle = ?", (org, target)
            ).rowcount
            self._conn.execute(
                "UPDATE sessions SET default_org_id = NULL WHERE default_org_id = ? AND handle = ?",
                (org, target),
            )
            self._conn.execute("DELETE FROM org_members WHERE org_id = ? AND handle = ?", (org, target))
            for lease in leases:
                self._audit(org, actor, "lease.revoked", f"{lease['repo']}:{lease['lane']}",
                            {"lease_id": lease["lease_id"], "reason": "member.removed"})
            for invite in invites:
                self._audit(org, actor, "invite.revoked", invite["invite_id"], {"reason": "member.removed"})
            counts = {"revoked_leases": len(leases), "revoked_invites": len(invites), "removed_projects": removed}
            self._audit(org, actor, "member.removed", target, counts)
        return {"org_id": org, "handle": target, "removed": True, **counts}

    def add_project(
        self,
        actor_handle: str,
        org_id: str,
        repo: str,
        *,
        description: str = "",
        dev_workspace_label: str = "",
        prod_workspace_label: str = "",
    ) -> dict[str, Any]:
        """Register a GitHub repository inside an organization (`owner` or `admin`)."""
        norm_org = normalize_org_id(org_id)
        norm_actor = normalize_handle(actor_handle)
        norm_repo = normalize_repo(repo)
        with self._lock:
            member = self._require_member(norm_org, norm_actor)
            if ROLE_RANK[member["base_role"]] < ROLE_RANK["admin"]:
                raise AuthorizationError("Only owners or admins can add projects")
            ts = self.now()
            dev_label = dev_workspace_label.strip() or f"{norm_repo} (Dev Ledger & Test Data)"
            prod_label = prod_workspace_label.strip() or f"{norm_repo} (Production · Owner Only)"
            self._conn.execute(
                """
                INSERT INTO projects (org_id, repo, description, dev_workspace_label, prod_workspace_label, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(org_id, repo) DO UPDATE SET
                    description = excluded.description,
                    dev_workspace_label = excluded.dev_workspace_label,
                    prod_workspace_label = excluded.prod_workspace_label
                """,
                (norm_org, norm_repo, description.strip(), dev_label, prod_label, ts),
            )
            self._audit(norm_org, norm_actor, "project.added", norm_repo, {"dev_lane": dev_label})
            self._conn.commit()
        return {
            "org_id": norm_org,
            "repo": norm_repo,
            "description": description.strip(),
            "dev_workspace_label": dev_label,
            "prod_workspace_label": prod_label,
        }

    def list_user_orgs(self, handle: str) -> list[dict[str, Any]]:
        """List organizations the user belongs to with their base role."""
        norm_handle = normalize_handle(handle)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT o.org_id, o.name, o.owner_handle, m.base_role
                FROM org_members m
                JOIN organizations o ON o.org_id = m.org_id
                WHERE m.handle = ?
                ORDER BY o.created_at ASC, o.org_id ASC
                """,
                (norm_handle,),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_org_projects(self, actor_handle: str, org_id: str) -> list[dict[str, Any]]:
        """List projects in an organization along with caller's active role badges."""
        norm_org = normalize_org_id(org_id)
        norm_actor = normalize_handle(actor_handle)
        with self._lock:
            self._require_member(norm_org, norm_actor)
            projects = self._conn.execute(
                "SELECT * FROM projects WHERE org_id = ? ORDER BY repo ASC",
                (norm_org,),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for proj in projects:
                repo = proj["repo"]
                access = self.resolve_effective_access(norm_actor, repo, org_id=norm_org)
                if not access["allowed"]:
                    continue
                pending_reviews = self._conn.execute(
                    "SELECT COUNT(*) FROM review_cards WHERE org_id = ? AND repo = ? AND status = 'pending'",
                    (norm_org, repo),
                ).fetchone()[0]
                active_decisions = self._conn.execute(
                    "SELECT COUNT(*) FROM decisions WHERE org_id = ? AND repo = ? AND status = 'current'",
                    (norm_org, repo),
                ).fetchone()[0]
                out.append(
                    {
                        "org_id": norm_org,
                        "repo": repo,
                        "description": proj["description"],
                        "dev_workspace_label": proj["dev_workspace_label"],
                        "prod_workspace_label": proj["prod_workspace_label"] if access["role"] == "owner" else None,
                        "role": access["role"],
                        "permissions": access["permissions"],
                        "pending_reviews": int(pending_reviews),
                        "current_decisions": int(active_decisions),
                    }
                )
        return out

    # ------------------------------------------------------------------
    # Effective Access, Permissions & Team Roster
    # ------------------------------------------------------------------

    def resolve_effective_access(
        self,
        handle: str,
        repo: str,
        *,
        org_id: str | None = None,
    ) -> dict[str, Any]:
        """Compute live effective role and permission toggles for a user on a repository."""
        norm_handle = normalize_handle(handle)
        norm_repo = normalize_repo(repo)
        with self._lock:
            norm_org = normalize_org_id(org_id) if org_id is not None else None
            # A repository slug alone is ambiguous when two organizations
            # independently grant access to the same repository.
            projects = self._conn.execute(
                """
                SELECT p.org_id, m.base_role
                FROM projects p
                JOIN org_members m ON m.org_id = p.org_id
                LEFT JOIN project_permissions g
                  ON g.org_id = p.org_id AND g.repo = p.repo AND g.handle = m.handle
                WHERE p.repo = ? AND m.handle = ? AND (? IS NULL OR p.org_id = ?)
                  AND (m.base_role IN ('owner', 'admin') OR g.handle IS NOT NULL)
                LIMIT 2
                """,
                (norm_repo, norm_handle, norm_org, norm_org),
            ).fetchall()
            if len(projects) != 1:
                return {
                    "allowed": False,
                    "org_id": norm_org,
                    "repo": norm_repo,
                    "role": None,
                    "group_id": None,
                    "group_name": None,
                    "lease_policy": {"actions": [], "collections": [], "ttl_seconds": 3600},
                    "permissions": {
                        "acs_studio_kit": False,
                        "dev_ledger_and_test_data": False,
                        "live_app_data": False,
                        "publisher": False,
                        "working_key_lease": False,
                        "prod_data": False,
                        "server_management": False,
                    },
                }

            chosen_org = projects[0]["org_id"]
            base_role = projects[0]["base_role"]
            perm = self._conn.execute(
                "SELECT * FROM project_permissions WHERE org_id = ? AND repo = ? AND handle = ?",
                (chosen_org, norm_repo, norm_handle),
            ).fetchone()

            group_row = None
            if base_role != "owner" and perm is not None and perm["group_id"]:
                group_row = self._conn.execute(
                    "SELECT * FROM scope_groups WHERE group_id = ? AND org_id = ?",
                    (perm["group_id"], chosen_org),
                ).fetchone()

            if base_role == "owner":
                effective_role = "owner"
                dev_ledger = True
                live_app = True
                publisher = True
                working_lease = True
                group_id = None
                group_name = None
                lease_policy = {
                    "actions": list(VALID_LEASE_ACTIONS),
                    "collections": ["*"],
                    "ttl_seconds": 3600,
                }
            elif group_row is not None:
                raw_role = group_row["base_role"]
                effective_role = raw_role if raw_role in ASSIGNABLE_INVITE_ROLES else base_role
                is_reviewer = effective_role == "reviewer"
                dev_ledger = bool(group_row["dev_ledger_and_test_data"])
                live_app = False if is_reviewer else bool(group_row["live_app_data"])
                publisher = False if is_reviewer else bool(group_row["publisher"])
                working_lease = bool(group_row["working_key_lease"])
                group_id = group_row["group_id"]
                group_name = group_row["name"]
                lease_policy = {
                    "actions": _normalize_lease_actions(
                        json.loads(group_row["lease_actions_json"]),
                        is_reviewer=is_reviewer,
                    ),
                    "collections": _normalize_lease_collections(json.loads(group_row["lease_collections_json"])),
                    "ttl_seconds": _normalize_lease_ttl(group_row["lease_ttl_seconds"]),
                }
            else:
                if perm is not None and perm["role"] in VALID_ROLES and perm["role"] != "owner":
                    effective_role = perm["role"]
                else:
                    effective_role = base_role
                is_reviewer = effective_role == "reviewer"
                dev_ledger = bool(perm and perm["dev_ledger_and_test_data"])
                live_app = False if is_reviewer else bool(perm and perm["live_app_data"])
                publisher = False if is_reviewer else bool(perm and perm["publisher"])
                working_lease = bool(perm and perm["working_key_lease"])
                group_id = None
                group_name = None
                raw_actions = json.loads(perm["lease_actions_json"]) if perm is not None else list(VALID_LEASE_ACTIONS)
                raw_cols = json.loads(perm["lease_collections_json"]) if perm is not None else ["*"]
                raw_ttl = perm["lease_ttl_seconds"] if perm is not None else 3600
                lease_policy = {
                    "actions": _normalize_lease_actions(raw_actions, is_reviewer=is_reviewer),
                    "collections": _normalize_lease_collections(raw_cols),
                    "ttl_seconds": _normalize_lease_ttl(raw_ttl),
                }

            is_owner = effective_role == "owner"

            return {
                "allowed": True,
                "org_id": chosen_org,
                "repo": norm_repo,
                "role": effective_role,
                "group_id": group_id,
                "group_name": group_name,
                "lease_policy": lease_policy,
                "permissions": {
                    "acs_studio_kit": True,
                    "dev_ledger_and_test_data": dev_ledger,
                    "live_app_data": live_app,
                    "publisher": publisher,
                    "working_key_lease": working_lease,
                    "prod_data": live_app,
                    "server_management": is_owner,
                },
            }

    # ------------------------------------------------------------------
    # Saved Team Groups & Per-Member Scopes
    # ------------------------------------------------------------------

    def _narrow_active_leases(
        self, org_id: str, *, repo: str | None = None, handle: str | None = None,
        group_id: str | None = None, deleting_group: bool = False,
    ) -> None:
        """A later grant must never restore scopes removed from an existing token."""
        leases = self._conn.execute(
            """
            SELECT l.lease_id, l.repo, l.handle, l.lane, l.scopes_json, l.collections_json
            FROM key_leases l JOIN project_permissions p USING (org_id, repo, handle)
            WHERE l.org_id = ? AND l.revoked_at IS NULL AND l.expires_at > ?
              AND (p.group_id = ? OR (l.repo = ? AND l.handle = ?))
            """,
            (org_id, self.now(), group_id, repo, handle),
        ).fetchall()
        for lease in leases:
            access = self.resolve_effective_access(lease["handle"], lease["repo"], org_id=org_id)
            if access["role"] == "owner":
                continue
            perms = access["permissions"]
            policy = access["lease_policy"]
            actions = set(json.loads(lease["scopes_json"])).intersection(policy["actions"])
            lane_enabled = (perms["live_app_data"] if lease["lane"] == "prod"
                            else perms["dev_ledger_and_test_data"] or perms["working_key_lease"])
            if deleting_group or not lane_enabled:
                actions.clear()
            collections = json.loads(lease["collections_json"])
            try:
                collections = intersect_collection_patterns(collections, policy["collections"])
            except AuthorizationError:
                actions.clear()
            self._conn.execute(
                """
                UPDATE key_leases SET scopes_json = ?, collections_json = ?,
                    expires_at = MIN(expires_at, created_at + ?)
                WHERE lease_id = ?
                """,
                (json.dumps(sorted(actions)), json.dumps(collections), policy["ttl_seconds"], lease["lease_id"]),
            )

    @staticmethod
    def _serialize_scope_group(row: sqlite3.Row) -> dict[str, Any]:
        is_reviewer = row["base_role"] == "reviewer"
        return {
            "group_id": row["group_id"],
            "org_id": row["org_id"],
            "name": row["name"],
            "description": row["description"],
            "base_role": row["base_role"],
            "dev_ledger_and_test_data": bool(row["dev_ledger_and_test_data"]),
            "live_app_data": False if is_reviewer else bool(row["live_app_data"]),
            "publisher": False if is_reviewer else bool(row["publisher"]),
            "working_key_lease": bool(row["working_key_lease"]),
            "lease_policy": {
                "actions": _normalize_lease_actions(
                    json.loads(row["lease_actions_json"]),
                    is_reviewer=is_reviewer,
                ),
                "collections": _normalize_lease_collections(json.loads(row["lease_collections_json"])),
                "ttl_seconds": _normalize_lease_ttl(row["lease_ttl_seconds"]),
            },
            "created_by": row["created_by"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_scope_groups(self, actor_handle: str, org_id: str) -> list[dict[str, Any]]:
        """List saved team groups visible to members of the organization."""
        norm_actor = normalize_handle(actor_handle)
        norm_org = normalize_org_id(org_id)
        with self._lock:
            self._require_member(norm_org, norm_actor)
            rows = self._conn.execute(
                "SELECT * FROM scope_groups WHERE org_id = ? ORDER BY created_at ASC, name ASC",
                (norm_org,),
            ).fetchall()
        return [self._serialize_scope_group(r) for r in rows]

    def create_scope_group(
        self,
        actor_handle: str,
        org_id: str,
        name: str,
        *,
        description: str = "",
        base_role: str = "collaborator",
        dev_ledger_and_test_data: bool = True,
        live_app_data: bool = False,
        publisher: bool = False,
        working_key_lease: bool = True,
        lease_actions: Any = ("read", "write", "edit"),
        lease_collections: Any = ("*",),
        lease_ttl_seconds: int = 3600,
    ) -> dict[str, Any]:
        """Create a saved team scope group in an organization."""
        norm_actor = normalize_handle(actor_handle)
        norm_org = normalize_org_id(org_id)
        clean_name = (name or "").strip()
        if not clean_name or len(clean_name) > 80:
            raise ValidationError("Group name must be between 1 and 80 characters")
        if base_role not in ASSIGNABLE_INVITE_ROLES:
            raise ValidationError("Group role must be collaborator, reviewer, or admin")
        is_reviewer = base_role == "reviewer"
        if is_reviewer:
            live_app_data = False
            publisher = False
        norm_actions = _normalize_lease_actions(lease_actions, is_reviewer=is_reviewer)
        norm_cols = _normalize_lease_collections(lease_collections)
        norm_ttl = _normalize_lease_ttl(lease_ttl_seconds)

        with self._lock:
            actor = self._require_member(norm_org, norm_actor)
            if ROLE_RANK[actor["base_role"]] < ROLE_RANK["admin"]:
                raise AuthorizationError("Only owners or admins can create team groups")
            if live_app_data and actor["base_role"] != "owner":
                raise AuthorizationError("Only an organization owner can create a group with live app data access")
            ts = self.now()
            group_id = f"grp_{secrets.token_hex(6)}"
            self._conn.execute(
                """
                INSERT INTO scope_groups (
                    group_id, org_id, name, description, base_role,
                    dev_ledger_and_test_data, live_app_data, publisher, working_key_lease,
                    lease_actions_json, lease_collections_json, lease_ttl_seconds,
                    created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    group_id,
                    norm_org,
                    clean_name,
                    (description or "").strip(),
                    base_role,
                    int(bool(dev_ledger_and_test_data)),
                    int(bool(live_app_data)),
                    int(bool(publisher)),
                    int(bool(working_key_lease)),
                    json.dumps(norm_actions),
                    json.dumps(norm_cols),
                    norm_ttl,
                    norm_actor,
                    ts,
                    ts,
                ),
            )
            self._audit(
                norm_org,
                norm_actor,
                "scope_group.created",
                group_id,
                {"name": clean_name, "base_role": base_role, "actions": norm_actions, "collections": norm_cols},
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM scope_groups WHERE group_id = ?", (group_id,)).fetchone()
        return self._serialize_scope_group(row)

    def update_scope_group(
        self,
        actor_handle: str,
        org_id: str,
        group_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        base_role: str | None = None,
        dev_ledger_and_test_data: bool | None = None,
        live_app_data: bool | None = None,
        publisher: bool | None = None,
        working_key_lease: bool | None = None,
        lease_actions: Any = None,
        lease_collections: Any = None,
        lease_ttl_seconds: int | None = None,
    ) -> dict[str, Any]:
        """Update a saved team group; changes take effect immediately for all members in it."""
        norm_actor = normalize_handle(actor_handle)
        norm_org = normalize_org_id(org_id)
        clean_gid = (group_id or "").strip()
        if base_role is not None and base_role not in ASSIGNABLE_INVITE_ROLES:
            raise ValidationError("Group role must be collaborator, reviewer, or admin")

        with self._access_transaction():
            actor = self._require_member(norm_org, norm_actor)
            if ROLE_RANK[actor["base_role"]] < ROLE_RANK["admin"]:
                raise AuthorizationError("Only owners or admins can edit team groups")
            existing = self._conn.execute(
                "SELECT * FROM scope_groups WHERE group_id = ? AND org_id = ?",
                (clean_gid, norm_org),
            ).fetchone()
            if existing is None:
                raise NotFoundError("Team group not found in organization")

            if bool(existing["live_app_data"]) and actor["base_role"] != "owner":
                raise AuthorizationError("Only an organization owner can modify a live app data group")
            if live_app_data is not None and bool(live_app_data) and actor["base_role"] != "owner":
                raise AuthorizationError("Only an organization owner can grant live app data access")

            new_name = existing["name"] if name is None else name.strip()
            if not new_name or len(new_name) > 80:
                raise ValidationError("Group name must be between 1 and 80 characters")
            new_desc = existing["description"] if description is None else description.strip()
            new_role = existing["base_role"] if base_role is None else base_role
            is_reviewer = new_role == "reviewer"

            new_dev = bool(existing["dev_ledger_and_test_data"]) if dev_ledger_and_test_data is None else bool(dev_ledger_and_test_data)
            new_live = False if is_reviewer else (bool(existing["live_app_data"]) if live_app_data is None else bool(live_app_data))
            new_pub = False if is_reviewer else (bool(existing["publisher"]) if publisher is None else bool(publisher))
            new_lease = bool(existing["working_key_lease"]) if working_key_lease is None else bool(working_key_lease)
            new_actions = _normalize_lease_actions(
                json.loads(existing["lease_actions_json"]) if lease_actions is None else lease_actions,
                is_reviewer=is_reviewer,
            )
            new_cols = _normalize_lease_collections(
                json.loads(existing["lease_collections_json"]) if lease_collections is None else lease_collections
            )
            new_ttl = _normalize_lease_ttl(
                existing["lease_ttl_seconds"] if lease_ttl_seconds is None else lease_ttl_seconds
            )
            ts = self.now()
            self._conn.execute(
                """
                UPDATE scope_groups
                SET name = ?, description = ?, base_role = ?,
                    dev_ledger_and_test_data = ?, live_app_data = ?, publisher = ?, working_key_lease = ?,
                    lease_actions_json = ?, lease_collections_json = ?, lease_ttl_seconds = ?, updated_at = ?
                WHERE group_id = ? AND org_id = ?
                """,
                (
                    new_name,
                    new_desc,
                    new_role,
                    int(new_dev),
                    int(new_live),
                    int(new_pub),
                    int(new_lease),
                    json.dumps(new_actions),
                    json.dumps(new_cols),
                    new_ttl,
                    ts,
                    clean_gid,
                    norm_org,
                ),
            )
            self._narrow_active_leases(norm_org, group_id=clean_gid)
            self._audit(
                norm_org,
                norm_actor,
                "scope_group.updated",
                clean_gid,
                {"name": new_name, "base_role": new_role, "actions": new_actions, "collections": new_cols},
            )
            updated = self._conn.execute("SELECT * FROM scope_groups WHERE group_id = ?", (clean_gid,)).fetchone()
        return self._serialize_scope_group(updated)

    def delete_scope_group(self, actor_handle: str, org_id: str, group_id: str) -> dict[str, Any]:
        """Delete a saved team group and fail-closed revoke switches for teammates assigned to it."""
        norm_actor = normalize_handle(actor_handle)
        norm_org = normalize_org_id(org_id)
        clean_gid = (group_id or "").strip()
        with self._access_transaction():
            actor = self._require_member(norm_org, norm_actor)
            if ROLE_RANK[actor["base_role"]] < ROLE_RANK["admin"]:
                raise AuthorizationError("Only owners or admins can delete team groups")
            existing = self._conn.execute(
                "SELECT * FROM scope_groups WHERE group_id = ? AND org_id = ?",
                (clean_gid, norm_org),
            ).fetchone()
            if existing is None:
                raise NotFoundError("Team group not found in organization")
            if bool(existing["live_app_data"]) and actor["base_role"] != "owner":
                raise AuthorizationError("Only an organization owner can delete a live app data group")

            ts = self.now()
            self._narrow_active_leases(norm_org, group_id=clean_gid, deleting_group=True)
            self._conn.execute(
                """
                UPDATE project_permissions
                SET group_id = NULL,
                    role = NULL,
                    dev_ledger_and_test_data = 0,
                    live_app_data = 0,
                    publisher = 0,
                    working_key_lease = 0,
                    updated_at = ?
                WHERE org_id = ? AND group_id = ?
                """,
                (ts, norm_org, clean_gid),
            )
            cancelled = self._conn.execute(
                """UPDATE invites SET status = 'revoked', revoked_at = ?
                   WHERE org_id = ? AND group_id = ? AND status = 'pending' RETURNING invite_id""",
                (ts, norm_org, clean_gid),
            ).fetchall()
            for inv in cancelled:
                self._audit(norm_org, norm_actor, "invite.revoked", inv["invite_id"], {"reason": "scope_group.deleted"})
            self._conn.execute("DELETE FROM scope_groups WHERE group_id = ? AND org_id = ?", (clean_gid, norm_org))
            self._audit(norm_org, norm_actor, "scope_group.deleted", clean_gid, {"name": existing["name"]})
        return {"deleted": True, "group_id": clean_gid}

    def set_project_permissions(
        self,
        actor_handle: str,
        org_id: str,
        repo: str,
        target_handle: str,
        *,
        dev_ledger_and_test_data: bool | None = None,
        live_app_data: bool | None = None,
        publisher: bool | None = None,
        working_key_lease: bool | None = None,
        role: str | None = None,
        group_id: str | None = None,
        lease_actions: Any = None,
        lease_collections: Any = None,
        lease_ttl_seconds: int | None = None,
    ) -> dict[str, Any]:
        """Update per-project permission switches, group assignment, or lease scopes for a teammate."""
        norm_actor = normalize_handle(actor_handle)
        norm_org = normalize_org_id(org_id)
        norm_repo = normalize_repo(repo)
        norm_target = normalize_handle(target_handle)
        if role is not None and role not in VALID_ROLES:
            raise ValidationError("Unsupported role")

        with self._access_transaction():
            actor = self._require_member(norm_org, norm_actor)
            actor_role = actor["base_role"]
            if ROLE_RANK[actor_role] < ROLE_RANK["admin"]:
                raise AuthorizationError("Only owners or admins can update permissions")
            if live_app_data is not None and actor_role != "owner":
                raise AuthorizationError("Only an organization owner can change live app data access")

            self._require_project(norm_org, norm_repo)
            target = self._require_member(norm_org, norm_target)
            target_base_role = target["base_role"]

            if target_base_role == "owner" and actor_role != "owner":
                raise AuthorizationError("Admins cannot modify an owner's permissions")
            if target_base_role == "owner" and group_id:
                raise ValidationError("Organization owners keep full owner access and cannot be assigned to a group")
            if role == "owner" and actor_role != "owner":
                raise AuthorizationError("Only an owner can grant the owner role")
            if role == "owner" and target_base_role != "owner":
                raise AuthorizationError("Cannot promote to organization owner via project switch")

            existing = self._conn.execute(
                "SELECT * FROM project_permissions WHERE org_id = ? AND repo = ? AND handle = ?",
                (norm_org, norm_repo, norm_target),
            ).fetchone()

            cur_role = existing["role"] if existing is not None else None
            cur_group = existing["group_id"] if existing is not None else None
            cur_dev = bool(existing["dev_ledger_and_test_data"]) if existing is not None else False
            cur_live = bool(existing["live_app_data"]) if existing is not None else False
            cur_pub = bool(existing["publisher"]) if existing is not None else False
            cur_lease = bool(existing["working_key_lease"]) if existing is not None else False
            cur_actions = json.loads(existing["lease_actions_json"]) if existing is not None else list(VALID_LEASE_ACTIONS)
            cur_cols = json.loads(existing["lease_collections_json"]) if existing is not None else ["*"]
            cur_ttl = existing["lease_ttl_seconds"] if existing is not None else 3600

            explicit_custom_edit = any(
                v is not None
                for v in (
                    dev_ledger_and_test_data,
                    live_app_data,
                    publisher,
                    working_key_lease,
                    role,
                    lease_actions,
                    lease_collections,
                    lease_ttl_seconds,
                )
            )

            # Seed defaults from current group before detaching if transitioning from grouped -> custom
            if (group_id == "" or (group_id is None and explicit_custom_edit)) and cur_group:
                grp = self._conn.execute(
                    "SELECT * FROM scope_groups WHERE group_id = ? AND org_id = ?",
                    (cur_group, norm_org),
                ).fetchone()
                if grp is not None:
                    cur_role = grp["base_role"]
                    cur_dev = bool(grp["dev_ledger_and_test_data"])
                    cur_live = bool(grp["live_app_data"])
                    cur_pub = bool(grp["publisher"])
                    cur_lease = bool(grp["working_key_lease"])
                    cur_actions = json.loads(grp["lease_actions_json"])
                    cur_cols = json.loads(grp["lease_collections_json"])
                    cur_ttl = grp["lease_ttl_seconds"]

            new_group_id: str | None
            if group_id is not None:
                clean_gid = group_id.strip()
                if clean_gid:
                    grp = self._conn.execute(
                        "SELECT * FROM scope_groups WHERE group_id = ? AND org_id = ?",
                        (clean_gid, norm_org),
                    ).fetchone()
                    if grp is None:
                        raise NotFoundError("Team group not found in organization")
                    if bool(grp["live_app_data"]) and actor_role != "owner":
                        raise AuthorizationError("Only an organization owner can assign teammates to a live app data group")
                    new_group_id = grp["group_id"]
                    new_role = grp["base_role"]
                    new_dev = bool(grp["dev_ledger_and_test_data"])
                    new_live = bool(grp["live_app_data"])
                    new_pub = bool(grp["publisher"])
                    new_lease = bool(grp["working_key_lease"])
                    new_actions = _normalize_lease_actions(
                        json.loads(grp["lease_actions_json"]),
                        is_reviewer=(new_role == "reviewer"),
                    )
                    new_cols = _normalize_lease_collections(json.loads(grp["lease_collections_json"]))
                    new_ttl = _normalize_lease_ttl(grp["lease_ttl_seconds"])
                else:
                    new_group_id = None
                    new_role = role if role is not None else cur_role
                    new_dev = bool(dev_ledger_and_test_data) if dev_ledger_and_test_data is not None else cur_dev
                    new_live = bool(live_app_data) if live_app_data is not None else cur_live
                    new_pub = bool(publisher) if publisher is not None else cur_pub
                    new_lease = bool(working_key_lease) if working_key_lease is not None else cur_lease
                    eff = "owner" if target_base_role == "owner" else (new_role or target_base_role)
                    new_actions = _normalize_lease_actions(
                        cur_actions if lease_actions is None else lease_actions,
                        is_reviewer=(eff == "reviewer"),
                    )
                    new_cols = _normalize_lease_collections(cur_cols if lease_collections is None else lease_collections)
                    new_ttl = _normalize_lease_ttl(cur_ttl if lease_ttl_seconds is None else lease_ttl_seconds)
            else:
                new_group_id = None if explicit_custom_edit else cur_group
                new_role = role if role is not None else cur_role
                new_dev = bool(dev_ledger_and_test_data) if dev_ledger_and_test_data is not None else cur_dev
                new_live = bool(live_app_data) if live_app_data is not None else cur_live
                new_pub = bool(publisher) if publisher is not None else cur_pub
                new_lease = bool(working_key_lease) if working_key_lease is not None else cur_lease
                eff = "owner" if target_base_role == "owner" else (new_role or target_base_role)
                new_actions = _normalize_lease_actions(
                    cur_actions if lease_actions is None else lease_actions,
                    is_reviewer=(eff == "reviewer"),
                )
                new_cols = _normalize_lease_collections(cur_cols if lease_collections is None else lease_collections)
                new_ttl = _normalize_lease_ttl(cur_ttl if lease_ttl_seconds is None else lease_ttl_seconds)

            effective_role = "owner" if target_base_role == "owner" else (new_role or target_base_role)
            if effective_role == "reviewer":
                new_pub = False
                new_live = False
                new_actions = ["read"]

            ts = self.now()
            self._conn.execute(
                """
                INSERT INTO project_permissions (
                    org_id, repo, handle, role, group_id,
                    dev_ledger_and_test_data, live_app_data, publisher, working_key_lease,
                    lease_actions_json, lease_collections_json, lease_ttl_seconds, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(org_id, repo, handle) DO UPDATE SET
                    role = excluded.role,
                    group_id = excluded.group_id,
                    dev_ledger_and_test_data = excluded.dev_ledger_and_test_data,
                    live_app_data = excluded.live_app_data,
                    publisher = excluded.publisher,
                    working_key_lease = excluded.working_key_lease,
                    lease_actions_json = excluded.lease_actions_json,
                    lease_collections_json = excluded.lease_collections_json,
                    lease_ttl_seconds = excluded.lease_ttl_seconds,
                    updated_at = excluded.updated_at
                """,
                (
                    norm_org,
                    norm_repo,
                    norm_target,
                    new_role,
                    new_group_id,
                    int(new_dev),
                    int(new_live),
                    int(new_pub),
                    int(new_lease),
                    json.dumps(new_actions),
                    json.dumps(new_cols),
                    new_ttl,
                    ts,
                ),
            )
            self._narrow_active_leases(norm_org, repo=norm_repo, handle=norm_target)
            self._audit(
                norm_org,
                norm_actor,
                "permissions.updated",
                f"{norm_repo}:{norm_target}",
                {
                    "role": effective_role,
                    "group_id": new_group_id,
                    "dev_ledger_and_test_data": new_dev,
                    "live_app_data": new_live,
                    "publisher": new_pub,
                    "working_key_lease": new_lease,
                    "lease_actions": new_actions,
                    "lease_collections": new_cols,
                    "lease_ttl_seconds": new_ttl,
                },
            )
        return self.resolve_effective_access(norm_target, norm_repo, org_id=norm_org)

    def get_team_roster(
        self,
        actor_handle: str,
        org_id: str,
        *,
        repo: str | None = None,
    ) -> dict[str, Any]:
        """Return organization members, saved scope groups, per-project policies, and pending invites."""
        norm_actor = normalize_handle(actor_handle)
        norm_org = normalize_org_id(org_id)
        norm_repo = normalize_repo(repo) if repo else None
        with self._lock:
            actor = self._require_member(norm_org, norm_actor)
            manages_team = actor["base_role"] in {"owner", "admin"}
            if norm_repo is not None:
                self._require_project(norm_org, norm_repo)
                if not self.resolve_effective_access(norm_actor, norm_repo, org_id=norm_org)["allowed"]:
                    raise AuthorizationError("Caller has no access to this project")
                project_list = [norm_repo]
            else:
                project_list = [
                    r["repo"]
                    for r in self._conn.execute(
                        "SELECT repo FROM projects WHERE org_id = ? ORDER BY repo ASC",
                        (norm_org,),
                    ).fetchall()
                    if manages_team or self.resolve_effective_access(norm_actor, r["repo"], org_id=norm_org)["allowed"]
                ]

            groups = self.list_scope_groups(norm_actor, norm_org)
            groups_by_id = {g["group_id"]: g for g in groups}

            members = self._conn.execute(
                "SELECT handle, email, base_role, joined_at FROM org_members WHERE org_id = ? ORDER BY joined_at ASC, handle ASC",
                (norm_org,),
            ).fetchall()
            member_rows: list[dict[str, Any]] = []
            for m in members:
                per_project: dict[str, Any] = {}
                for proj_repo in project_list:
                    acc = self.resolve_effective_access(m["handle"], proj_repo, org_id=norm_org)
                    per_project[proj_repo] = {
                        "role": acc["role"],
                        "group_id": acc["group_id"],
                        "group_name": acc["group_name"],
                        "lease_policy": acc["lease_policy"],
                        "permissions": acc["permissions"],
                    }
                member_rows.append(
                    {
                        "handle": m["handle"],
                        "email": m["email"],
                        "base_role": m["base_role"],
                        "projects": per_project,
                    }
                )

            invites_raw = self._conn.execute(
                "SELECT * FROM invites WHERE org_id = ? AND status = 'pending' ORDER BY created_at DESC",
                (norm_org,),
            ).fetchall() if manages_team else []
            pending_invites: list[dict[str, Any]] = []
            for inv in invites_raw:
                repos = json.loads(inv["repos_json"])
                if norm_repo is not None and norm_repo not in repos:
                    continue
                gid = inv["group_id"]
                grp = groups_by_id.get(gid) if gid else None
                if grp is not None:
                    inv_role = grp["base_role"]
                    inv_dev = grp["dev_ledger_and_test_data"]
                    inv_live = grp["live_app_data"]
                    inv_pub = grp["publisher"]
                    inv_lease = grp["working_key_lease"]
                    inv_policy = grp["lease_policy"]
                else:
                    inv_role = inv["base_role"]
                    inv_dev = bool(inv["dev_ledger_and_test_data"])
                    inv_live = bool(inv["live_app_data"])
                    inv_pub = bool(inv["publisher"])
                    inv_lease = bool(inv["working_key_lease"])
                    inv_policy = {
                        "actions": _normalize_lease_actions(
                            json.loads(inv["lease_actions_json"]),
                            is_reviewer=(inv_role == "reviewer"),
                        ),
                        "collections": _normalize_lease_collections(json.loads(inv["lease_collections_json"])),
                        "ttl_seconds": _normalize_lease_ttl(inv["lease_ttl_seconds"]),
                    }
                pending_invites.append(
                    {
                        "invite_id": inv["invite_id"],
                        "target_kind": inv["target_kind"],
                        "target_value": inv["target_value"],
                        "repos": repos,
                        "base_role": inv_role,
                        "group_id": grp["group_id"] if grp else None,
                        "group_name": grp["name"] if grp else None,
                        "lease_policy": inv_policy,
                        "dev_ledger_and_test_data": inv_dev,
                        "live_app_data": inv_live,
                        "publisher": inv_pub,
                        "working_key_lease": inv_lease,
                        "github_dispatched": bool(inv["github_dispatched"]),
                        "created_by": inv["created_by"],
                        "created_at": inv["created_at"],
                    }
                )
        return {
            "org_id": norm_org,
            "filter_repo": norm_repo,
            "groups": groups,
            "members": member_rows,
            "pending_invites": pending_invites,
            "owner_only_boundaries": ["server_management", "prod_delete", "prod_bindings", "root_keys"],
        }

    # ------------------------------------------------------------------
    # Direct In-Dashboard Invites & Unified Sessions
    # ------------------------------------------------------------------

    def create_invite(
        self,
        actor_handle: str,
        org_id: str,
        github_handle_or_email: str,
        repos: list[str],
        *,
        base_role: str = "collaborator",
        group_id: str | None = None,
        dev_ledger_and_test_data: bool = False,
        live_app_data: bool = False,
        publisher: bool = False,
        working_key_lease: bool = False,
        lease_actions: Any = None,
        lease_collections: Any = None,
        lease_ttl_seconds: int = 3600,
        github_inviter: Callable[[str, str], bool] | None = None,
    ) -> dict[str, Any]:
        """Invite a teammate directly inside the dashboard with a saved group or custom scope."""
        norm_actor = normalize_handle(actor_handle)
        norm_org = normalize_org_id(org_id)
        target_kind, target_value = normalize_invite_target(github_handle_or_email)
        if base_role not in ASSIGNABLE_INVITE_ROLES:
            raise ValidationError("Invite role must be collaborator, reviewer, or admin")
        if not isinstance(repos, list) or not repos:
            raise ValidationError("At least one project repository must be selected")
        norm_repos = sorted({normalize_repo(r) for r in repos})
        clean_gid = group_id.strip() if isinstance(group_id, str) and group_id.strip() else None

        with self._access_transaction():
            actor = self._require_member(norm_org, norm_actor)
            if ROLE_RANK[actor["base_role"]] < ROLE_RANK["admin"]:
                raise AuthorizationError("Only owners or admins can invite teammates")
            for repo in norm_repos:
                self._require_project(norm_org, repo)

            group_name = None
            if clean_gid is not None:
                grp = self._conn.execute(
                    "SELECT * FROM scope_groups WHERE group_id = ? AND org_id = ?",
                    (clean_gid, norm_org),
                ).fetchone()
                if grp is None:
                    raise NotFoundError("Team group not found in organization")
                if bool(grp["live_app_data"]) and actor["base_role"] != "owner":
                    raise AuthorizationError("Only an organization owner can invite teammates into a live app data group")
                group_name = grp["name"]
                base_role = grp["base_role"]
                dev_ledger_and_test_data = bool(grp["dev_ledger_and_test_data"])
                live_app_data = bool(grp["live_app_data"])
                publisher = bool(grp["publisher"])
                working_key_lease = bool(grp["working_key_lease"])
                norm_actions = _normalize_lease_actions(
                    json.loads(grp["lease_actions_json"]),
                    is_reviewer=(base_role == "reviewer"),
                )
                norm_cols = _normalize_lease_collections(json.loads(grp["lease_collections_json"]))
                norm_ttl = _normalize_lease_ttl(grp["lease_ttl_seconds"])
            else:
                if base_role == "reviewer":
                    publisher = False
                    live_app_data = False
                if live_app_data and actor["base_role"] != "owner":
                    raise AuthorizationError("Only an organization owner can grant live app data access")
                norm_actions = _normalize_lease_actions(
                    lease_actions,
                    is_reviewer=(base_role == "reviewer"),
                )
                norm_cols = _normalize_lease_collections(lease_collections)
                norm_ttl = _normalize_lease_ttl(lease_ttl_seconds)

            dispatched = False
            if github_inviter is not None:
                dispatched = all(bool(github_inviter(repo, target_value)) for repo in norm_repos)

            ts = self.now()
            invite_id = f"inv_{secrets.token_hex(8)}"

            existing_member = None
            active_session = None
            if target_kind == "handle":
                existing_member = self._conn.execute(
                    "SELECT handle FROM org_members WHERE org_id = ? AND handle = ?",
                    (norm_org, target_value),
                ).fetchone()
                if existing_member is None:
                    active_session = self._conn.execute(
                        "SELECT handle, email FROM sessions WHERE handle = ? AND revoked_at IS NULL AND expires_at > ? ORDER BY created_at DESC LIMIT 1",
                        (target_value, ts),
                    ).fetchone()
            else:
                existing_member = self._conn.execute(
                    "SELECT handle FROM org_members WHERE org_id = ? AND email = ?",
                    (norm_org, target_value),
                ).fetchone()
                if existing_member is None:
                    active_session = self._conn.execute(
                        "SELECT handle, email FROM sessions WHERE email = ? AND revoked_at IS NULL AND expires_at > ? ORDER BY created_at DESC LIMIT 1",
                        (target_value, ts),
                    ).fetchone()

            if existing_member is not None or active_session is not None:
                member_handle = existing_member["handle"] if existing_member is not None else active_session["handle"]
                if existing_member is None:
                    member_email = active_session["email"]
                    self._conn.execute(
                        "INSERT INTO org_members (org_id, handle, email, base_role, joined_at) VALUES (?, ?, ?, ?, ?)",
                        (norm_org, member_handle, member_email, base_role, ts),
                    )
                self._conn.execute(
                    """
                    INSERT INTO invites (
                        invite_id, org_id, target_kind, target_value, repos_json, base_role, group_id,
                        dev_ledger_and_test_data, live_app_data, publisher, working_key_lease,
                        lease_actions_json, lease_collections_json, lease_ttl_seconds,
                        status, github_dispatched, created_by, created_at, claimed_by, claimed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'claimed', ?, ?, ?, ?, ?)
                    """,
                    (
                        invite_id,
                        norm_org,
                        target_kind,
                        target_value,
                        json.dumps(norm_repos),
                        base_role,
                        clean_gid,
                        int(bool(dev_ledger_and_test_data)),
                        int(bool(live_app_data)),
                        int(bool(publisher)),
                        int(bool(working_key_lease)),
                        json.dumps(norm_actions),
                        json.dumps(norm_cols),
                        norm_ttl,
                        int(dispatched),
                        norm_actor,
                        ts,
                        member_handle,
                        ts,
                    ),
                )
                for repo in norm_repos:
                    if member_handle != self._require_org(norm_org)["owner_handle"]:
                        self._conn.execute(
                            """
                            INSERT INTO project_permissions (
                                org_id, repo, handle, role, group_id,
                                dev_ledger_and_test_data, live_app_data, publisher, working_key_lease,
                                lease_actions_json, lease_collections_json, lease_ttl_seconds, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(org_id, repo, handle) DO UPDATE SET
                                role = excluded.role,
                                group_id = excluded.group_id,
                                dev_ledger_and_test_data = excluded.dev_ledger_and_test_data,
                                live_app_data = excluded.live_app_data,
                                publisher = excluded.publisher,
                                working_key_lease = excluded.working_key_lease,
                                lease_actions_json = excluded.lease_actions_json,
                                lease_collections_json = excluded.lease_collections_json,
                                lease_ttl_seconds = excluded.lease_ttl_seconds,
                                updated_at = excluded.updated_at
                            """,
                            (
                                norm_org,
                                repo,
                                member_handle,
                                base_role,
                                clean_gid,
                                int(bool(dev_ledger_and_test_data)),
                                int(bool(live_app_data)),
                                int(bool(publisher)),
                                int(bool(working_key_lease)),
                                json.dumps(norm_actions),
                                json.dumps(norm_cols),
                                norm_ttl,
                                ts,
                            ),
                        )
                        self._narrow_active_leases(norm_org, repo=repo, handle=member_handle)
                status = "claimed"
            else:
                self._conn.execute(
                    """
                    INSERT INTO invites (
                        invite_id, org_id, target_kind, target_value, repos_json, base_role, group_id,
                        dev_ledger_and_test_data, live_app_data, publisher, working_key_lease,
                        lease_actions_json, lease_collections_json, lease_ttl_seconds,
                        status, github_dispatched, created_by, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
                    """,
                    (
                        invite_id,
                        norm_org,
                        target_kind,
                        target_value,
                        json.dumps(norm_repos),
                        base_role,
                        clean_gid,
                        int(bool(dev_ledger_and_test_data)),
                        int(bool(live_app_data)),
                        int(bool(publisher)),
                        int(bool(working_key_lease)),
                        json.dumps(norm_actions),
                        json.dumps(norm_cols),
                        norm_ttl,
                        int(dispatched),
                        norm_actor,
                        ts,
                    ),
                )
                status = "pending"

            self._audit(
                norm_org,
                norm_actor,
                "invite.created",
                target_value,
                {
                    "invite_id": invite_id,
                    "repos": norm_repos,
                    "base_role": base_role,
                    "group_id": clean_gid,
                    "live_app_data": bool(live_app_data),
                    "lease_actions": norm_actions,
                    "lease_collections": norm_cols,
                    "status": status,
                    "github_dispatched": dispatched,
                },
            )
        return {
            "invite_id": invite_id,
            "org_id": norm_org,
            "target_kind": target_kind,
            "target_value": target_value,
            "repos": norm_repos,
            "base_role": base_role,
            "group_id": clean_gid,
            "group_name": group_name,
            "lease_policy": {
                "actions": norm_actions,
                "collections": norm_cols,
                "ttl_seconds": norm_ttl,
            },
            "dev_ledger_and_test_data": bool(dev_ledger_and_test_data),
            "live_app_data": bool(live_app_data),
            "publisher": bool(publisher),
            "working_key_lease": bool(working_key_lease),
            "github_dispatched": dispatched,
            "status": status,
        }

    def revoke_invite(self, actor_handle: str, org_id: str, invite_id: str) -> dict[str, Any]:
        """Revoke a pending direct invite so it can no longer be claimed on sign-in."""
        norm_actor = normalize_handle(actor_handle)
        norm_org = normalize_org_id(org_id)
        with self._lock:
            actor = self._require_member(norm_org, norm_actor)
            if ROLE_RANK[actor["base_role"]] < ROLE_RANK["admin"]:
                raise AuthorizationError("Only owners or admins can revoke invites")
            row = self._conn.execute(
                "SELECT * FROM invites WHERE invite_id = ? AND org_id = ?",
                (invite_id.strip(), norm_org),
            ).fetchone()
            if row is None:
                raise NotFoundError("Invite not found in organization")
            ts = self.now()
            self._conn.execute(
                "UPDATE invites SET status = 'revoked', revoked_at = ? WHERE invite_id = ?",
                (ts, row["invite_id"]),
            )
            self._audit(norm_org, norm_actor, "invite.revoked", row["target_value"], {"invite_id": row["invite_id"]})
            self._conn.commit()
        return {"invite_id": row["invite_id"], "status": "revoked"}

    def create_session(
        self,
        github_handle: str,
        *,
        email: str | None = None,
        default_org_id: str | None = None,
        ttl_seconds: int = 86400,
        startup_parent: str | None = None,
        github_access_token: str | None = None,
        github_scopes: str | None = None,
    ) -> dict[str, Any]:
        """Sign a user in, claim any matching pending direct invites, and issue `acs_sess_`."""
        norm_handle = normalize_handle(github_handle)
        norm_email = email.strip().lower() if isinstance(email, str) and email.strip() else None
        if norm_email is not None and not _EMAIL_RE.match(norm_email):
            raise ValidationError("Invalid email format")
        if ttl_seconds < 1 or ttl_seconds > 2592000:
            raise ValidationError("Session TTL out of bounds")
        norm_default_org = normalize_org_id(default_org_id) if default_org_id else None
        clean_gh_token = (
            github_access_token.strip()
            if isinstance(github_access_token, str) and github_access_token.strip()
            else None
        )
        clean_gh_scopes = github_scopes.strip() if isinstance(github_scopes, str) else ""
        has_repo_access = bool(clean_gh_token and _has_repo_scope(clean_gh_scopes))

        raw_token = f"acs_sess_{secrets.token_urlsafe(24)}"
        token_digest = hash_token(raw_token)
        session_id = f"sess_{secrets.token_hex(8)}"
        ts = self.now()
        expires_at = ts + ttl_seconds

        claimed: list[dict[str, Any]] = []
        with self._access_transaction():
            # Claim all pending, unrevoked invites targeting this handle or email.
            pending = self._conn.execute(
                """
                SELECT * FROM invites
                WHERE status = 'pending'
                  AND ((target_kind = 'handle' AND target_value = ?)
                       OR (? IS NOT NULL AND target_kind = 'email' AND target_value = ?))
                ORDER BY created_at ASC
                """,
                (norm_handle, norm_email, norm_email),
            ).fetchall()

            for inv in pending:
                org_id = inv["org_id"]
                repos = json.loads(inv["repos_json"])
                existing_member = self._conn.execute(
                    "SELECT base_role FROM org_members WHERE org_id = ? AND handle = ?",
                    (org_id, norm_handle),
                ).fetchone()
                if existing_member is None:
                    self._conn.execute(
                        "INSERT INTO org_members (org_id, handle, email, base_role, joined_at) VALUES (?, ?, ?, ?, ?)",
                        (org_id, norm_handle, norm_email, inv["base_role"], ts),
                    )
                for repo in repos:
                    self._conn.execute(
                        """
                        INSERT INTO project_permissions (
                            org_id, repo, handle, role, group_id,
                            dev_ledger_and_test_data, live_app_data, publisher, working_key_lease,
                            lease_actions_json, lease_collections_json, lease_ttl_seconds, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(org_id, repo, handle) DO UPDATE SET
                            role = excluded.role,
                            group_id = excluded.group_id,
                            dev_ledger_and_test_data = excluded.dev_ledger_and_test_data,
                            live_app_data = excluded.live_app_data,
                            publisher = excluded.publisher,
                            working_key_lease = excluded.working_key_lease,
                            lease_actions_json = excluded.lease_actions_json,
                            lease_collections_json = excluded.lease_collections_json,
                            lease_ttl_seconds = excluded.lease_ttl_seconds,
                            updated_at = excluded.updated_at
                        """,
                        (
                            org_id,
                            repo,
                            norm_handle,
                            inv["base_role"],
                            inv["group_id"],
                            inv["dev_ledger_and_test_data"],
                            inv["live_app_data"],
                            inv["publisher"],
                            inv["working_key_lease"],
                            inv["lease_actions_json"],
                            inv["lease_collections_json"],
                            inv["lease_ttl_seconds"],
                            ts,
                        ),
                    )
                    self._narrow_active_leases(org_id, repo=repo, handle=norm_handle)
                self._conn.execute(
                    "UPDATE invites SET status = 'claimed', claimed_by = ?, claimed_at = ? WHERE invite_id = ?",
                    (norm_handle, ts, inv["invite_id"]),
                )
                self._audit(
                    org_id,
                    norm_handle,
                    "invite.claimed",
                    norm_handle,
                    {"invite_id": inv["invite_id"], "repos": repos, "base_role": inv["base_role"]},
                )
                claimed.append({"invite_id": inv["invite_id"], "org_id": org_id, "repos": repos})

            self._conn.execute(
                """
                INSERT INTO sessions (
                    session_id, token_hash, handle, email, default_org_id,
                    github_access_token, github_scopes, created_at, expires_at, startup_parent
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    token_digest,
                    norm_handle,
                    norm_email,
                    norm_default_org,
                    clean_gh_token,
                    clean_gh_scopes,
                    ts,
                    expires_at,
                    startup_parent,
                ),
            )

        orgs = self.list_user_orgs(norm_handle)
        return {
            "session_id": session_id,
            "session_token": raw_token,
            "user": {"handle": norm_handle, "email": norm_email},
            "orgs": orgs,
            "claimed_invites": claimed,
            "github_repo_access": has_repo_access,
            "expires_at": expires_at,
        }

    def resolve_session(self, raw_token: str) -> dict[str, Any]:
        """Resolve a live unrevoked, unexpired `acs_sess_` token."""
        token = (raw_token or "").strip()
        if not token.startswith("acs_sess_"):
            raise AuthenticationError("Invalid session token format")
        digest = hash_token(token)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE token_hash = ?",
                (digest,),
            ).fetchone()
            if row is None or not hmac.compare_digest(row["token_hash"], digest):
                raise AuthenticationError("Session not found")
            if row["revoked_at"] is not None:
                raise AuthenticationError("Session has been revoked")
            if self.now() >= float(row["expires_at"]):
                raise AuthenticationError("Session has expired")
            handle = row["handle"]
            email = row["email"]
            default_org = row["default_org_id"]
            has_repo_access = bool(row["github_access_token"] and _has_repo_scope(row["github_scopes"] or ""))
        return {
            "session_id": row["session_id"],
            "expires_at": row["expires_at"],
            "handle": handle,
            "email": email,
            "default_org_id": default_org,
            "github_repo_access": has_repo_access,
            "orgs": self.list_user_orgs(handle),
        }

    def github_for_startup(self, raw_token: str) -> str | None:
        """Follow just the original sign-in for fixed startup reads. Never copy OAuth into a bridge session."""
        with self._lock:
            row = self._conn.execute(
                """SELECT source.github_access_token, source.github_scopes
                   FROM sessions AS client JOIN sessions AS source
                     ON source.session_id = COALESCE(client.startup_parent, client.session_id)
                    AND source.handle = client.handle AND source.startup_parent IS NULL
                   WHERE client.token_hash = ? AND source.revoked_at IS NULL AND client.revoked_at IS NULL
                     AND source.expires_at > ? AND client.expires_at > ?""",
                (hash_token(raw_token), self.now(), self.now()),
            ).fetchone()
            return row[0] if row and _has_repo_scope(row[1] or "") else None

    def get_session_github_credentials(self, raw_token: str) -> tuple[str | None, str]:
        """Return server-side `(github_access_token, github_scopes)` for an active session."""
        token = (raw_token or "").strip()
        if not token.startswith("acs_sess_"):
            raise AuthenticationError("Invalid session token format")
        digest = hash_token(token)
        with self._lock:
            row = self._conn.execute(
                "SELECT token_hash, revoked_at, expires_at, github_access_token, github_scopes FROM sessions WHERE token_hash = ?",
                (digest,),
            ).fetchone()
            if row is None or not hmac.compare_digest(row["token_hash"], digest):
                raise AuthenticationError("Session not found")
            if row["revoked_at"] is not None:
                raise AuthenticationError("Session has been revoked")
            if self.now() >= float(row["expires_at"]):
                raise AuthenticationError("Session has expired")
            return row["github_access_token"], row["github_scopes"] or ""

    def all_session_github_tokens(self) -> tuple[str, ...]:
        """Collect stored GitHub OAuth tokens so responses/errors can scrub them."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT github_access_token FROM sessions WHERE github_access_token IS NOT NULL"
            ).fetchall()
        return tuple(r["github_access_token"] for r in rows if r["github_access_token"])

    def revoke_session(self, raw_token: str) -> bool:
        """Immediately revoke a session token across web and `/mcp`."""
        token = (raw_token or "").strip()
        if not token.startswith("acs_sess_"):
            return False
        digest = hash_token(token)
        with self._lock:
            cur = self._conn.execute(
                "UPDATE sessions SET revoked_at = ? WHERE token_hash = ? AND revoked_at IS NULL",
                (self.now(), digest),
            )
            self._conn.commit()
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Connected AI Apps, Reviews, Decisions & Audit
    # ------------------------------------------------------------------

    def upsert_connected_app(self, handle: str, app_name: str, status: str) -> dict[str, Any]:
        """Track an AI coding app connection status for a teammate."""
        norm_handle = normalize_handle(handle)
        clean_app = (app_name or "").strip()
        if not clean_app:
            raise ValidationError("App name is required")
        if status not in VALID_APP_STATUSES:
            raise ValidationError("Invalid connected app status")
        ts = self.now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO connected_apps (handle, app_name, status, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(handle, app_name) DO UPDATE SET
                    status = excluded.status,
                    updated_at = excluded.updated_at
                """,
                (norm_handle, clean_app, status, ts),
            )
            self._conn.commit()
        return {"handle": norm_handle, "app_name": clean_app, "status": status, "updated_at": ts}

    def list_connected_apps(self, handle: str) -> list[dict[str, Any]]:
        """List connected AI coding app statuses for a user."""
        norm_handle = normalize_handle(handle)
        with self._lock:
            rows = self._conn.execute(
                "SELECT app_name, status, updated_at FROM connected_apps WHERE handle = ? ORDER BY app_name ASC",
                (norm_handle,),
            ).fetchall()
        return [dict(row) for row in rows]

    def create_review_card(
        self,
        actor_handle: str,
        org_id: str,
        repo: str,
        *,
        title: str,
        harness: str,
        summary: str,
        checks: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Create a plain visual pull-request review card in a project."""
        norm_actor = normalize_handle(actor_handle)
        norm_org = normalize_org_id(org_id)
        norm_repo = normalize_repo(repo)
        if not title.strip():
            raise ValidationError("Review title is required")
        with self._lock:
            access = self.resolve_effective_access(norm_actor, norm_repo, org_id=norm_org)
            if not access["allowed"]:
                raise AuthorizationError("Caller has no access to this project")
            if access["role"] == "reviewer":
                raise AuthorizationError("Reviewers cannot open code review cards")
            review_id = f"rev_{secrets.token_hex(6)}"
            ts = self.now()
            checks_list = checks if checks is not None else [
                {"name": "Lint", "status": "passed"},
                {"name": "Tests", "status": "passed"},
                {"name": "Visual Check", "status": "passed"},
            ]
            self._conn.execute(
                """
                INSERT INTO review_cards (
                    review_id, org_id, repo, title, author_handle, harness, summary,
                    checks_json, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    review_id,
                    norm_org,
                    norm_repo,
                    title.strip(),
                    norm_actor,
                    (harness or "Antigravity").strip(),
                    summary.strip(),
                    json.dumps(checks_list),
                    ts,
                    ts,
                ),
            )
            self._audit(norm_org, norm_actor, "review.created", f"{norm_repo}:{review_id}", {"title": title.strip()})
            self._conn.commit()
        return {
            "review_id": review_id,
            "org_id": norm_org,
            "repo": norm_repo,
            "title": title.strip(),
            "author_handle": norm_actor,
            "harness": (harness or "Antigravity").strip(),
            "summary": summary.strip(),
            "checks": checks_list,
            "status": "pending",
        }

    def list_review_cards(self, actor_handle: str, org_id: str, repo: str) -> list[dict[str, Any]]:
        """List plain visual review cards for a project."""
        norm_actor = normalize_handle(actor_handle)
        norm_org = normalize_org_id(org_id)
        norm_repo = normalize_repo(repo)
        with self._lock:
            access = self.resolve_effective_access(norm_actor, norm_repo, org_id=norm_org)
            if not access["allowed"]:
                raise AuthorizationError("Caller has no access to this project")
            rows = self._conn.execute(
                "SELECT * FROM review_cards WHERE org_id = ? AND repo = ? ORDER BY created_at DESC",
                (norm_org, norm_repo),
            ).fetchall()
        return [
            {
                "review_id": r["review_id"],
                "org_id": r["org_id"],
                "repo": r["repo"],
                "title": r["title"],
                "author_handle": r["author_handle"],
                "harness": r["harness"],
                "summary": r["summary"],
                "checks": json.loads(r["checks_json"]),
                "status": r["status"],
                "decided_by": r["decided_by"],
                "decision_note": r["decision_note"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def decide_review_card(
        self,
        actor_handle: str,
        org_id: str,
        repo: str,
        review_id: str,
        *,
        decision: str,
        note: str = "",
    ) -> dict[str, Any]:
        """Record a review verdict while keeping merge approval restricted to owners/admins."""
        norm_actor = normalize_handle(actor_handle)
        norm_org = normalize_org_id(org_id)
        norm_repo = normalize_repo(repo)
        if decision not in VALID_REVIEW_DECISIONS:
            raise ValidationError("Invalid review decision")
        with self._lock:
            access = self.resolve_effective_access(norm_actor, norm_repo, org_id=norm_org)
            if not access["allowed"]:
                raise AuthorizationError("Caller has no access to this project")
            if decision == "approve_and_merge" and ROLE_RANK[access["role"]] < ROLE_RANK["admin"]:
                raise AuthorizationError("Only owners or admins can approve and merge")
            row = self._conn.execute(
                "SELECT * FROM review_cards WHERE review_id = ? AND org_id = ? AND repo = ?",
                (review_id.strip(), norm_org, norm_repo),
            ).fetchone()
            if row is None:
                raise NotFoundError("Review card not found")
            new_status = {
                "approve_and_merge": "merged",
                "approve_visual": "visually_approved",
                "request_changes": "changes_requested",
            }[decision]
            ts = self.now()
            self._conn.execute(
                """
                UPDATE review_cards
                SET status = ?, decided_by = ?, decision_note = ?, updated_at = ?
                WHERE review_id = ?
                """,
                (new_status, norm_actor, note.strip(), ts, row["review_id"]),
            )
            self._audit(
                norm_org,
                norm_actor,
                "review.decided",
                f"{norm_repo}:{row['review_id']}",
                {"decision": decision, "status": new_status},
            )
            self._conn.commit()
        return {
            "review_id": row["review_id"],
            "status": new_status,
            "decided_by": norm_actor,
            "decision_note": note.strip(),
        }

    def record_decision(
        self,
        actor_handle: str,
        org_id: str,
        repo: str,
        *,
        title: str,
        rationale: str = "",
        source: str = "chat_summary",
        supersedes_id: str | None = None,
    ) -> dict[str, Any]:
        """Record a current decision and optionally mark an older project decision superseded."""
        norm_actor = normalize_handle(actor_handle)
        norm_org = normalize_org_id(org_id)
        norm_repo = normalize_repo(repo)
        if not title.strip():
            raise ValidationError("Decision title is required")
        with self._lock:
            access = self.resolve_effective_access(norm_actor, norm_repo, org_id=norm_org)
            if not access["allowed"]:
                raise AuthorizationError("Caller has no access to this project")
            if access["role"] == "reviewer":
                raise AuthorizationError("Reviewers cannot record architectural decisions")
            sup_clean = supersedes_id.strip() if isinstance(supersedes_id, str) and supersedes_id.strip() else None
            if sup_clean is not None:
                prev = self._conn.execute(
                    "SELECT decision_id FROM decisions WHERE decision_id = ? AND org_id = ? AND repo = ?",
                    (sup_clean, norm_org, norm_repo),
                ).fetchone()
                if prev is None:
                    raise NotFoundError("Superseded decision not found in project")
                self._conn.execute(
                    "UPDATE decisions SET status = 'superseded' WHERE decision_id = ?",
                    (sup_clean,),
                )
            decision_id = f"dec_{secrets.token_hex(6)}"
            ts = self.now()
            self._conn.execute(
                """
                INSERT INTO decisions (
                    decision_id, org_id, repo, title, rationale, source, status, supersedes_id, created_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'current', ?, ?, ?)
                """,
                (decision_id, norm_org, norm_repo, title.strip(), rationale.strip(), source.strip(), sup_clean, norm_actor, ts),
            )
            self._audit(
                norm_org,
                norm_actor,
                "decision.recorded",
                f"{norm_repo}:{decision_id}",
                {"supersedes_id": sup_clean},
            )
            self._conn.commit()
        return {
            "decision_id": decision_id,
            "org_id": norm_org,
            "repo": norm_repo,
            "title": title.strip(),
            "rationale": rationale.strip(),
            "source": source.strip(),
            "status": "current",
            "supersedes_id": sup_clean,
        }

    def list_decisions(self, actor_handle: str, org_id: str, repo: str) -> list[dict[str, Any]]:
        """List current and superseded decisions for a project."""
        norm_actor = normalize_handle(actor_handle)
        norm_org = normalize_org_id(org_id)
        norm_repo = normalize_repo(repo)
        with self._lock:
            access = self.resolve_effective_access(norm_actor, norm_repo, org_id=norm_org)
            if not access["allowed"]:
                raise AuthorizationError("Caller has no access to this project")
            rows = self._conn.execute(
                "SELECT * FROM decisions WHERE org_id = ? AND repo = ? ORDER BY created_at DESC",
                (norm_org, norm_repo),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_audit_events(self, actor_handle: str, org_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        """Return recent audit events for an organization (`owner` or `admin` only)."""
        norm_actor = normalize_handle(actor_handle)
        norm_org = normalize_org_id(org_id)
        capped = max(1, min(int(limit), 500))
        with self._lock:
            member = self._require_member(norm_org, norm_actor)
            if ROLE_RANK[member["base_role"]] < ROLE_RANK["admin"]:
                raise AuthorizationError("Only owners or admins can view the audit log")
            rows = self._conn.execute(
                "SELECT * FROM audit_events WHERE org_id = ? ORDER BY event_id DESC LIMIT ?",
                (norm_org, capped),
            ).fetchall()
        return [
            {
                "event_id": r["event_id"],
                "org_id": r["org_id"],
                "actor_handle": r["actor_handle"],
                "action": r["action"],
                "target": r["target"],
                "detail": json.loads(r["detail_json"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]
