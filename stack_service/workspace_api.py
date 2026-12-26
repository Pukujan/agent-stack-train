"""HTTP REST route dispatcher for the ACS multitenant workspace and key broker.

Pure Python 3.11+ stdlib. Mounted under ``/api/workspace/*`` by ``mcp_server.py``.
Supports both Bearer tokens and HttpOnly browser session cookies, plus GitHub
OAuth login/callback flows. Every response and error passes through
``scrub_secret_variants`` so upstream secrets never reach browser or agent clients.
"""

from __future__ import annotations

import hmac
import http.cookies
import json
import os
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from .key_broker import KeyBroker, scrub_secret_variants
from .repo_governance import GhApiFn, apply_repo_governance, inspect_repo_governance
from .workspace_store import (
    AuthenticationError,
    AuthorizationError,
    NotFoundError,
    ValidationError,
    WorkspaceError,
    WorkspaceStore,
)

_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")


def _bearer(headers: Any) -> str:
    raw = (headers.get("Authorization") or "").strip() if headers else ""
    if not raw.startswith("Bearer "):
        return ""
    return raw[len("Bearer ") :].strip()


def _cookie_value(headers: Any, name: str) -> str:
    raw_cookie = (headers.get("Cookie") or "").strip() if headers else ""
    if not raw_cookie:
        return ""
    jar: http.cookies.SimpleCookie = http.cookies.SimpleCookie()
    try:
        jar.load(raw_cookie)
    except http.cookies.CookieError:
        return ""
    morsel = jar.get(name)
    return morsel.value.strip() if morsel is not None and morsel.value else ""


def _session_credential(headers: Any) -> str:
    return _bearer(headers) or _cookie_value(headers, "acs_session")


def _is_https(headers: Any) -> bool:
    proto = (headers.get("X-Forwarded-Proto") or "").strip().lower() if headers else ""
    return proto == "https"


def _cookie_header(headers: Any, name: str, value: str, *, path: str = "/", max_age: int = 86400) -> str:
    parts = [f"{name}={value}", f"Path={path}", "HttpOnly", "SameSite=Lax", f"Max-Age={max_age}"]
    if _is_https(headers):
        parts.append("Secure")
    return "; ".join(parts)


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
    token = _session_credential(headers)
    if not token:
        raise AuthenticationError("Missing session credential")
    return token, store.resolve_session(token)


