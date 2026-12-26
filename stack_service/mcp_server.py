"""Stdlib-only JSON-RPC 2.0 MCP server (stdio + HTTP transports).

Exposes the high-level workflow tools in ``mcp_tools.py`` plus
read-only Studio Kit MCP Resources (``resources/list``, ``resources/read``).
Logs go to ``stderr`` only so ``stdio`` JSON-RPC framing stays clean.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, TextIO

from . import __version__
from .key_broker import KeyBroker
from .mcp_tools import TOOL_DEFINITIONS, TOOL_HANDLERS, redact_secrets
from .repo_governance import GhApiFn
from .studio_kit import list_studio_kit_resources, read_studio_kit_resource, studio_kit_ready
from .workspace_api import handle_workspace_http_with_headers
from .workspace_store import WorkspaceError, WorkspaceStore, normalize_repo

PROTOCOL_VERSION = "2024-11-05"
MAX_HTTP_BODY_BYTES = 1_048_576
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_ACCESS_AWARE_TOOLS = frozenset(
    {
        "stack_start_task",
        "stack_file_goal",
        "stack_record_decision",
        "stack_get_governance_and_scope",
        "stack_octo_request",
        "stack_coordinate_task",
    }
)


@dataclass(frozen=True)
class RequestAccess:
    """Per-request authorization state for tools and resources."""

    role: str = "local"
    github_user: str | None = None
    github_repo: str | None = None
    github_token: str | None = None
    octo_key: str | None = None
    workspace_session: bool = False
    session_id: str | None = None
    runner_token: str | None = None
    allow_server_octo: bool = True
    publish_unlocked: bool = False
    studio_kit_dir: Path | str | None = None
    workspace_store: WorkspaceStore | None = None
    key_broker: KeyBroker | None = None

    def as_tool_context(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "workspace_session": self.workspace_session,
            "_session_id": self.session_id,
            "_runner_token": self.runner_token,
            "github_user": self.github_user,
            "github_repo": self.github_repo,
            "github_token": self.github_token,
            "octo_key": self.octo_key,
            "allow_server_octo": self.allow_server_octo,
            "publish_unlocked": self.publish_unlocked,
            "studio_kit_dir": self.studio_kit_dir,
            "_workspace_store": self.workspace_store,
            "_key_broker": self.key_broker,
        }

    def secrets(self) -> tuple[str, ...]:
        base = [s for s in (self.octo_key or "", self.github_token or "", self.runner_token or "") if s]
        if self.key_broker is not None:
            base.extend(self.key_broker.all_upstream_secrets())
        return tuple(dict.fromkeys(base))


class _TTLAuthCache:
    """Short-lived in-memory auth cache keyed only by SHA-256 hashes."""

    def __init__(self, ttl_seconds: int = 300) -> None:
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[float, Any]] = {}

    @staticmethod
    def _digest(*parts: str) -> str:
        hasher = hashlib.sha256()
        for part in parts:
            hasher.update(part.encode("utf-8"))
            hasher.update(b"\x00")
        return hasher.hexdigest()

    def get(self, *parts: str) -> tuple[bool, Any]:
        key = self._digest(*parts)
        now = time.monotonic()
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return False, None
            expires_at, value = item
            if now >= expires_at:
                self._entries.pop(key, None)
                return False, None
            return True, value

    def set(self, value: Any, *parts: str) -> None:
        key = self._digest(*parts)
        with self._lock:
            self._entries[key] = (time.monotonic() + self._ttl, value)


def _allowed_owners(override: set[str] | frozenset[str] | None = None) -> frozenset[str]:
    if override is not None:
        return frozenset(item.strip().lower() for item in override if item and item.strip())
    raw = os.environ.get("AGENT_STACK_ALLOWED_OWNERS", "Pukujan,pukujan-lab-2")
    parsed = frozenset(part.strip().lower() for part in raw.split(",") if part.strip())
    return parsed or frozenset({"pukujan", "pukujan-lab-2"})


def _default_github_verifier(
    token: str,
    repo: str,
    owners: frozenset[str],
) -> tuple[bool, str | None]:
    """Return ``(ok, github_user)`` when token grants write access to an allowed repo."""
    if not token or not _REPO_RE.match(repo):
        return False, None
    owner = repo.split("/", 1)[0].lower()
    if owner not in owners:
        return False, None

    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "agent-stack-mcp",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status != 200:
                return False, None
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.HTTPError, urllib.error.URLError, ValueError, OSError):
        return False, None

    perms = data.get("permissions") if isinstance(data, dict) else None
    if not isinstance(perms, dict):
        return False, None
    has_write = bool(perms.get("push") or perms.get("maintain") or perms.get("admin"))
    return has_write, None


def _default_octo_verifier(octo_key: str) -> bool:
    """Validate an Octo workspace key against ``GET /capabilities``."""
    if not octo_key:
        return False
    base = (os.environ.get("OCTO_URL") or "https://octodb.design-bakery.com/api").rstrip("/")
    req = urllib.request.Request(
        f"{base}/capabilities",
        headers={
            "Authorization": f"Bearer {octo_key}",
            "User-Agent": "agent-stack-mcp",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status != 200:
                return False
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.HTTPError, urllib.error.URLError, ValueError, OSError):
        return False

    ws_id = ((data.get("token") or {}) if isinstance(data, dict) else {}).get("workspaceId")
    return bool(ws_id)


def _check_publish_token(
    supplied: str | None,
    repo: str | None,
    configured: str | dict[str, str] | None = None,
) -> bool:
    """Validate a per-project Command Center publishing token."""
    token = (supplied or "").strip()
    if not token:
        return False
    raw = configured if configured is not None else os.environ.get("COMMAND_CENTER_PUBLISH_TOKENS", "")
    if not raw:
        return False

    parsed: Any = raw
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                return False
        else:
            candidates = [part.strip() for part in stripped.split(",") if part.strip()]
            return any(hmac.compare_digest(token, item) for item in candidates)

    if isinstance(parsed, dict):
        expected_entries: list[str] = []
        if repo and isinstance(parsed.get(repo), str):
            expected_entries.append(parsed[repo])
        if isinstance(parsed.get("*"), str):
            expected_entries.append(parsed["*"])
        return any(hmac.compare_digest(token, item) for item in expected_entries if item)
    return False


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str, extra_secrets: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": redact_secrets(message, extra_secrets)},
    }


def handle_rpc_message(message: Any, *, access: RequestAccess | None = None) -> dict[str, Any] | None:
    """Process one parsed JSON-RPC 2.0 request or notification."""
    extra_secrets = access.secrets() if access is not None else ()
    kit_dir = access.studio_kit_dir if access is not None else None

    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _jsonrpc_error(None, -32600, "Invalid JSON-RPC 2.0 request", extra_secrets)

    req_id = message.get("id")
    method = str(message.get("method") or "")
    params = message.get("params") or {}
    if not isinstance(params, dict):
        return _jsonrpc_error(req_id, -32602, "Request params must be a JSON object", extra_secrets)

    # Notifications have no `id` and expect no reply.
    if method.startswith("notifications/") and "id" not in message:
        return None

    if method == "initialize":
        return _jsonrpc_result(
            req_id,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "instructions": (
                    "When the app supplies a trusted ACS review hook, it owns startup, claims and delivery. "
                    "Do not duplicate those steps from another connection. Otherwise follow these steps. "
                    "Start project work with stack_start_task and inspect current issue, project and decision status. "
                    "Use stack_coordinate_task for exclusive issue ownership before editing. "
                    "Keep checkpoints and GitHub receipts current. Prepare plain visual PRs with stack_prepare_pr. "
                    "Leave approval and merging to the owner."
                ),
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": "agent-stack-mcp", "version": __version__},
            },
        )

    if method == "ping":
        return _jsonrpc_result(req_id, {})

    if method == "resources/list":
        return _jsonrpc_result(req_id, {"resources": list_studio_kit_resources(kit_dir)})

    if method == "resources/read":
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri.strip():
            return _jsonrpc_error(req_id, -32602, "Resource `uri` is required", extra_secrets)
        try:
            content = read_studio_kit_resource(uri.strip(), base_dir=kit_dir)
        except (KeyError, ValueError, OSError) as exc:
            return _jsonrpc_error(req_id, -32602, str(exc), extra_secrets)
        return _jsonrpc_result(req_id, {"contents": [content]})

    if method == "tools/list":
        return _jsonrpc_result(req_id, {"tools": TOOL_DEFINITIONS})

    if method == "tools/call":
        name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return _jsonrpc_error(req_id, -32602, "Tool arguments must be a JSON object", extra_secrets)
        handler = TOOL_HANDLERS.get(name)
        if handler is None:
            return _jsonrpc_error(req_id, -32602, f"Unknown tool '{name}'", extra_secrets)
        try:
            if access is not None and name in _ACCESS_AWARE_TOOLS:
                raw_out = handler(arguments, access=access.as_tool_context())
            else:
                raw_out = handler(arguments)
            output = redact_secrets(raw_out, extra_secrets)
            return _jsonrpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": json.dumps(output, indent=2)}],
                    "structuredContent": output,
                    "isError": False,
                },
            )
        except Exception as exc:
            err_text = redact_secrets(str(exc), extra_secrets)
            return _jsonrpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": err_text}],
                    "isError": True,
                },
            )

    if "id" not in message:
        return None
    return _jsonrpc_error(req_id, -32601, f"Method '{method}' not found", extra_secrets)


def serve_stdio(stdin: TextIO | None = None, stdout: TextIO | None = None) -> int:
    """Serve newline-delimited JSON-RPC 2.0 MCP requests over stdio."""
    in_stream = stdin or sys.stdin
    out_stream = stdout or sys.stdout

    for raw_line in in_stream:
        line = raw_line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            resp = _jsonrpc_error(None, -32700, "Parse error")
            out_stream.write(json.dumps(resp) + "\n")
            out_stream.flush()
            continue

        reply = handle_rpc_message(payload)
        if reply is not None:
            out_stream.write(json.dumps(reply) + "\n")
            out_stream.flush()
    return 0


def _bearer_token(header_value: str | None) -> str:
    if not header_value or not header_value.startswith("Bearer "):
        return ""
    return header_value[len("Bearer ") :].strip()


def _authorize_request(
    headers: Any,
    *,
    expected_token: str | None,
    explicit_open_mode: bool,
    owners: frozenset[str],
    gh_verify: Callable[[str, str, frozenset[str]], tuple[bool, str | None]],
    octo_verify: Callable[[str], bool],
    auth_cache: _TTLAuthCache,
    publish_tokens: str | dict[str, str] | None,
    studio_kit_dir: Path | str | None,
    workspace_store: WorkspaceStore | None = None,
    key_broker: KeyBroker | None = None,
) -> RequestAccess | None:
    bearer = _bearer_token(headers.get("Authorization"))
    hdr_gh_token = (headers.get("X-GitHub-Token") or "").strip() or None
    hdr_gh_repo = (headers.get("X-GitHub-Repo") or "").strip() or None
    hdr_octo_key = (headers.get("X-Octo-Key") or "").strip() or None
    hdr_pub_token = (headers.get("X-Publish-Token") or "").strip() or None

    # 1. Owner service bearer token -> full owner access.
    if expected_token and bearer and hmac.compare_digest(bearer, expected_token):
        return RequestAccess(
            role="owner",
            github_repo=hdr_gh_repo,
            github_token=hdr_gh_token,
            octo_key=hdr_octo_key,
            allow_server_octo=True,
            publish_unlocked=True,
            studio_kit_dir=studio_kit_dir,
            workspace_store=workspace_store,
            key_broker=key_broker,
        )

    # 1b. Unified workspace session bearer (`acs_sess_...`) -> live role & toggle sync.
    if workspace_store is not None and bearer.startswith("acs_sess_"):
        try:
            sess = workspace_store.resolve_session(bearer)
            project_token = workspace_store.github_for_startup(bearer)
            runner_token = (headers.get("X-ACS-Runner-Token") or "").strip() or None
        except WorkspaceError:
            return None
        if hdr_gh_repo:
            try:
                norm_repo = normalize_repo(hdr_gh_repo)
            except WorkspaceError:
                return None
            access = workspace_store.resolve_effective_access(sess["handle"], norm_repo)
            if not access["allowed"]:
                return None
            perms = access["permissions"]
            return RequestAccess(
                role=access["role"],
                github_user=sess["handle"],
                github_repo=norm_repo,
                github_token=project_token or hdr_gh_token,
                workspace_session=True,
                session_id=sess["session_id"],
                runner_token=runner_token,
                allow_server_octo=False,
                publish_unlocked=bool(perms["publisher"] or access["role"] == "owner"),
                studio_kit_dir=studio_kit_dir,
                workspace_store=workspace_store,
                key_broker=key_broker,
            )
        return RequestAccess(
            role="collaborator",
            github_user=sess["handle"],
            github_token=project_token or hdr_gh_token,
            workspace_session=True,
            session_id=sess["session_id"],
            runner_token=runner_token,
            allow_server_octo=False,
            publish_unlocked=False,
            studio_kit_dir=studio_kit_dir,
            workspace_store=workspace_store,
            key_broker=key_broker,
        )

    # 2. Invited GitHub collaborator auto-connect -> ACS + Studio Kit unlocked; Octo isolated.
    gh_candidate = hdr_gh_token or (
        bearer if bearer.startswith(("gho_", "ghp_", "ghu_", "ghs_", "github_pat_")) else None
    )
    if gh_candidate and hdr_gh_repo and _REPO_RE.match(hdr_gh_repo):
        hit, cached = auth_cache.get("gh", hdr_gh_repo, gh_candidate)
        if not hit:
            ok, gh_user = gh_verify(gh_candidate, hdr_gh_repo, owners)
            cached = (bool(ok), gh_user)
            if ok:
                auth_cache.set(cached, "gh", hdr_gh_repo, gh_candidate)
        ok, gh_user = cached
        if ok:
            return RequestAccess(
                role="collaborator",
                github_user=gh_user,
                github_repo=hdr_gh_repo,
                github_token=gh_candidate,
                octo_key=hdr_octo_key,
                allow_server_octo=False,
                publish_unlocked=_check_publish_token(hdr_pub_token, hdr_gh_repo, publish_tokens),
                studio_kit_dir=studio_kit_dir,
            )

    # 3. Direct project Octo key fallback when caller has no GitHub write token.
    octo_candidate = hdr_octo_key or (bearer if bearer.startswith("octo_") else None)
    if octo_candidate:
        hit, ok_octo = auth_cache.get("octo", octo_candidate)
        if not hit:
            ok_octo = bool(octo_verify(octo_candidate))
            if ok_octo:
                auth_cache.set(ok_octo, "octo", octo_candidate)
        if ok_octo:
            return RequestAccess(
                role="collaborator",
                github_repo=hdr_gh_repo,
                github_token=hdr_gh_token,
                octo_key=octo_candidate,
                allow_server_octo=False,
                publish_unlocked=_check_publish_token(hdr_pub_token, hdr_gh_repo, publish_tokens),
                studio_kit_dir=studio_kit_dir,
            )

    # 4. Explicit unauthenticated local test mode only.
    if explicit_open_mode:
        return RequestAccess(
            role="local",
            github_repo=hdr_gh_repo,
            github_token=hdr_gh_token,
            octo_key=hdr_octo_key,
            allow_server_octo=True,
            publish_unlocked=True,
            studio_kit_dir=studio_kit_dir,
            workspace_store=workspace_store,
            key_broker=key_broker,
        )
    return None


def create_http_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    auth_token: str | None = None,
    allowed_owners: set[str] | frozenset[str] | None = None,
    github_verifier: Callable[[str, str, frozenset[str]], tuple[bool, str | None]] | None = None,
    octo_verifier: Callable[[str], bool] | None = None,
    publish_tokens: str | dict[str, str] | None = None,
    studio_kit_dir: str | Path | None = None,
    workspace_store: WorkspaceStore | None = None,
    key_broker: KeyBroker | None = None,
    github_user_resolver: Callable[[str], tuple[str, str | None] | None] | None = None,
    github_inviter: Callable[[str, str], bool] | None = None,
    github_oauth_config: tuple[str, str] | None = None,
    github_oauth_exchanger: Callable[[str], tuple[Any, ...] | None] | None = None,
    github_repo_lister: Callable[[str], list[dict[str, Any]]] | None = None,
    github_repo_creator: Callable[[str, str, str, bool], dict[str, Any]] | None = None,
    github_api_requester: GhApiFn | None = None,
    allow_unverified_session: bool = False,
) -> ThreadingHTTPServer:
    """Create the HTTP MCP + workspace + healthcheck server without blocking."""
    if auth_token == "":
        expected_token: str | None = None
    elif auth_token is not None:
        expected_token = auth_token
    else:
        expected_token = os.environ.get("AGENT_STACK_MCP_TOKEN") or None

    explicit_open_mode = workspace_store is None and host in {"localhost", "127.0.0.1", "::1"} and (
        auth_token == "" or (expected_token is None and github_verifier is None and octo_verifier is None)
    )
    owners = _allowed_owners(allowed_owners)
    gh_verify = github_verifier or _default_github_verifier
    octo_verify = octo_verifier or _default_octo_verifier
    auth_cache = _TTLAuthCache(ttl_seconds=300)
    active_broker = key_broker if key_broker is not None else (KeyBroker(workspace_store) if workspace_store is not None else None)

    class _McpHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Never log query strings, including OAuth codes and redirect state.
            print(f"[agent-stack-mcp] {self.command} {self.path.split('?', 1)[0]}", file=sys.stderr)

        def _send_json(
            self,
            status: int,
            body: Any,
            *,
            extra_headers: list[tuple[str, str]] | None = None,
        ) -> None:
            encoded = json.dumps(body).encode("utf-8") if body is not None else b""
            self.send_response(status)
            if body is not None:
                self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.send_header("Cache-Control", "no-store")
            for hdr_name, hdr_val in extra_headers or ():
                self.send_header(hdr_name, hdr_val)
            self.end_headers()
            if encoded:
                self.wfile.write(encoded)

        def _read_optional_body(self) -> bytes | None:
            raw_len = self.headers.get("Content-Length")
            if raw_len is None or raw_len == "":
                return b""
            try:
                length = int(raw_len)
            except ValueError:
                self._send_json(400, {"error": "invalid_content_length"})
                return None
            if length < 0 or length > MAX_HTTP_BODY_BYTES:
                self._send_json(413 if length > MAX_HTTP_BODY_BYTES else 400, {"error": "invalid_body_size"})
                return None
            return self.rfile.read(length) if length > 0 else b""

        def _dispatch_workspace(self, method: str) -> bool:
            route_path = self.path.split("?", 1)[0]
            if not (route_path == "/api/workspace" or route_path.startswith("/api/workspace/")):
                return False
            if workspace_store is None or active_broker is None:
                self._send_json(404, {"error": "not_found"})
                return True
            raw_body = self._read_optional_body()
            if raw_body is None:
                return True
            status, payload, extra_headers = handle_workspace_http_with_headers(
                method,
                self.path,
                self.headers,
                raw_body,
                store=workspace_store,
                broker=active_broker,
                github_user_resolver=github_user_resolver,
                github_inviter=github_inviter,
                github_oauth_config=github_oauth_config,
                github_oauth_exchanger=github_oauth_exchanger,
                github_repo_lister=github_repo_lister,
                github_repo_creator=github_repo_creator,
                github_api_requester=github_api_requester,
                allow_unverified_session=allow_unverified_session,
            )
            self._send_json(status, payload, extra_headers=extra_headers)
            return True

        def do_OPTIONS(self) -> None:  # noqa: N802
            route_path = self.path.split("?", 1)[0]
            if workspace_store is not None and (route_path == "/api/workspace" or route_path.startswith("/api/workspace/")):
                self.send_response(204)
                self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._send_json(404, {"error": "not_found"})

        def do_GET(self) -> None:  # noqa: N802
            if self._dispatch_workspace("GET"):
                return
            if self.path.split("?", 1)[0] == "/health":
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "service": "agent-stack-mcp",
                        "version": __version__,
                        "tools": len(TOOL_DEFINITIONS),
                        "studio_kit": studio_kit_ready(studio_kit_dir),
                        "workspace_enabled": workspace_store is not None,
                    },
                )
                return
            self._send_json(404, {"error": "not_found"})

        def do_PATCH(self) -> None:  # noqa: N802
            if self._dispatch_workspace("PATCH"):
                return
            self._send_json(404, {"error": "not_found"})

        def do_DELETE(self) -> None:  # noqa: N802
            if self._dispatch_workspace("DELETE"):
                return
            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:  # noqa: N802
            if self._dispatch_workspace("POST"):
                return
            if self.path.split("?", 1)[0] != "/mcp":
                self._send_json(404, {"error": "not_found"})
                return

            access = _authorize_request(
                self.headers,
                expected_token=expected_token,
                explicit_open_mode=explicit_open_mode,
                owners=owners,
                gh_verify=gh_verify,
                octo_verify=octo_verify,
                auth_cache=auth_cache,
                publish_tokens=publish_tokens,
                studio_kit_dir=studio_kit_dir,
                workspace_store=workspace_store,
                key_broker=active_broker,
            )
            if access is None:
                self._send_json(401, {"error": "unauthorized"})
                return

            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json(400, {"error": "invalid_content_length"})
                return
            if length <= 0 or length > MAX_HTTP_BODY_BYTES:
                self._send_json(413 if length > MAX_HTTP_BODY_BYTES else 400, {"error": "invalid_body_size"})
                return

            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._send_json(200, _jsonrpc_error(None, -32700, "Parse error", access.secrets()))
                return

            reply = handle_rpc_message(payload, access=access)
            if reply is None:
                self._send_json(202, None)
                return
            self._send_json(200, reply)

    ThreadingHTTPServer.allow_reuse_address = True
    return ThreadingHTTPServer((host, port), _McpHandler)


def serve_http(host: str = "127.0.0.1", port: int = 8765, *, auth_token: str | None = None) -> int:
    """Run the HTTP MCP + optional workspace server until interrupted."""
    db_path = (os.environ.get("AGENT_STACK_WORKSPACE_DB") or "").strip()
    store = WorkspaceStore(db_path) if db_path else None
    broker = KeyBroker(store) if store is not None else None
    server = create_http_server(
        host,
        port,
        auth_token=auth_token,
        workspace_store=store,
        key_broker=broker,
    )
    bound_host, bound_port = server.server_address[:2]
    print(f"[agent-stack-mcp] listening on http://{bound_host}:{bound_port} ({len(TOOL_DEFINITIONS)} tools)", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if store is not None:
            store.close()
    return 0
