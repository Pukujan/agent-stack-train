"""Role-gated key broker and multi-encoding secret scrubber for ACS.

Keeps raw Octo workspace keys, Vault relay tokens, and test credentials
server-side. Teammates and AI coding agents receive short-lived, revocable
``acs_lease_...`` tokens scoped strictly to a project's ``dev_test`` lane
(Engineering Ledger + Test/Staging Data), while ``prod`` and
``server_management`` remain strictly owner-only.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from .workspace_store import (
    ROLE_RANK,
    VALID_LANES,
    AuthenticationError,
    AuthorizationError,
    NotFoundError,
    ValidationError,
    WorkspaceError,
    WorkspaceStore,
    hash_token,
    normalize_handle,
    normalize_org_id,
    normalize_repo,
)

VALID_BROKER_ACTIONS = frozenset({"read", "write", "delete"})
_NON_OWNER_LEASE_SCOPES = frozenset({"read", "write"})

_ENV_SECRET_NAMES = (
    "OCTO_SANDBOX_WS_KEY",
    "OCTO_STACK_WS_KEY",
    "OCTO_WS_KEY",
    "OCTO_MFA_SECRET",
    "AGENT_STACK_MCP_TOKEN",
    "COMMAND_CENTER_PUBLISH_TOKEN",
    "COMMAND_CENTER_PUBLISH_TOKENS",
    "PUBLISH_TOKEN",
    "GH_TOKEN",
    "GITHUB_TOKEN",
)


def _secret_variants(secret: str) -> list[str]:
    variants = {
        secret,
        urllib.parse.quote(secret, safe=""),
        urllib.parse.quote_plus(secret),
        base64.b64encode(secret.encode("utf-8")).decode("ascii"),
        base64.b64encode(f":{secret}".encode("utf-8")).decode("ascii"),
        base64.b64encode(f"user:{secret}".encode("utf-8")).decode("ascii"),
        base64.urlsafe_b64encode(secret.encode("utf-8")).decode("ascii"),
    }
    return sorted((v for v in variants if v and len(v) >= 4), key=len, reverse=True)


def scrub_secret_variants(
    value: Any,
    extra_secrets: tuple[str, ...] = (),
    *,
    mask_acs_tokens: bool = True,
) -> Any:
    """Recursively scrub raw, URL-encoded, Base64, and Basic-auth secret forms."""
    raw_candidates: list[str] = [s for s in extra_secrets if isinstance(s, str) and len(s) >= 4]
    for env_name in _ENV_SECRET_NAMES:
        val = os.environ.get(env_name, "")
        if val and len(val) >= 4:
            raw_candidates.append(val)

    all_variants: list[str] = []
    for candidate in raw_candidates:
        all_variants.extend(_secret_variants(candidate))
    all_variants = sorted(set(all_variants), key=len, reverse=True)

    if isinstance(value, str):
        masked = value
        for variant in all_variants:
            if variant in masked:
                masked = masked.replace(variant, "[REDACTED]")
        masked = re.sub(r"\bocto_(?:live|test)_(?:ws|acc)_[A-Za-z0-9_-]{6,}\b", "[REDACTED_OCTO_KEY]", masked)
        masked = re.sub(r"\bocto_vault_[A-Za-z0-9_-]{6,}\b", "[REDACTED_VAULT_TOKEN]", masked)
        masked = re.sub(r"\b(?:gh[pousr]_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{10,})\b", "[REDACTED_GH_TOKEN]", masked)
        if mask_acs_tokens:
            masked = re.sub(r"\bacs_(?:sess|lease)_[A-Za-z0-9_-]{6,}\b", "[REDACTED_ACS_TOKEN]", masked)
        masked = re.sub(r"((?:Bearer|Basic)\s+)[A-Za-z0-9._~+/=-]{10,}", r"\1[REDACTED]", masked)
        return masked
    if isinstance(value, list):
        return [scrub_secret_variants(item, extra_secrets, mask_acs_tokens=mask_acs_tokens) for item in value]
    if isinstance(value, tuple):
        return [scrub_secret_variants(item, extra_secrets, mask_acs_tokens=mask_acs_tokens) for item in value]
    if isinstance(value, dict):
        return {
            key: scrub_secret_variants(val, extra_secrets, mask_acs_tokens=mask_acs_tokens)
            for key, val in value.items()
        }
    return value


def _default_upstream_executor(
    binding: dict[str, Any],
    action: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Forward an authorized broker call to Octo's capabilities/RAG/relay endpoint."""
    octo_base = (os.environ.get("OCTO_URL") or "https://octodb.design-bakery.com/api").rstrip("/")
    path = (payload.get("path") or "/capabilities").strip()
    if not path.startswith("/"):
        path = "/" + path
    if ".." in path:
        raise ValidationError("Invalid upstream path")
    method = "GET" if action == "read" and not payload.get("body") else "POST"
    body_bytes = json.dumps(payload["body"]).encode("utf-8") if payload.get("body") is not None else None
    headers = {
        "Authorization": f"Bearer {binding['upstream_secret']}",
        "User-Agent": "agent-stack-broker",
    }
    if body_bytes is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{octo_base}{path}", data=body_bytes, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = {"text": raw}
            return {"status": resp.status, "lane": binding["lane"], "target_ref": binding["target_ref"], "data": parsed}
    except urllib.error.HTTPError as exc:
        return {"status": exc.code, "lane": binding["lane"], "target_ref": binding["target_ref"], "error": exc.reason}


