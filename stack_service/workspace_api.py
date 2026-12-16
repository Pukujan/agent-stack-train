"""HTTP REST route dispatcher for the ACS multitenant workspace and key broker.

Pure Python 3.11+ stdlib. Mounted under ``/api/workspace/*`` by ``mcp_server.py``.
Every response and error passes through ``scrub_secret_variants`` so upstream
secrets never reach browser or agent clients.
"""

from __future__ import annotations

import json
import urllib.parse
from typing import Any, Callable

from .key_broker import KeyBroker, scrub_secret_variants
from .workspace_store import (
    AuthenticationError,
    NotFoundError,
    ValidationError,
    WorkspaceError,
    WorkspaceStore,
)


def _bearer(headers: Any) -> str:
    raw = (headers.get("Authorization") or "").strip() if headers else ""
    if not raw.startswith("Bearer "):
        return ""
    return raw[len("Bearer ") :].strip()


def _parse_json_body(raw_body: bytes | str | None) -> dict[str, Any]:
    if raw_body is None or raw_body == b"" or raw_body == "":
        return {}
    text = raw_body.decode("utf-8", errors="replace") if isinstance(raw_body, bytes) else raw_body
    if not text.strip():
        return {}
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        raise ValidationError(f"Invalid JSON request body: {exc}") from None
    if not isinstance(parsed, dict):
        raise ValidationError("JSON request body must be an object")
    return parsed


def _require_session(headers: Any, store: WorkspaceStore) -> tuple[str, dict[str, Any]]:
    token = _bearer(headers)
    if not token:
        raise AuthenticationError("Missing bearer session token")
    return token, store.resolve_session(token)