def _default_github_oauth_exchange(
    code: str,
    client_id: str,
    client_secret: str,
) -> tuple[str, str | None, str, str] | None:
    """Exchange a GitHub OAuth code for `(github_login, email, access_token, scope)`."""
    token_req = urllib.request.Request(
        "https://github.com/login/oauth/access_token",
        data=urllib.parse.urlencode(
            {"client_id": client_id, "client_secret": client_secret, "code": code}
        ).encode("utf-8"),
        headers={"Accept": "application/json", "User-Agent": "agent-stack-workspace"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(token_req, timeout=10) as resp:
            tok_data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.HTTPError, urllib.error.URLError, ValueError, OSError):
        return None

    access_token = str((tok_data or {}).get("access_token") or "").strip()
    scope_str = str((tok_data or {}).get("scope") or "").strip()
    if not access_token:
        return None

    user_req = urllib.request.Request(
        "https://api.github.com/user",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "agent-stack-workspace",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(user_req, timeout=10) as resp:
            user_data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.HTTPError, urllib.error.URLError, ValueError, OSError):
        return None

    login = str((user_data or {}).get("login") or "").strip()
    email = user_data.get("email") if isinstance(user_data, dict) else None
    if not login:
        return None
    clean_email = str(email).strip() if isinstance(email, str) and email.strip() else None
    return login, clean_email, access_token, scope_str


def _normalize_github_repo_item(item: dict[str, Any]) -> dict[str, Any]:
    owner_obj = item.get("owner") if isinstance(item.get("owner"), dict) else {}
    owner_login = str(owner_obj.get("login") or (item.get("owner") if isinstance(item.get("owner"), str) else "") or "").strip()
    name = str(item.get("name") or "").strip()
    full_name = str(item.get("full_name") or (f"{owner_login}/{name}" if owner_login and name else "")).strip()
    if not owner_login and "/" in full_name:
        owner_login = full_name.split("/", 1)[0]
    if not name and "/" in full_name:
        name = full_name.split("/", 1)[1]
    return {
        "full_name": full_name,
        "name": name,
        "owner": owner_login,
        "description": str(item.get("description") or "").strip(),
        "private": bool(item.get("private", False)),
        "default_branch": str(item.get("default_branch") or "main").strip() or "main",
        "html_url": str(item.get("html_url") or "").strip(),
    }


def _github_error_detail(exc: urllib.error.HTTPError) -> str:
    try:
        raw = exc.read().decode("utf-8", errors="replace")
        data = json.loads(raw) if raw else {}
    except (ValueError, OSError):
        return ""
    if not isinstance(data, dict):
        return ""
    errors = data.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        first_msg = str(errors[0].get("message") or "").strip()
        if first_msg:
            return first_msg
    return str(data.get("message") or "").strip()


def _default_github_list_repos(access_token: str) -> list[dict[str, Any]]:
    """List repositories accessible to the signed-in GitHub user."""
    req = urllib.request.Request(
        "https://api.github.com/user/repos?sort=updated&per_page=100&affiliation=owner,collaborator,organization_member",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "agent-stack-workspace",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            items = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise AuthorizationError(
                "Reconnect GitHub to grant repository access.",
                error_code="github_reconnect_required",
            ) from None
        detail = _github_error_detail(exc)
        raise ValidationError(detail or f"GitHub could not list repositories ({exc.code}).") from None
    except (urllib.error.URLError, ValueError, OSError):
        raise ValidationError("Could not reach GitHub to list repositories. Try again.") from None

    if not isinstance(items, list):
        return []
    return [_normalize_github_repo_item(item) for item in items if isinstance(item, dict)]


def _default_github_create_repo(
    access_token: str,
    name: str,
    description: str,
    private: bool,
) -> dict[str, Any]:
    """Create a new repository under the signed-in GitHub user's account."""
    payload = json.dumps(
        {
            "name": name,
            "description": description,
            "private": bool(private),
            "auto_init": True,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://api.github.com/user/repos",
        data=payload,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "agent-stack-workspace",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            created = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise AuthorizationError(
                "Reconnect GitHub to grant repository creation access.",
                error_code="github_reconnect_required",
            ) from None
        detail = _github_error_detail(exc)
        if "already exists" in detail.lower():
            raise ValidationError("A repository with that name already exists on GitHub.") from None
        raise ValidationError(detail or f"GitHub could not create the repository ({exc.code}).") from None
    except (urllib.error.URLError, ValueError, OSError):
        raise ValidationError("Could not reach GitHub to create the repository. Try again.") from None

    if not isinstance(created, dict) or not created.get("full_name"):
        raise ValidationError("GitHub did not return repository details.")
    return _normalize_github_repo_item(created)


def handle_workspace_http_with_headers(
    method: str,
    raw_path: str,
    headers: Any,
    raw_body: bytes | str | None,
    *,
    store: WorkspaceStore,
    broker: KeyBroker,
    allow_unverified_session: bool = False,
    github_user_resolver: Callable[[str], tuple[str, str | None] | None] | None = None,
    github_inviter: Callable[[str, str], bool] | None = None,
    github_oauth_config: tuple[str, str] | None = None,
    github_oauth_exchanger: Callable[[str], tuple[Any, ...] | None] | None = None,
    github_repo_lister: Callable[[str], list[dict[str, Any]]] | None = None,
    github_repo_creator: Callable[[str, str, str, bool], dict[str, Any]] | None = None,
    github_api_requester: GhApiFn | None = None,
) -> tuple[int, Any, list[tuple[str, str]]]:
    """Dispatch `/api/workspace/*` and return `(status_code, body, extra_headers)`."""
    split = urllib.parse.urlsplit(raw_path)
    path = urllib.parse.unquote(split.path)
    query = urllib.parse.parse_qs(split.query)
    upper_method = method.upper()
    upstream_secrets = broker.all_upstream_secrets() + store.all_session_github_tokens()

    if github_oauth_config is not None:
        oauth_client_id, oauth_client_secret = github_oauth_config
    else:
        oauth_client_id = (os.environ.get("ACS_GITHUB_CLIENT_ID") or "").strip()
        oauth_client_secret = (os.environ.get("ACS_GITHUB_CLIENT_SECRET") or "").strip()
    oauth_configured = bool(oauth_client_id and oauth_client_secret)

    def _finish(
        status: int,
        body: Any,
        *,
        mask_acs_tokens: bool = True,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> tuple[int, Any, list[tuple[str, str]]]:
        cleaned = scrub_secret_variants(body, upstream_secrets, mask_acs_tokens=mask_acs_tokens)
        return status, cleaned, extra_headers or []

    try:
        if not path.startswith("/api/workspace"):
            raise NotFoundError("Endpoint not found")

        rel = path[len("/api/workspace") :] or "/"
        parts = [seg for seg in rel.split("/") if seg]

        # 1. Auth & browser GitHub OAuth endpoints
        if upper_method == "GET" and parts == ["auth", "status"]:
            cred = _session_credential(headers)
            if cred:
                try:
                    sess = store.resolve_session(cred)
                    return _finish(
                        200,
                        {
                            "authenticated": True,
                            "oauth_configured": oauth_configured,
                            "github_repo_access": bool(sess.get("github_repo_access", False)),
                            "user": {"handle": sess["handle"], "email": sess["email"]},
                            "default_org_id": sess["default_org_id"],
                            "orgs": sess["orgs"],
                            "connected_apps": store.list_connected_apps(sess["handle"]),
                        },
                    )
                except WorkspaceError:
                    pass
            return _finish(200, {"authenticated": False, "oauth_configured": oauth_configured})

        if upper_method == "GET" and parts == ["login"]:
            if not oauth_configured:
                return _finish(
                    503,
                    {"error": "oauth_not_configured", "message": "GitHub App sign-in is not configured"},
                )
            state = secrets.token_urlsafe(24)
            params: dict[str, str] = {
                "client_id": oauth_client_id,
                "scope": "read:user user:email repo",
                "state": state,
            }
            public_origin = (os.environ.get("ACS_PUBLIC_ORIGIN") or "").strip().rstrip("/")
            host_hdr = (headers.get("Host") or "").strip() if headers else ""
            if public_origin:
                params["redirect_uri"] = f"{public_origin}/api/workspace/callback"
            elif host_hdr:
                scheme = "https" if _is_https(headers) else "http"
                params["redirect_uri"] = f"{scheme}://{host_hdr}/api/workspace/callback"
            auth_url = f"https://github.com/login/oauth/authorize?{urllib.parse.urlencode(params)}"
            return _finish(
                302,
                None,
                extra_headers=[
                    ("Location", auth_url),
                    ("Set-Cookie", _cookie_header(headers, "acs_oauth_state", state, path="/api/workspace", max_age=600)),
                ],
            )

        if upper_method == "GET" and parts == ["callback"]:
            if not oauth_configured:
                return _finish(
                    503,
                    {"error": "oauth_not_configured", "message": "GitHub App sign-in is not configured"},
                )
            code = str(query.get("code", [""])[0] or "").strip()
            state = str(query.get("state", [""])[0] or "").strip()
            expected_state = _cookie_value(headers, "acs_oauth_state")
            if not code or not state or not expected_state or not hmac.compare_digest(state, expected_state):
                raise ValidationError("Invalid or expired OAuth state")
            exchanger = github_oauth_exchanger or (
                lambda c: _default_github_oauth_exchange(c, oauth_client_id, oauth_client_secret)
            )
            resolved = exchanger(code)
            if not resolved:
                raise AuthenticationError("GitHub OAuth code exchange failed")
            if len(resolved) == 4:
                handle, email, gh_access_token, gh_scopes = resolved
            else:
                handle, email = resolved  # type: ignore[misc]
                gh_access_token, gh_scopes = None, None
            sess = store.create_session(
                handle,
                email=email,
                github_access_token=gh_access_token,
                github_scopes=gh_scopes,
            )
            return _finish(
                302,
                None,
                mask_acs_tokens=False,
                extra_headers=[
                    ("Location", "/workspace"),
                    ("Set-Cookie", _cookie_header(headers, "acs_oauth_state", "", path="/api/workspace", max_age=0)),
                    ("Set-Cookie", _cookie_header(headers, "acs_session", sess["session_token"], path="/", max_age=86400)),
                ],
            )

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
            elif allow_unverified_session:
                handle = str(body.get("github_handle") or "").strip()
                email = body.get("email")
                if not handle:
                    raise ValidationError("github_handle is required")
            else:
                raise AuthenticationError("Sign in through GitHub to verify your identity")
            ttl = int(body.get("ttl_seconds") or 86400)
            result = store.create_session(
                handle,
                email=email,
                default_org_id=body.get("org_id"),
                ttl_seconds=ttl,
            )
            return _finish(
                200,
                result,
                mask_acs_tokens=False,
                extra_headers=[
                    ("Set-Cookie", _cookie_header(headers, "acs_session", result["session_token"], path="/", max_age=ttl))
                ],
            )

        if upper_method == "POST" and parts == ["auth", "logout"]:
            token = _session_credential(headers)
            if not token:
                raise AuthenticationError("Missing session credential")
            revoked = store.revoke_session(token)
            return _finish(
                200,
                {"revoked": revoked},
                extra_headers=[
                    ("Set-Cookie", _cookie_header(headers, "acs_session", "", path="/", max_age=0)),
                ],
            )

        # 2. Current user & connected AI apps
        if upper_method == "GET" and parts == ["me"]:
            _, sess = _require_session(headers, store)
            return _finish(
                200,
                {
                    "user": {"handle": sess["handle"], "email": sess["email"]},
                    "default_org_id": sess["default_org_id"],
                    "github_repo_access": bool(sess.get("github_repo_access", False)),
                    "orgs": sess["orgs"],
                    "connected_apps": store.list_connected_apps(sess["handle"]),
                },
            )

        # 2b. GitHub repository discovery & creation
        if upper_method == "GET" and parts == ["github", "repos"]:
            raw_token, sess = _require_session(headers, store)
            gh_token, _ = store.get_session_github_credentials(raw_token)
            if github_repo_lister is None and (not gh_token or not sess.get("github_repo_access")):
                return _finish(200, {"repos": [], "needs_reconnect": True})
            lister = github_repo_lister or _default_github_list_repos
            try:
                repos = lister(gh_token or "")
            except AuthorizationError as exc:
                if exc.error_code == "github_reconnect_required":
                    return _finish(200, {"repos": [], "needs_reconnect": True})
                raise
            normalized = [_normalize_github_repo_item(item) for item in repos if isinstance(item, dict)]
            q = str(query.get("q", [""])[0] or "").strip().lower()
            if q:
                normalized = [
                    r
                    for r in normalized
                    if q in r["full_name"].lower() or q in r["description"].lower()
                ]
            return _finish(200, {"repos": normalized, "needs_reconnect": False})

        if upper_method == "POST" and parts == ["github", "repos"]:
            raw_token, sess = _require_session(headers, store)
            body = _parse_json_body(raw_body)
            repo_name = str(body.get("name") or "").strip()
            if not repo_name:
                raise ValidationError("Repository name is required")
            if repo_name in {".", ".."} or not _REPO_NAME_RE.match(repo_name):
                raise ValidationError(
                    "Repository name may only contain letters, numbers, dots, dashes, and underscores"
                )
            description = str(body.get("description") or "").strip()
            private = bool(body.get("private", True))
            org_id_opt = str(body.get("org_id") or "").strip()
            if org_id_opt:
                store.require_org_admin(sess["handle"], org_id_opt)
            gh_token, _ = store.get_session_github_credentials(raw_token)
            if github_repo_creator is None and (not gh_token or not sess.get("github_repo_access")):
                raise AuthorizationError(
                    "Reconnect GitHub to create repositories.",
                    error_code="github_reconnect_required",
                )
            creator = github_repo_creator or _default_github_create_repo
            created = _normalize_github_repo_item(
                creator(gh_token or "", repo_name, description, private)
            )
            if org_id_opt:
                proj = store.add_project(
                    sess["handle"],
                    org_id_opt,
                    created["full_name"],
                    description=created["description"],
                )
                return _finish(201, {"repo": created, "project": proj})
            return _finish(201, {"repo": created})

        if upper_method == "POST" and parts == ["me", "apps"]:
            _, sess = _require_session(headers, store)
            body = _parse_json_body(raw_body)
            app_info = store.upsert_connected_app(
                sess["handle"],
                str(body.get("app_name") or ""),
                str(body.get("status") or ""),
            )
            return _finish(200, app_info)

        if upper_method == "POST" and parts == ["me", "mcp-token"]:
            _, sess = _require_session(headers, store)
            body = _parse_json_body(raw_body) if raw_body else {}
            ttl = int(body.get("ttl_seconds") or 30 * 86400)
            issued = store.create_session(
                sess["handle"],
                startup_parent=sess["session_id"],
                email=sess.get("email"),
                default_org_id=sess.get("default_org_id"),
                ttl_seconds=ttl,
            )
            public_origin = (os.environ.get("ACS_PUBLIC_ORIGIN") or "").strip().rstrip("/") or "https://acs.design-bakery.com"
            return _finish(
                201,
                {
                    "token": issued["session_token"],
                    "handle": sess["handle"],
                    "mcp_url": f"{public_origin}/mcp",
                    "expires_at": issued["expires_at"],
                    "github_context_expires_at": min(sess["expires_at"], issued["expires_at"]) if sess["github_repo_access"] else None,
                },
                mask_acs_tokens=False,
            )

        # 3. Broker execute (accepts either acs_lease_ or acs_sess_)
        if upper_method == "POST" and parts == ["broker", "execute"]:
            cred = _session_credential(headers)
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

        # 4. Organization creation, rename & deletion
        if upper_method == "POST" and parts == ["orgs"]:
            _, sess = _require_session(headers, store)
            body = _parse_json_body(raw_body)
            created = store.create_organization(
                str(body.get("org_id") or ""),
                str(body.get("name") or ""),
                sess["handle"],
            )
            return _finish(201, created)

        if len(parts) == 2 and parts[0] == "orgs":
            org_id = parts[1]
            if upper_method == "PATCH":
                _, sess = _require_session(headers, store)
                body = _parse_json_body(raw_body)
                return _finish(200, store.update_organization(sess["handle"], org_id, name=str(body.get("name") or "")))
            if upper_method == "DELETE":
                _, sess = _require_session(headers, store)
                return _finish(200, store.delete_organization(sess["handle"], org_id))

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

            if upper_method == "DELETE" and len(sub) == 2 and sub[0] == "members":
                _, sess = _require_session(headers, store)
                return _finish(200, store.remove_org_member(sess["handle"], org_id, sub[1]))

            if upper_method == "GET" and sub == ["groups"]:
                _, sess = _require_session(headers, store)
                return _finish(200, {"org_id": org_id, "groups": store.list_scope_groups(sess["handle"], org_id)})

            if upper_method == "POST" and sub == ["groups"]:
                _, sess = _require_session(headers, store)
                body = _parse_json_body(raw_body)
                grp = store.create_scope_group(
                    sess["handle"],
                    org_id,
                    str(body.get("name") or ""),
                    description=str(body.get("description") or ""),
                    base_role=str(body.get("base_role") or "collaborator"),
                    dev_ledger_and_test_data=bool(body.get("dev_ledger_and_test_data", True)),
                    live_app_data=bool(body.get("live_app_data", False)),
                    publisher=bool(body.get("publisher", False)),
                    working_key_lease=bool(body.get("working_key_lease", True)),
                    lease_actions=body.get("lease_actions"),
                    lease_collections=body.get("lease_collections"),
                    lease_ttl_seconds=body.get("lease_ttl_seconds") if "lease_ttl_seconds" in body else 3600,
                )
                return _finish(201, grp)

            if len(sub) == 2 and sub[0] == "groups":
                _, sess = _require_session(headers, store)
                if upper_method == "PATCH":
                    body = _parse_json_body(raw_body)
                    grp = store.update_scope_group(
                        sess["handle"],
                        org_id,
                        sub[1],
                        name=body.get("name"),
                        description=body.get("description"),
                        base_role=body.get("base_role"),
                        dev_ledger_and_test_data=body.get("dev_ledger_and_test_data"),
                        live_app_data=body.get("live_app_data"),
                        publisher=body.get("publisher"),
                        working_key_lease=body.get("working_key_lease"),
                        lease_actions=body.get("lease_actions") if "lease_actions" in body else None,
                        lease_collections=body.get("lease_collections") if "lease_collections" in body else None,
                        lease_ttl_seconds=body.get("lease_ttl_seconds") if "lease_ttl_seconds" in body else None,
                    )
                    return _finish(200, grp)
                if upper_method == "DELETE":
                    return _finish(200, store.delete_scope_group(sess["handle"], org_id, sub[1]))

            if upper_method == "POST" and sub == ["invites"]:
                _, sess = _require_session(headers, store)
                body = _parse_json_body(raw_body)
                inv = store.create_invite(
                    sess["handle"],
                    org_id,
                    str(body.get("github_handle_or_email") or ""),
                    body.get("repos") if isinstance(body.get("repos"), list) else [],
                    base_role=str(body.get("base_role") or "collaborator"),
                    group_id=body.get("group_id") if "group_id" in body else None,
                    dev_ledger_and_test_data=bool(body.get("dev_ledger_and_test_data", False)),
                    live_app_data=bool(body.get("live_app_data", False)),
                    publisher=bool(body.get("publisher", False)),
                    working_key_lease=bool(body.get("working_key_lease", False)),
                    lease_actions=body.get("lease_actions") if "lease_actions" in body else None,
                    lease_collections=body.get("lease_collections") if "lease_collections" in body else None,
                    lease_ttl_seconds=body.get("lease_ttl_seconds") if "lease_ttl_seconds" in body else 3600,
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
                        group_id=body.get("group_id") if "group_id" in body else None,
                        lease_actions=body.get("lease_actions") if "lease_actions" in body else None,
                        lease_collections=body.get("lease_collections") if "lease_collections" in body else None,
                        lease_ttl_seconds=body.get("lease_ttl_seconds") if "lease_ttl_seconds" in body else None,
                    )
                    return _finish(200, updated)

                if upper_method == "POST" and tail == ["bindings"]:
                    _, sess = _require_session(headers, store)
                    body = _parse_json_body(raw_body)
                    actions = (
                        tuple(body["allowed_actions"])
                        if isinstance(body.get("allowed_actions"), list)
                        else ("read", "write", "edit")
                    )
                    allowed_collections = body.get("allowed_collections") if "allowed_collections" in body else ("*",)
                    saved = broker.register_binding(
                        sess["handle"],
                        org_id,
                        repo,
                        lane=str(body.get("lane") or "dev_test"),
                        target_ref=str(body.get("target_ref") or ""),
                        upstream_secret=str(body.get("upstream_secret") or ""),
                        allowed_actions=actions,
                        allowed_collections=allowed_collections,
                        upstream_url=str(body.get("upstream_url") or ""),
                    )
                    return _finish(201, saved)

                if upper_method == "GET" and tail == ["bindings"]:
                    _, sess = _require_session(headers, store)
                    bindings = broker.list_bindings(sess["handle"], org_id, repo)
                    # The site can show whether this server offers the tools before
                    # issuing a personal token. This never claims a task or grants access.
                    from .mcp_tools import TOOL_DEFINITIONS, TOOL_HANDLERS
                    advertised = {tool["name"] for tool in TOOL_DEFINITIONS}
                    required = {"stack_start_task", "stack_get_governance_and_scope", "stack_coordinate_task"}
                    return _finish(200, {
                        "org_id": org_id, "repo": repo, "bindings": bindings,
                        "review_tools_available": required <= advertised and all(
                            callable(TOOL_HANDLERS.get(tool)) for tool in required
                        ),
                    })

                if upper_method == "POST" and tail == ["leases"]:
                    _, sess = _require_session(headers, store)
                    body = _parse_json_body(raw_body)
                    ttl = int(body["ttl_seconds"]) if body.get("ttl_seconds") is not None else None
                    scopes = body.get("scopes") if isinstance(body.get("scopes"), list) else None
                    collections = body.get("collections") if "collections" in body else None
                    lease = broker.mint_lease(
                        sess["handle"],
                        org_id,
                        repo,
                        lane=str(body.get("lane") or "dev_test"),
                        ttl_seconds=ttl,
                        scopes=scopes,
                        collections=collections,
                    )
                    return _finish(201, lease, mask_acs_tokens=False)

                if upper_method == "POST" and tail == ["leases", "auto"]:
                    _, sess = _require_session(headers, store)
                    body = _parse_json_body(raw_body) if raw_body else {}
                    lease = broker.mint_auto_lease(
                        sess["handle"],
                        org_id,
                        repo,
                        lane=str(body.get("lane") or "dev_test"),
                    )
                    return _finish(201, lease, mask_acs_tokens=False)

                if upper_method == "GET" and tail == ["governance"]:
                    raw_token, sess = _require_session(headers, store)
                    access = store.resolve_effective_access(sess["handle"], repo, org_id=org_id)
                    if not access["allowed"]:
                        raise AuthorizationError("Caller has no access to this project")
                    gh_token, _ = store.get_session_github_credentials(raw_token)
                    reconnect_payload = {
                        "repo": repo,
                        "needs_reconnect": True,
                        "ready": False,
                        "checks": {
                            "pr_template": False,
                            "agents_governance": False,
                            "pr_review_workflow": False,
                            "adopter_check_workflow": False,
                            "visuals_workflows": False,
                            "branch_protection": False,
                        },
                    }
                    if github_api_requester is None and (not gh_token or not sess.get("github_repo_access")):
                        return _finish(200, reconnect_payload)
                    try:
                        state = inspect_repo_governance(gh_token or "", repo, gh_api=github_api_requester)
                    except AuthorizationError as exc:
                        if exc.error_code == "github_reconnect_required":
                            return _finish(200, reconnect_payload)
                        raise
                    state["needs_reconnect"] = False
                    return _finish(200, state)

                if upper_method == "POST" and tail == ["governance", "apply"]:
                    raw_token, sess = _require_session(headers, store)
                    access = store.resolve_effective_access(sess["handle"], repo, org_id=org_id)
                    if not access["allowed"] or access["role"] not in ("owner", "admin"):
                        raise AuthorizationError("Owner or admin role is required to apply repository governance")
                    body = _parse_json_body(raw_body) if raw_body else {}
                    gh_token, _ = store.get_session_github_credentials(raw_token)
                    if github_api_requester is None and (not gh_token or not sess.get("github_repo_access")):
                        raise AuthorizationError(
                            "Reconnect GitHub to grant repository access.",
                            error_code="github_reconnect_required",
                        )
                    state = apply_repo_governance(
                        gh_token or "",
                        repo,
                        strict=bool(body.get("strict", True)),
                        enable_visuals=bool(body.get("enable_visuals", False)),
                        capture_command=str(body.get("capture_command") or ""),
                        setup_command=str(body.get("setup_command") or ""),
                        gh_api=github_api_requester,
                    )
                    store.record_audit(
                        org_id,
                        sess["handle"],
                        "governance.applied",
                        repo,
                        {
                            "strict": bool(body.get("strict", True)),
                            "applied_via": state.get("applied_via"),
                            "branch_protection_status": state.get("branch_protection_status"),
                        },
                    )
                    state["needs_reconnect"] = False
                    return _finish(200, state)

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


def handle_workspace_http(
    method: str,
    raw_path: str,
    headers: Any,
    raw_body: bytes | str | None,
    *,
    store: WorkspaceStore,
    broker: KeyBroker,
    allow_unverified_session: bool = False,
    github_user_resolver: Callable[[str], tuple[str, str | None] | None] | None = None,
    github_inviter: Callable[[str, str], bool] | None = None,
    github_repo_lister: Callable[[str], list[dict[str, Any]]] | None = None,
    github_repo_creator: Callable[[str, str, str, bool], dict[str, Any]] | None = None,
    github_api_requester: GhApiFn | None = None,
) -> tuple[int, Any]:
    """Backwards-compatible wrapper returning `(status_code, body)`."""
    status, body, _ = handle_workspace_http_with_headers(
        method,
        raw_path,
        headers,
        raw_body,
        store=store,
        broker=broker,
        allow_unverified_session=allow_unverified_session,
        github_user_resolver=github_user_resolver,
        github_inviter=github_inviter,
        github_repo_lister=github_repo_lister,
        github_repo_creator=github_repo_creator,
        github_api_requester=github_api_requester,
    )
    return status, body