class KeyBroker:
    """Server-side secret binder and scoped-lease executor for ACS projects."""

    def __init__(
        self,
        store: WorkspaceStore,
        *,
        upstream_executor: Callable[[dict[str, Any], str, dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self._store = store
        self._upstream = upstream_executor or _default_upstream_executor

    def all_upstream_secrets(self) -> tuple[str, ...]:
        """Collect all stored binding secrets so every output/error scrubs them."""
        with self._store._lock:  # noqa: SLF001
            rows = self._store._conn.execute("SELECT secret_ciphertext FROM key_bindings").fetchall()  # noqa: SLF001
        return tuple(r["secret_ciphertext"] for r in rows if r["secret_ciphertext"])

    def register_binding(
        self,
        actor_handle: str,
        org_id: str,
        repo: str,
        *,
        lane: str,
        target_ref: str,
        upstream_secret: str,
        allowed_actions: tuple[str, ...] = ("read", "write"),
    ) -> dict[str, Any]:
        """Register or replace an upstream key binding for a project's `dev_test` or `prod` lane."""
        norm_actor = normalize_handle(actor_handle)
        norm_org = normalize_org_id(org_id)
        norm_repo = normalize_repo(repo)
        if lane not in VALID_LANES:
            raise ValidationError("Lane must be dev_test or prod")
        clean_ref = (target_ref or "").strip()
        clean_secret = (upstream_secret or "").strip()
        if not clean_ref or not clean_secret:
            raise ValidationError("Both target_ref and upstream_secret are required")
        actions = sorted({a for a in allowed_actions if a in VALID_BROKER_ACTIONS})
        if not actions:
            raise ValidationError("At least one valid action is required")

        with self._store._lock:  # noqa: SLF001
            self._store._require_project(norm_org, norm_repo)  # noqa: SLF001
            access = self._store.resolve_effective_access(norm_actor, norm_repo, org_id=norm_org)
            if not access["allowed"]:
                raise AuthorizationError("Caller is not a member of this organization")
            if lane == "prod" and access["role"] != "owner":
                raise AuthorizationError("Production bindings are strictly owner-only")
            if ROLE_RANK[access["role"]] < ROLE_RANK["admin"]:
                raise AuthorizationError("Only owners or admins can configure key bindings")
            if lane != "prod" and "delete" in actions and access["role"] != "owner":
                actions = [a for a in actions if a != "delete"]

            binding_id = f"bind_{secrets.token_hex(6)}"
            fingerprint = hashlib.sha256(clean_secret.encode("utf-8")).hexdigest()[:10]
            ts = self._store.now()
            self._store._conn.execute(  # noqa: SLF001
                """
                INSERT INTO key_bindings (
                    binding_id, org_id, repo, lane, target_ref, secret_ciphertext,
                    secret_fingerprint, allowed_actions_json, created_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(org_id, repo, lane) DO UPDATE SET
                    target_ref = excluded.target_ref,
                    secret_ciphertext = excluded.secret_ciphertext,
                    secret_fingerprint = excluded.secret_fingerprint,
                    allowed_actions_json = excluded.allowed_actions_json,
                    created_by = excluded.created_by,
                    created_at = excluded.created_at
                """,
                (
                    binding_id,
                    norm_org,
                    norm_repo,
                    lane,
                    clean_ref,
                    clean_secret,
                    fingerprint,
                    json.dumps(actions),
                    norm_actor,
                    ts,
                ),
            )
            self._store._audit(  # noqa: SLF001
                norm_org,
                norm_actor,
                "key_binding.saved",
                f"{norm_repo}:{lane}",
                {"target_ref": clean_ref, "fingerprint": fingerprint, "actions": actions},
            )
            self._store._conn.commit()  # noqa: SLF001
            saved = self._store._conn.execute(  # noqa: SLF001
                "SELECT binding_id, org_id, repo, lane, target_ref, secret_fingerprint, allowed_actions_json, created_at FROM key_bindings WHERE org_id = ? AND repo = ? AND lane = ?",
                (norm_org, norm_repo, lane),
            ).fetchone()

        return {
            "binding_id": saved["binding_id"],
            "org_id": saved["org_id"],
            "repo": saved["repo"],
            "lane": saved["lane"],
            "target_ref": saved["target_ref"],
            "secret_fingerprint": saved["secret_fingerprint"],
            "allowed_actions": json.loads(saved["allowed_actions_json"]),
            "created_at": saved["created_at"],
        }

    def list_bindings(self, actor_handle: str, org_id: str, repo: str) -> list[dict[str, Any]]:
        """List non-secret binding metadata visible to the caller's role."""
        norm_actor = normalize_handle(actor_handle)
        norm_org = normalize_org_id(org_id)
        norm_repo = normalize_repo(repo)
        with self._store._lock:  # noqa: SLF001
            self._store._require_project(norm_org, norm_repo)  # noqa: SLF001
            access = self._store.resolve_effective_access(norm_actor, norm_repo, org_id=norm_org)
            if not access["allowed"]:
                raise AuthorizationError("Caller has no access to this project")
            rows = self._store._conn.execute(  # noqa: SLF001
                "SELECT binding_id, org_id, repo, lane, target_ref, secret_fingerprint, allowed_actions_json, created_at FROM key_bindings WHERE org_id = ? AND repo = ? ORDER BY lane ASC",
                (norm_org, norm_repo),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            if r["lane"] == "prod" and access["role"] != "owner":
                continue
            out.append(
                {
                    "binding_id": r["binding_id"],
                    "org_id": r["org_id"],
                    "repo": r["repo"],
                    "lane": r["lane"],
                    "target_ref": r["target_ref"],
                    "secret_fingerprint": r["secret_fingerprint"],
                    "allowed_actions": json.loads(r["allowed_actions_json"]),
                    "created_at": r["created_at"],
                }
            )
        return out

    def mint_lease(
        self,
        actor_handle: str,
        org_id: str,
        repo: str,
        *,
        lane: str = "dev_test",
        ttl_seconds: int = 3600,
        scopes: tuple[str, ...] | list[str] = ("read", "write"),
    ) -> dict[str, Any]:
        """Mint a short-lived, revocable `acs_lease_` token pinned to one project lane."""
        norm_actor = normalize_handle(actor_handle)
        norm_org = normalize_org_id(org_id)
        norm_repo = normalize_repo(repo)
        if lane == "server_management":
            raise AuthorizationError("Server Management is strictly owner-only and never leased")
        if lane not in VALID_LANES:
            raise ValidationError("Lane must be dev_test or prod")
        if not isinstance(ttl_seconds, int) or ttl_seconds < 1 or ttl_seconds > 86400:
            raise ValidationError("Lease TTL must be between 1 and 86400 seconds")

        requested_scopes = sorted({str(s).strip().lower() for s in scopes if str(s).strip()})
        if not requested_scopes:
            raise ValidationError("At least one lease scope is required")
        if "server_management" in requested_scopes:
            raise AuthorizationError("Server Management scope cannot be leased")

        with self._store._lock:  # noqa: SLF001
            self._store._require_project(norm_org, norm_repo)  # noqa: SLF001
            access = self._store.resolve_effective_access(norm_actor, norm_repo, org_id=norm_org)
            if not access["allowed"]:
                raise AuthorizationError("Caller has no access to this project")

            is_owner = access["role"] == "owner"
            perms = access["permissions"]
            if not is_owner:
                if any(s not in _NON_OWNER_LEASE_SCOPES for s in requested_scopes):
                    raise AuthorizationError("Non-owners may only lease read or write")
                if lane == "prod":
                    if access["role"] == "reviewer" or not perms["live_app_data"]:
                        raise AuthorizationError("Live app data access is not enabled for this teammate")
                elif not (perms["working_key_lease"] or perms["dev_ledger_and_test_data"]):
                    raise AuthorizationError("Working key lease is not enabled for this teammate")
                if access["role"] == "reviewer" and "write" in requested_scopes:
                    raise AuthorizationError("Reviewers are read-only and cannot lease write scope")
            else:
                if any(s not in VALID_BROKER_ACTIONS for s in requested_scopes):
                    raise ValidationError("Invalid scope requested")

            binding = self._store._conn.execute(  # noqa: SLF001
                "SELECT binding_id, allowed_actions_json FROM key_bindings WHERE org_id = ? AND repo = ? AND lane = ?",
                (norm_org, norm_repo, lane),
            ).fetchone()
            if binding is None:
                raise NotFoundError("No key binding configured for this project lane")

            allowed_on_binding = set(json.loads(binding["allowed_actions_json"]))
            if not set(requested_scopes).issubset(allowed_on_binding):
                raise AuthorizationError("Requested scopes exceed configured lane binding")

            raw_lease = f"acs_lease_{secrets.token_urlsafe(24)}"
            lease_id = f"lease_{secrets.token_hex(8)}"
            ts = self._store.now()
            expires_at = ts + ttl_seconds
            self._store._conn.execute(  # noqa: SLF001
                """
                INSERT INTO key_leases (
                    lease_id, token_hash, org_id, repo, handle, lane, scopes_json, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    lease_id,
                    hash_token(raw_lease),
                    norm_org,
                    norm_repo,
                    norm_actor,
                    lane,
                    json.dumps(requested_scopes),
                    ts,
                    expires_at,
                ),
            )
            self._store._audit(  # noqa: SLF001
                norm_org,
                norm_actor,
                "lease.minted",
                f"{norm_repo}:{lane}",
                {"lease_id": lease_id, "scopes": requested_scopes, "expires_at": expires_at},
            )
            self._store._conn.commit()  # noqa: SLF001

        return {
            "lease_id": lease_id,
            "lease_token": raw_lease,
            "org_id": norm_org,
            "repo": norm_repo,
            "lane": lane,
            "scopes": requested_scopes,
            "expires_at": expires_at,
        }

    def revoke_lease(self, actor_handle: str, org_id: str, lease_id: str) -> dict[str, Any]:
        """Revoke a scoped lease immediately."""
        norm_actor = normalize_handle(actor_handle)
        norm_org = normalize_org_id(org_id)
        with self._store._lock:  # noqa: SLF001
            member = self._store._require_member(norm_org, norm_actor)  # noqa: SLF001
            row = self._store._conn.execute(  # noqa: SLF001
                "SELECT * FROM key_leases WHERE lease_id = ? AND org_id = ?",
                (lease_id.strip(), norm_org),
            ).fetchone()
            if row is None:
                raise NotFoundError("Lease not found in organization")
            if row["handle"] != norm_actor and ROLE_RANK[member["base_role"]] < ROLE_RANK["admin"]:
                raise AuthorizationError("Only owners, admins, or the lease holder can revoke a lease")
            self._store._conn.execute(  # noqa: SLF001
                "UPDATE key_leases SET revoked_at = ? WHERE lease_id = ?",
                (self._store.now(), row["lease_id"]),
            )
            self._store._audit(  # noqa: SLF001
                norm_org,
                norm_actor,
                "lease.revoked",
                f"{row['repo']}:{row['lane']}",
                {"lease_id": row["lease_id"]},
            )
            self._store._conn.commit()  # noqa: SLF001
        return {"lease_id": row["lease_id"], "status": "revoked"}

    def execute_brokered(
        self,
        credential: str,
        org_id: str,
        repo: str,
        *,
        lane: str = "dev_test",
        action: str = "read",
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute an authorized upstream action via lease or session, scrubbing all secrets."""
        cred = (credential or "").strip()
        if not cred:
            raise AuthenticationError("Credential is required")
        norm_org = normalize_org_id(org_id)
        norm_repo = normalize_repo(repo)
        if lane == "server_management" or action == "server_management":
            raise AuthorizationError("Server Management is strictly owner-only")
        if lane not in VALID_LANES:
            raise ValidationError("Lane must be dev_test or prod")
        if action not in VALID_BROKER_ACTIONS:
            raise ValidationError("Action must be read, write, or delete")

        all_secrets = self.all_upstream_secrets() + (cred,)

        with self._store._lock:  # noqa: SLF001
            if cred.startswith("acs_lease_"):
                digest = hash_token(cred)
                lease = self._store._conn.execute(  # noqa: SLF001
                    "SELECT * FROM key_leases WHERE token_hash = ?",
                    (digest,),
                ).fetchone()
                if lease is None or not hmac.compare_digest(lease["token_hash"], digest):
                    raise AuthenticationError("Lease not found")
                if lease["revoked_at"] is not None:
                    raise AuthenticationError("Lease has been revoked")
                if self._store.now() >= float(lease["expires_at"]):
                    raise AuthenticationError("Lease has expired")
                if lease["org_id"] != norm_org or lease["repo"] != norm_repo:
                    raise AuthorizationError("Lease is pinned to a different organization or repository")
                if lease["lane"] != lane:
                    raise AuthorizationError("Lease is pinned to a different data lane")
                lease_scopes = set(json.loads(lease["scopes_json"]))
                if action not in lease_scopes:
                    raise AuthorizationError("Action exceeds lease scopes")
                actor_handle = lease["handle"]
            elif cred.startswith("acs_sess_"):
                sess = self._store.resolve_session(cred)
                actor_handle = sess["handle"]
            else:
                raise AuthenticationError("Unsupported credential format")

            self._store._require_project(norm_org, norm_repo)  # noqa: SLF001
            access = self._store.resolve_effective_access(actor_handle, norm_repo, org_id=norm_org)
            if not access["allowed"]:
                raise AuthorizationError("Teammate no longer belongs to this project")

            is_owner = access["role"] == "owner"
            perms = access["permissions"]
            if not is_owner:
                if lane == "prod":
                    if access["role"] == "reviewer" or not perms["live_app_data"]:
                        raise AuthorizationError("Live app data access has been switched off for this teammate")
                elif not (perms["working_key_lease"] or perms["dev_ledger_and_test_data"]):
                    raise AuthorizationError("Project data and key access has been switched off")
                if access["role"] == "reviewer" and action != "read":
                    raise AuthorizationError("Reviewers are read-only")
                if action == "delete":
                    raise AuthorizationError("Delete action is strictly owner-only")

            binding = self._store._conn.execute(  # noqa: SLF001
                "SELECT * FROM key_bindings WHERE org_id = ? AND repo = ? AND lane = ?",
                (norm_org, norm_repo, lane),
            ).fetchone()
            if binding is None:
                raise NotFoundError("No key binding configured for this project lane")
            allowed_on_binding = set(json.loads(binding["allowed_actions_json"]))
            if action not in allowed_on_binding:
                raise AuthorizationError("Action is not permitted on this binding")

            binding_ctx = {
                "binding_id": binding["binding_id"],
                "org_id": binding["org_id"],
                "repo": binding["repo"],
                "lane": binding["lane"],
                "target_ref": binding["target_ref"],
                "upstream_secret": binding["secret_ciphertext"],
            }
            all_secrets = all_secrets + (binding["secret_ciphertext"],)

        try:
            raw_result = self._upstream(binding_ctx, action, payload or {})
        except Exception as exc:
            scrubbed_err = scrub_secret_variants(str(exc), all_secrets, mask_acs_tokens=True)
            raise WorkspaceError(f"Upstream broker call failed: {scrubbed_err}") from None

        with self._store._lock:  # noqa: SLF001
            self._store._audit(  # noqa: SLF001
                norm_org,
                actor_handle,
                "broker.executed",
                f"{norm_repo}:{lane}",
                {"action": action, "target_ref": binding_ctx["target_ref"]},
            )
            self._store._conn.commit()  # noqa: SLF001

        return scrub_secret_variants(raw_result, all_secrets, mask_acs_tokens=True)