def handle_workspace_http(
    method: str,
    raw_path: str,
    headers: Any,
    raw_body: bytes | str | None,
    *,
    store: WorkspaceStore,
    broker: KeyBroker,
    github_user_resolver: Callable[[str], tuple[str, str | None] | None] | None = None,
    github_inviter: Callable[[str, str], bool] | None = None,
) -> tuple[int, Any]:
    """Dispatch one `/api/workspace/*` HTTP request and return `(status_code, json_payload)`."""
    split = urllib.parse.urlsplit(raw_path)
    path = urllib.parse.unquote(split.path)
    query = urllib.parse.parse_qs(split.query)
    upper_method = method.upper()
    upstream_secrets = broker.all_upstream_secrets()

    def _finish(status: int, body: Any, *, mask_acs_tokens: bool = True) -> tuple[int, Any]:
        cleaned = scrub_secret_variants(body, upstream_secrets, mask_acs_tokens=mask_acs_tokens)
        return status, cleaned

    try:
        if not path.startswith("/api/workspace"):
            raise NotFoundError("Endpoint not found")

        rel = path[len("/api/workspace") :] or "/"
        parts = [seg for seg in rel.split("/") if seg]

        # 1. Auth endpoints
        if upper_method == "POST" and parts == ["auth", "session"]:
            body = _parse_json_body(raw_body)
            if github_user_resolver is not None:
                gh_token = str(body.get("github_token") or "").strip()
                if not gh_token:
                    raise AuthenticationError("GitHub OAuth token is required")
                resolved = github_user_resolver(gh_token)
                if not resolved:
                    raise AuthenticationError("GitHub token verification failed")
                handle, email = resolved
            else:
                handle = str(body.get("github_handle") or "").strip()
                email = body.get("email")
                if not handle:
                    raise ValidationError("github_handle is required")
            ttl = int(body.get("ttl_seconds") or 86400)
            result = store.create_session(
                handle,
                email=email,
                default_org_id=body.get("org_id"),
                ttl_seconds=ttl,
            )
            return _finish(200, result, mask_acs_tokens=False)

        if upper_method == "POST" and parts == ["auth", "logout"]:
            token = _bearer(headers)
            if not token:
                raise AuthenticationError("Missing bearer session token")
            revoked = store.revoke_session(token)
            return _finish(200, {"revoked": revoked})

        # 2. Current user & connected AI apps
        if upper_method == "GET" and parts == ["me"]:
            _, sess = _require_session(headers, store)
            return _finish(
                200,
                {
                    "user": {"handle": sess["handle"], "email": sess["email"]},
                    "default_org_id": sess["default_org_id"],
                    "orgs": sess["orgs"],
                    "connected_apps": store.list_connected_apps(sess["handle"]),
                },
            )

        if upper_method == "POST" and parts == ["me", "apps"]:
            _, sess = _require_session(headers, store)
            body = _parse_json_body(raw_body)
            app_info = store.upsert_connected_app(
                sess["handle"],
                str(body.get("app_name") or ""),
                str(body.get("status") or ""),
            )
            return _finish(200, app_info)

        # 3. Broker execute (accepts either acs_lease_ or acs_sess_)
        if upper_method == "POST" and parts == ["broker", "execute"]:
            cred = _bearer(headers)
            if not cred:
                raise AuthenticationError("Missing bearer lease or session token")
            body = _parse_json_body(raw_body)
            result = broker.execute_brokered(
                cred,
                str(body.get("org_id") or ""),
                str(body.get("repo") or ""),
                lane=str(body.get("lane") or "dev_test"),
                action=str(body.get("action") or "read"),
                payload=body.get("payload") if isinstance(body.get("payload"), dict) else {},
            )
            return _finish(200, result)

        # 4. Organization creation
        if upper_method == "POST" and parts == ["orgs"]:
            _, sess = _require_session(headers, store)
            body = _parse_json_body(raw_body)
            created = store.create_organization(
                str(body.get("org_id") or ""),
                str(body.get("name") or ""),
                sess["handle"],
            )
            return _finish(201, created)

        # 5. Organization-scoped routes: /orgs/{org_id}/...
        if len(parts) >= 3 and parts[0] == "orgs":
            org_id = parts[1]
            sub = parts[2:]

            if upper_method == "GET" and sub == ["projects"]:
                _, sess = _require_session(headers, store)
                return _finish(200, {"org_id": org_id, "projects": store.list_org_projects(sess["handle"], org_id)})

            if upper_method == "POST" and sub == ["projects"]:
                _, sess = _require_session(headers, store)
                body = _parse_json_body(raw_body)
                proj = store.add_project(
                    sess["handle"],
                    org_id,
                    str(body.get("repo") or ""),
                    description=str(body.get("description") or ""),
                    dev_workspace_label=str(body.get("dev_workspace_label") or ""),
                    prod_workspace_label=str(body.get("prod_workspace_label") or ""),
                )
                return _finish(201, proj)

            if upper_method == "GET" and sub == ["team"]:
                _, sess = _require_session(headers, store)
                repo_filter = query.get("repo", [None])[0]
                return _finish(200, store.get_team_roster(sess["handle"], org_id, repo=repo_filter))

            if upper_method == "POST" and sub == ["invites"]:
                _, sess = _require_session(headers, store)
                body = _parse_json_body(raw_body)
                inv = store.create_invite(
                    sess["handle"],
                    org_id,
                    str(body.get("github_handle_or_email") or ""),
                    body.get("repos") if isinstance(body.get("repos"), list) else [],
                    base_role=str(body.get("base_role") or "collaborator"),
                    dev_ledger_and_test_data=bool(body.get("dev_ledger_and_test_data", False)),
                    live_app_data=bool(body.get("live_app_data", False)),
                    publisher=bool(body.get("publisher", False)),
                    working_key_lease=bool(body.get("working_key_lease", False)),
                    github_inviter=github_inviter,
                )
                return _finish(201, inv)

            if upper_method == "DELETE" and len(sub) == 2 and sub[0] == "invites":
                _, sess = _require_session(headers, store)
                return _finish(200, store.revoke_invite(sess["handle"], org_id, sub[1]))

            if upper_method == "DELETE" and len(sub) == 2 and sub[0] == "leases":
                _, sess = _require_session(headers, store)
                return _finish(200, broker.revoke_lease(sess["handle"], org_id, sub[1]))

            if upper_method == "GET" and sub == ["audit"]:
                _, sess = _require_session(headers, store)
                limit = int(query.get("limit", ["100"])[0])
                return _finish(200, {"org_id": org_id, "events": store.list_audit_events(sess["handle"], org_id, limit=limit)})

            # Project-scoped routes: /orgs/{org_id}/projects/{owner}/{repo}/...
            if len(sub) >= 4 and sub[0] == "projects":
                repo = f"{sub[1]}/{sub[2]}"
                tail = sub[3:]

                if upper_method == "PATCH" and len(tail) == 2 and tail[0] == "permissions":
                    _, sess = _require_session(headers, store)
                    body = _parse_json_body(raw_body)
                    updated = store.set_project_permissions(
                        sess["handle"],
                        org_id,
                        repo,
                        tail[1],
                        dev_ledger_and_test_data=body.get("dev_ledger_and_test_data"),
                        live_app_data=body.get("live_app_data"),
                        publisher=body.get("publisher"),
                        working_key_lease=body.get("working_key_lease"),
                        role=body.get("role"),
                    )
                    return _finish(200, updated)

                if upper_method == "POST" and tail == ["bindings"]:
                    _, sess = _require_session(headers, store)
                    body = _parse_json_body(raw_body)
                    actions = tuple(body["allowed_actions"]) if isinstance(body.get("allowed_actions"), list) else ("read", "write")
                    saved = broker.register_binding(
                        sess["handle"],
                        org_id,
                        repo,
                        lane=str(body.get("lane") or "dev_test"),
                        target_ref=str(body.get("target_ref") or ""),
                        upstream_secret=str(body.get("upstream_secret") or ""),
                        allowed_actions=actions,
                    )
                    return _finish(201, saved)

                if upper_method == "GET" and tail == ["bindings"]:
                    _, sess = _require_session(headers, store)
                    return _finish(200, {"org_id": org_id, "repo": repo, "bindings": broker.list_bindings(sess["handle"], org_id, repo)})

                if upper_method == "POST" and tail == ["leases"]:
                    _, sess = _require_session(headers, store)
                    body = _parse_json_body(raw_body)
                    ttl = int(body.get("ttl_seconds") or 3600)
                    scopes = body.get("scopes") if isinstance(body.get("scopes"), list) else ["read", "write"]
                    lease = broker.mint_lease(
                        sess["handle"],
                        org_id,
                        repo,
                        lane=str(body.get("lane") or "dev_test"),
                        ttl_seconds=ttl,
                        scopes=scopes,
                    )
                    return _finish(201, lease, mask_acs_tokens=False)

                if upper_method == "GET" and tail == ["reviews"]:
                    _, sess = _require_session(headers, store)
                    return _finish(200, {"reviews": store.list_review_cards(sess["handle"], org_id, repo)})

                if upper_method == "POST" and tail == ["reviews"]:
                    _, sess = _require_session(headers, store)
                    body = _parse_json_body(raw_body)
                    card = store.create_review_card(
                        sess["handle"],
                        org_id,
                        repo,
                        title=str(body.get("title") or ""),
                        harness=str(body.get("harness") or "Antigravity"),
                        summary=str(body.get("summary") or ""),
                        checks=body.get("checks") if isinstance(body.get("checks"), list) else None,
                    )
                    return _finish(201, card)

                if upper_method == "POST" and len(tail) == 3 and tail[0] == "reviews" and tail[2] == "decision":
                    _, sess = _require_session(headers, store)
                    body = _parse_json_body(raw_body)
                    verdict = store.decide_review_card(
                        sess["handle"],
                        org_id,
                        repo,
                        tail[1],
                        decision=str(body.get("decision") or ""),
                        note=str(body.get("note") or ""),
                    )
                    return _finish(200, verdict)

                if upper_method == "GET" and tail == ["decisions"]:
                    _, sess = _require_session(headers, store)
                    return _finish(200, {"decisions": store.list_decisions(sess["handle"], org_id, repo)})

                if upper_method == "POST" and tail == ["decisions"]:
                    _, sess = _require_session(headers, store)
                    body = _parse_json_body(raw_body)
                    dec = store.record_decision(
                        sess["handle"],
                        org_id,
                        repo,
                        title=str(body.get("title") or ""),
                        rationale=str(body.get("rationale") or ""),
                        source=str(body.get("source") or "chat_summary"),
                        supersedes_id=body.get("supersedes_id"),
                    )
                    return _finish(201, dec)

        raise NotFoundError("Workspace endpoint not found")
    except WorkspaceError as exc:
        return _finish(
            exc.status_code,
            {"error": exc.error_code, "message": str(exc)},
            mask_acs_tokens=True,
        )
    except (ValueError, TypeError) as exc:
        return _finish(
            400,
            {"error": "validation_error", "message": str(exc)},
            mask_acs_tokens=True,
        )
