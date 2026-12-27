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
import http.client
import ipaddress
import json
import os
import re
import secrets
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Sequence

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
    intersect_collection_patterns,
    normalize_handle,
    normalize_org_id,
    normalize_repo,
    pattern_covers,
)

VALID_BROKER_ACTIONS = frozenset({"read", "write", "edit", "delete"})
_DECISION_LINKS = "MATCH (d:Decision)-[:AFFECTS]->(t:OpenTask) "
_DECISION_FIELDS = (
    "RETURN d.key AS decisionKey, d.title AS decisionTitle, d.status AS decisionStatus, "
    "d.repo AS decisionRepo, t.key AS taskKey, t.title AS taskTitle, "
    "t.status AS taskStatus, t.repo AS taskRepo LIMIT 10"
)
DECISION_CONTEXT_QUERY = _DECISION_LINKS + _DECISION_FIELDS
PROJECT_DECISION_QUERY = (
    _DECISION_LINKS
    + "WHERE toLower(d.repo) = $repo AND toLower(t.repo) = $repo "
    + "AND d.status = 'current' AND t.status = 'open' "
    + _DECISION_FIELDS
)
_COLLECTION_PATTERN_RE = re.compile(r"^(?:\*|[a-z0-9][a-z0-9_.-]{0,62}\*?)$")
_COLLECTION_VALUE_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,62}$")
_UNSCOPED_DOC_ID_RE = re.compile(r"^/(?:api/)?rag/documents/([^/?#]+)")
_METADATA_SAFE_PATHS = frozenset(
    {"/capabilities", "/api/capabilities", "/health", "/api/health", "/workspaces", "/api/workspaces"}
)
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def _is_blocked_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Block loopback, private, link-local, multicast, reserved, and CGNAT/Tailscale IPs."""
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
        or not ip_obj.is_global
    ):
        return True
    return isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NET


def normalize_upstream_url(raw: str | None) -> str:
    """Validate and normalize an optional custom HTTPS Octo server base URL."""
    clean = (raw or "").strip()
    if not clean:
        return ""
    parsed = urllib.parse.urlsplit(clean)
    if parsed.scheme.lower() != "https":
        raise ValidationError("Custom Octo server address must start with https://")
    if parsed.username or parsed.password:
        raise ValidationError("Custom Octo server address must not include embedded credentials")
    if parsed.query or parsed.fragment:
        raise ValidationError("Custom Octo server address must not include a query string or fragment")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValidationError("Custom Octo server address must include a host name")
    if host == "localhost" or any(host.endswith(suffix) for suffix in (".localhost", ".local", ".internal", ".ts.net")):
        raise ValidationError("Custom Octo server address cannot point to a local or internal host")
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None and _is_blocked_ip(ip_obj):
        raise ValidationError("Custom Octo server address cannot point to a private or restricted IP")

    raw_path = parsed.path or ""
    if ".." in raw_path or "\\" in raw_path:
        raise ValidationError("Custom Octo server address contains an invalid path")
    clean_path = raw_path.rstrip("/") or "/api"
    netloc = host if parsed.port is None else (f"[{host}]:{parsed.port}" if ":" in host else f"{host}:{parsed.port}")
    return urllib.parse.urlunsplit(("https", netloc, clean_path, "", ""))


def normalize_collection_patterns(
    raw: Sequence[str] | str | None,
    *,
    default_all: bool = True,
) -> list[str]:
    """Normalize allowed collection/namespace patterns (`*`, exact slug, or `prefix_*`)."""
    if raw is None:
        if default_all:
            return ["*"]
        raise ValidationError("At least one collection pattern is required")

    if isinstance(raw, str):
        parts = [part.strip().lower() for part in raw.split(",")]
    elif isinstance(raw, Sequence):
        parts = [str(item or "").strip().lower() for item in raw]
    else:
        raise ValidationError("Collection patterns must be a list or comma-separated string")

    cleaned = [p for p in parts if p]
    if not cleaned:
        raise ValidationError("At least one valid collection pattern is required")

    for pat in cleaned:
        if ".." in pat or "/" in pat or "\\" in pat or "%" in pat or not _COLLECTION_PATTERN_RE.match(pat):
            raise ValidationError(f"Invalid collection or namespace pattern: {pat}")

    if "*" in cleaned:
        return ["*"]
    return sorted(set(cleaned))


def collection_pattern_covers(parent_patterns: Sequence[str], child_patterns: Sequence[str]) -> bool:
    """Return True iff every child pattern is wholly covered by at least one parent pattern."""
    return all(any(pattern_covers(p, c) for p in parent_patterns) for c in child_patterns)


def collection_matches(target: str, allowed_patterns: Sequence[str]) -> bool:
    """Return True iff concrete collection/namespace `target` matches `allowed_patterns`."""
    clean = (target or "").strip().lower()
    if not clean or not _COLLECTION_VALUE_RE.match(clean):
        return False
    return any(pattern_covers(p, clean) for p in allowed_patterns)


def _append_collection_values(raw: Any, out: list[str]) -> None:
    if raw is None:
        return
    if isinstance(raw, str):
        for part in raw.split(","):
            val = part.strip().lower()
            if val:
                out.append(val)
    elif isinstance(raw, list):
        for item in raw:
            val = str(item or "").strip().lower()
            if val:
                out.append(val)
    else:
        raise ValidationError("Collection target must be a string or list")


def _extract_request_collections(payload: dict[str, Any]) -> tuple[list[str], bool, bool]:
    """Extract all target collections/namespaces across path query, payload, body, filter, and batch items."""
    found: list[str] = []
    raw_path = str(payload.get("path") or "/capabilities").strip()
    split = urllib.parse.urlsplit(raw_path)
    clean_path = split.path.rstrip("/") or "/"
    is_unscoped_id_path = bool(_UNSCOPED_DOC_ID_RE.match(clean_path))

    qs = urllib.parse.parse_qs(split.query)
    for key in ("collection", "namespace", "collections"):
        for val in qs.get(key, ()):
            _append_collection_values(val, found)

    for key in ("collection", "namespace", "collections"):
        _append_collection_values(payload.get(key), found)

    has_unscoped_batch_item = False
    body = payload.get("body")
    if isinstance(body, dict):
        body_default: list[str] = []
        for key in ("collection", "namespace", "collections"):
            _append_collection_values(body.get(key), body_default)
        found.extend(body_default)

        flt = body.get("filter")
        if isinstance(flt, dict):
            for key in ("collection", "namespace", "collections"):
                _append_collection_values(flt.get(key), found)

        docs = body.get("documents")
        if isinstance(docs, list) and docs:
            for item in docs:
                if not isinstance(item, dict):
                    has_unscoped_batch_item = True
                    continue
                item_cols: list[str] = []
                for key in ("collection", "namespace"):
                    _append_collection_values(item.get(key), item_cols)
                if item_cols:
                    found.extend(item_cols)
                elif not body_default:
                    has_unscoped_batch_item = True

    deduped = list(dict.fromkeys(found))
    for col in deduped:
        if "*" in col or not _COLLECTION_VALUE_RE.match(col):
            raise ValidationError(f"Invalid runtime collection or namespace target: {col}")
    return deduped, is_unscoped_id_path, has_unscoped_batch_item


def _prepare_upstream_request(
    payload: dict[str, Any], action: str, targets: list[str], *, scoped: bool, repo: str
) -> dict[str, Any]:
    """Authorize the actual wire method and place the scope where Octo applies it."""
    request = dict(payload)
    path = str(payload.get("path") or "/capabilities").strip()
    split = urllib.parse.urlsplit(path)
    if (split.scheme or split.netloc or split.fragment or not path.startswith("/")
            or any(token in split.path for token in ("%", "..", "\\", "//"))):
        raise ValidationError("Invalid upstream path")
    route = split.path.rstrip("/")
    if route.startswith("/api/"):
        route = route[4:]
    body = request.get("body")
    if body is not None and not isinstance(body, dict):
        raise ValidationError("Upstream request bodies must be JSON objects")
    method = str(payload.get("method") or "").strip().upper()
    query = route in {"/rag/query", "/rag/search"}
    documents = route == "/rag/documents"
    if action == "read":
        # Older callers sent a list filter as a JSON body. Never turn a
        # document listing into a POST (which would insert a document).
        if documents and body is not None and set(body) == {"collection"}:
            request["collection"] = body["collection"]
            request.pop("body")
            body = None
        method = method or ("POST" if body is not None else "GET")
        if method in {"GET", "HEAD"}:
            if body is not None:
                raise AuthorizationError("Read requests cannot carry a body on this route")
        elif method != "POST" or not (query or route == "/graph/query"):
            raise AuthorizationError("Read access does not allow this method and path")
    else:
        methods = {"write": ("POST",), "edit": ("PATCH", "PUT", "POST"), "delete": ("DELETE",)}
        method = method or ("POST" if action == "edit" and documents else methods[action][0])
        if method not in methods[action]:
            raise AuthorizationError("Method does not match requested action")
    request["method"] = method
    if route in _METADATA_SAFE_PATHS and (action == "read" or "path" in payload):
        if action != "read":
            raise AuthorizationError("Workspace metadata is read-only")
        return request
    if route == "/graph/query":
        if (method != "POST" or not body or body.get("language") != "cypher"
                or set(body) - {"workspaceId", "namespace", "language", "query", "params"}
                or not isinstance(body.get("namespace"), str) or not body["namespace"].strip()):
            raise AuthorizationError("Only the read-only decision context query is available")
        # Accept the original fixed request or an already bound request forwarded
        # by another bridge. The only binding comes from the authorized project.
        params = {"repo": repo}
        original = body.get("query") == DECISION_CONTEXT_QUERY and "params" not in body
        bound = body.get("query") == PROJECT_DECISION_QUERY and body.get("params") == params
        if not (original or bound):
            raise AuthorizationError("The decision query must match the authorized project")
        if scoped or bound:
            request["body"] = {**body, "query": PROJECT_DECISION_QUERY, "params": params}
        return request
    if scoped and not (query or documents):
        raise AuthorizationError("This endpoint cannot enforce collection-scoped access")
    if not (query or documents):
        return request

    # A label on the broker envelope alone has no effect on an Octo query.
    # Bind one concrete target to the forwarded filter, document or URL.
    if scoped and len(targets) != 1:
        raise AuthorizationError("Specify one collection per scoped request")
    if len(targets) != 1:
        return request
    collection = targets[0]
    if method in {"GET", "HEAD", "DELETE"}:
        if body is not None:
            raise AuthorizationError("Specify the collection in the URL for this request")
        params = urllib.parse.parse_qsl(split.query, keep_blank_values=True)
        params = [(k, v) for k, v in params if k != "collection"]
        request["path"] = split.path + "?" + urllib.parse.urlencode([*params, ("collection", collection)])
    elif query:
        filters = (body or {}).get("filter", {})
        if not isinstance(filters, dict):
            raise ValidationError("Query filter must be a JSON object")
        request["body"] = {**(body or {}), "filter": {**filters, "collection": collection}}
    else:
        request["body"] = {**(body or {}), "collection": collection}
    return request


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
    custom_url = (binding.get("upstream_url") or "").strip()
    if custom_url:
        custom_url = normalize_upstream_url(custom_url)
        parsed_custom = urllib.parse.urlsplit(custom_url)
        port = parsed_custom.port or 443
        try:
            addr_info = socket.getaddrinfo(parsed_custom.hostname, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise ValidationError(f"Could not resolve custom Octo host: {exc}") from None
        for info in addr_info:
            ip_str = str(info[4][0]).split("%", 1)[0]
            if _is_blocked_ip(ipaddress.ip_address(ip_str)):
                raise ValidationError("Custom Octo server resolved to a private or restricted network address")
        octo_base = custom_url.rstrip("/")
    else:
        octo_base = (os.environ.get("OCTO_URL") or "https://octodb.design-bakery.com/api").rstrip("/")
    path = (payload.get("path") or "/capabilities").strip()
    if not path.startswith("/"):
        path = "/" + path
    if ".." in path:
        raise ValidationError("Invalid upstream path")
    if octo_base.endswith("/api") and path.startswith("/api/"):
        path = path[len("/api") :]

    method = payload["method"]
    body_obj = payload.get("body")
    body_bytes = json.dumps(body_obj).encode("utf-8") if body_obj is not None else None
    headers = {
        "Authorization": f"Bearer {binding['upstream_secret']}",
        "User-Agent": "agent-stack-broker",
    }
    if body_bytes is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{octo_base}{path}", data=body_bytes, headers=headers, method=method)
    try:
        with _HTTPS_OPENER.open(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = {"text": raw}
            return {"status": resp.status, "lane": binding["lane"], "target_ref": binding["target_ref"], "data": parsed}
    except urllib.error.HTTPError as exc:
        err_raw = exc.read().decode("utf-8", errors="replace") if hasattr(exc, "read") else ""
        try:
            err_parsed = json.loads(err_raw) if err_raw else None
        except ValueError:
            err_parsed = err_raw or None
        return {"status": exc.code, "lane": binding["lane"], "target_ref": binding["target_ref"], "error": err_parsed or exc.reason}


class _IPv4FirstHTTPSConnection(http.client.HTTPSConnection):
    """Prefer IPv4 addresses before IPv6 so dual-stack hosts work reliably in IPv4-only containers."""

    def connect(self) -> None:
        err: OSError | None = None
        sock: socket.socket | None = None
        for family in (socket.AF_INET, socket.AF_INET6):
            try:
                infos = socket.getaddrinfo(self.host, self.port, family, socket.SOCK_STREAM)
            except OSError as exc:
                err = exc
                continue
            for af, socktype, proto, _, sa in infos:
                candidate: socket.socket | None = None
                try:
                    candidate = socket.socket(af, socktype, proto)
                    if self.timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:  # type: ignore[attr-defined]
                        candidate.settimeout(self.timeout)
                    if self.source_address:
                        candidate.bind(self.source_address)
                    candidate.connect(sa)
                    sock = candidate
                    break
                except OSError as exc:
                    err = exc
                    if candidate is not None:
                        candidate.close()
            if sock is not None:
                break
        if sock is None:
            raise err or OSError(f"Could not connect to {self.host}:{self.port}")
        self.sock = sock
        if self._tunnel_host:
            self._tunnel()
        server_hostname = self._tunnel_host if self._tunnel_host else self.host
        self.sock = self._context.wrap_socket(self.sock, server_hostname=server_hostname)


class _IPv4FirstHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(_IPv4FirstHTTPSConnection, req, context=self._context)


_HTTPS_OPENER = urllib.request.build_opener(_IPv4FirstHTTPSHandler(context=ssl.create_default_context()))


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
        allowed_actions: Sequence[str] = ("read", "write", "edit"),
        allowed_collections: Sequence[str] | str | None = ("*",),
        upstream_url: str | None = None,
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
        actions = sorted({str(a).strip().lower() for a in allowed_actions if str(a).strip().lower() in VALID_BROKER_ACTIONS})
        if not actions:
            raise ValidationError("At least one valid action is required")
        norm_collections = normalize_collection_patterns(allowed_collections, default_all=True)
        norm_upstream_url = normalize_upstream_url(upstream_url)

        with self._store._lock:  # noqa: SLF001
            self._store._require_project(norm_org, norm_repo)  # noqa: SLF001
            access = self._store.resolve_effective_access(norm_actor, norm_repo, org_id=norm_org)
            if not access["allowed"]:
                raise AuthorizationError("Caller is not a member of this organization")
            if lane == "prod" and access["role"] != "owner":
                raise AuthorizationError("Production bindings are strictly owner-only")
            if ROLE_RANK[access["role"]] < ROLE_RANK["admin"]:
                raise AuthorizationError("Only owners or admins can configure key bindings")

            binding_id = f"bind_{secrets.token_hex(6)}"
            fingerprint = hashlib.sha256(clean_secret.encode("utf-8")).hexdigest()[:10]
            ts = self._store.now()
            self._store._conn.execute(  # noqa: SLF001
                """
                INSERT INTO key_bindings (
                    binding_id, org_id, repo, lane, target_ref, secret_ciphertext,
                    secret_fingerprint, allowed_actions_json, allowed_collections_json, upstream_url, created_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(org_id, repo, lane) DO UPDATE SET
                    target_ref = excluded.target_ref,
                    secret_ciphertext = excluded.secret_ciphertext,
                    secret_fingerprint = excluded.secret_fingerprint,
                    allowed_actions_json = excluded.allowed_actions_json,
                    allowed_collections_json = excluded.allowed_collections_json,
                    upstream_url = excluded.upstream_url,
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
                    json.dumps(norm_collections),
                    norm_upstream_url,
                    norm_actor,
                    ts,
                ),
            )
            self._store._audit(  # noqa: SLF001
                norm_org,
                norm_actor,
                "key_binding.saved",
                f"{norm_repo}:{lane}",
                {
                    "target_ref": clean_ref,
                    "fingerprint": fingerprint,
                    "actions": actions,
                    "collections": norm_collections,
                    "upstream_url": norm_upstream_url,
                },
            )
            self._store._conn.commit()  # noqa: SLF001
            saved = self._store._conn.execute(  # noqa: SLF001
                "SELECT binding_id, org_id, repo, lane, target_ref, secret_fingerprint, allowed_actions_json, allowed_collections_json, upstream_url, created_at FROM key_bindings WHERE org_id = ? AND repo = ? AND lane = ?",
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
            "allowed_collections": json.loads(saved["allowed_collections_json"]),
            "upstream_url": saved["upstream_url"],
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
                "SELECT binding_id, org_id, repo, lane, target_ref, secret_fingerprint, allowed_actions_json, allowed_collections_json, upstream_url, created_at FROM key_bindings WHERE org_id = ? AND repo = ? ORDER BY lane ASC",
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
                    "allowed_collections": json.loads(r["allowed_collections_json"]),
                    "upstream_url": r["upstream_url"],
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
        ttl_seconds: int | None = None,
        scopes: Sequence[str] | None = None,
        collections: Sequence[str] | str | None = None,
    ) -> dict[str, Any]:
        """Mint a short-lived, revocable `acs_lease_` token pinned to project lane, group/member policy & binding."""
        norm_actor = normalize_handle(actor_handle)
        norm_org = normalize_org_id(org_id)
        norm_repo = normalize_repo(repo)
        if lane == "server_management":
            raise AuthorizationError("Server Management is strictly owner-only and never leased")
        if lane not in VALID_LANES:
            raise ValidationError("Lane must be dev_test or prod")
        if ttl_seconds is not None and (not isinstance(ttl_seconds, int) or ttl_seconds < 1 or ttl_seconds > 86400):
            raise ValidationError("Lease TTL must be between 1 and 86400 seconds")

        requested_scopes: list[str] | None = None
        if scopes is not None:
            requested_scopes = sorted({str(s).strip().lower() for s in scopes if str(s).strip()})
            if not requested_scopes:
                raise ValidationError("At least one lease scope is required")
            if "server_management" in requested_scopes:
                raise AuthorizationError("Server Management scope cannot be leased")
            if any(s not in VALID_BROKER_ACTIONS for s in requested_scopes):
                raise ValidationError("Invalid scope requested")

        with self._store._access_transaction():  # noqa: SLF001
            self._store._require_project(norm_org, norm_repo)  # noqa: SLF001
            access = self._store.resolve_effective_access(norm_actor, norm_repo, org_id=norm_org)
            if not access["allowed"]:
                raise AuthorizationError("Caller has no access to this project")

            is_owner = access["role"] == "owner"
            perms = access["permissions"]
            member_policy = access["lease_policy"]
            member_actions = set(member_policy["actions"])
            member_cols = normalize_collection_patterns(member_policy["collections"])
            effective_ttl = ttl_seconds if ttl_seconds is not None else int(member_policy["ttl_seconds"])

            if not is_owner:
                if effective_ttl > int(member_policy["ttl_seconds"]):
                    raise AuthorizationError("Requested lifetime exceeds the teammate lease policy")
                if lane == "prod":
                    if access["role"] == "reviewer" or not perms["live_app_data"]:
                        raise AuthorizationError("Live app data access is not enabled for this teammate")
                    member_actions &= {"read", "write"}
                elif not (perms["working_key_lease"] or perms["dev_ledger_and_test_data"]):
                    raise AuthorizationError("Working key lease is not enabled for this teammate")
                if access["role"] == "reviewer" and requested_scopes is not None and any(s != "read" for s in requested_scopes):
                    raise AuthorizationError("Reviewers are read-only and cannot lease write, edit, or delete scope")

            binding = self._store._conn.execute(  # noqa: SLF001
                "SELECT binding_id, allowed_actions_json, allowed_collections_json FROM key_bindings WHERE org_id = ? AND repo = ? AND lane = ?",
                (norm_org, norm_repo, lane),
            ).fetchone()
            if binding is None:
                raise NotFoundError("No key binding configured for this project lane")

            allowed_on_binding = set(json.loads(binding["allowed_actions_json"]))
            if requested_scopes is None:
                allowed_set = allowed_on_binding if is_owner else (allowed_on_binding & member_actions)
                if access["role"] == "reviewer":
                    allowed_set = allowed_set & {"read"}
                requested_scopes = sorted(allowed_set)
                if not requested_scopes:
                    raise AuthorizationError("Teammate group or policy has no overlapping actions on this binding")
            else:
                if not set(requested_scopes).issubset(allowed_on_binding):
                    raise AuthorizationError("Requested scopes exceed configured lane binding")
                if not is_owner and not set(requested_scopes).issubset(member_actions):
                    raise AuthorizationError("Requested scopes exceed teammate group or lease policy")

            binding_cols = normalize_collection_patterns(json.loads(binding["allowed_collections_json"]))
            if collections is not None:
                lease_cols = normalize_collection_patterns(collections, default_all=True)
                if not collection_pattern_covers(binding_cols, lease_cols):
                    raise AuthorizationError("Requested collections exceed configured binding scope")
                if not is_owner and not collection_pattern_covers(member_cols, lease_cols):
                    raise AuthorizationError("Requested collections exceed teammate group or lease policy")
            else:
                lease_cols = list(binding_cols) if is_owner else intersect_collection_patterns(binding_cols, member_cols)

            raw_lease = f"acs_lease_{secrets.token_urlsafe(24)}"
            lease_id = f"lease_{secrets.token_hex(8)}"
            ts = self._store.now()
            expires_at = ts + effective_ttl
            self._store._conn.execute(  # noqa: SLF001
                """
                INSERT INTO key_leases (
                    lease_id, token_hash, org_id, repo, handle, lane, scopes_json, collections_json, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    lease_id,
                    hash_token(raw_lease),
                    norm_org,
                    norm_repo,
                    norm_actor,
                    lane,
                    json.dumps(requested_scopes),
                    json.dumps(lease_cols),
                    ts,
                    expires_at,
                ),
            )
            self._store._audit(  # noqa: SLF001
                norm_org,
                norm_actor,
                "lease.minted",
                f"{norm_repo}:{lane}",
                {
                    "lease_id": lease_id,
                    "scopes": requested_scopes,
                    "collections": lease_cols,
                    "ttl_seconds": effective_ttl,
                    "group_id": access.get("group_id"),
                    "expires_at": expires_at,
                },
            )

        return {
            "lease_id": lease_id,
            "lease_token": raw_lease,
            "org_id": norm_org,
            "repo": norm_repo,
            "lane": lane,
            "scopes": requested_scopes,
            "collections": lease_cols,
            "group_id": access.get("group_id"),
            "group_name": access.get("group_name"),
            "expires_at": expires_at,
        }

    def mint_auto_lease(
        self,
        actor_handle: str,
        org_id: str,
        repo: str,
        *,
        lane: str = "dev_test",
    ) -> dict[str, Any]:
        """Automatically mint a scoped working lease from the caller's saved group or personal policy."""
        return self.mint_lease(
            actor_handle,
            org_id,
            repo,
            lane=lane,
            ttl_seconds=None,
            scopes=None,
            collections=None,
        )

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
            raise ValidationError("Action must be read, write, edit, or delete")

        all_secrets = self.all_upstream_secrets() + (cred,)
        payload_dict = payload or {}
        lease_cols: list[str] | None = None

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
                lease_cols = normalize_collection_patterns(json.loads(lease["collections_json"]))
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
            member_policy = access["lease_policy"]
            member_actions = set(member_policy["actions"])
            member_cols = normalize_collection_patterns(member_policy["collections"])
            if not is_owner:
                if lane == "prod":
                    if access["role"] == "reviewer" or not perms["live_app_data"]:
                        raise AuthorizationError("Live app data access has been switched off for this teammate")
                    member_actions &= {"read", "write"}
                elif not (perms["working_key_lease"] or perms["dev_ledger_and_test_data"]):
                    raise AuthorizationError("Project data and key access has been switched off")
                if access["role"] == "reviewer" and action != "read":
                    raise AuthorizationError("Reviewers are read-only")
                if action not in member_actions:
                    raise AuthorizationError("Action is not permitted by teammate group or lease scope")

            binding = self._store._conn.execute(  # noqa: SLF001
                "SELECT * FROM key_bindings WHERE org_id = ? AND repo = ? AND lane = ?",
                (norm_org, norm_repo, lane),
            ).fetchone()
            if binding is None:
                raise NotFoundError("No key binding configured for this project lane")
            allowed_on_binding = set(json.loads(binding["allowed_actions_json"]))
            if action not in allowed_on_binding:
                raise AuthorizationError("Action is not permitted on this binding")

            binding_cols = normalize_collection_patterns(json.loads(binding["allowed_collections_json"]))
            effective_cols = lease_cols if lease_cols is not None else binding_cols
            targets, is_unscoped_id_path, has_unscoped_batch_item = _extract_request_collections(payload_dict)

            scoped = binding_cols != ["*"] or effective_cols != ["*"] or (not is_owner and member_cols != ["*"])
            if scoped:
                raw_path = str(payload_dict.get("path") or "/capabilities").strip()
                clean_path = urllib.parse.urlsplit(raw_path).path.rstrip("/") or "/"
                if not (action == "read" and clean_path in _METADATA_SAFE_PATHS):
                    if is_unscoped_id_path:
                        raise AuthorizationError("Direct document ID access requires unrestricted workspace scope")
                    if has_unscoped_batch_item or not targets:
                        raise AuthorizationError("Explicit collection or namespace is required for scoped leases")
                    for col in targets:
                        if not (
                            collection_matches(col, binding_cols)
                            and collection_matches(col, effective_cols)
                            and (is_owner or collection_matches(col, member_cols))
                        ):
                            raise AuthorizationError(f"Collection '{col}' is outside allowed workspace scopes")

            payload_dict = _prepare_upstream_request(payload_dict, action, targets, scoped=scoped, repo=norm_repo)
            binding_ctx = {
                "binding_id": binding["binding_id"],
                "org_id": binding["org_id"],
                "repo": binding["repo"],
                "lane": binding["lane"],
                "target_ref": binding["target_ref"],
                "upstream_secret": binding["secret_ciphertext"],
                "allowed_collections": binding_cols,
                "upstream_url": binding["upstream_url"],
            }
            all_secrets = all_secrets + (binding["secret_ciphertext"],)

        try:
            raw_result = self._upstream(binding_ctx, action, payload_dict)
        except Exception as exc:
            scrubbed_err = scrub_secret_variants(str(exc), all_secrets, mask_acs_tokens=True)
            raise WorkspaceError(f"Upstream broker call failed: {scrubbed_err}") from None

        with self._store._lock:  # noqa: SLF001
            self._store._audit(  # noqa: SLF001
                norm_org,
                actor_handle,
                "broker.executed",
                f"{norm_repo}:{lane}",
                {
                    "action": action,
                    "target_ref": binding_ctx["target_ref"],
                    "collections": targets,
                },
            )
            self._store._conn.commit()  # noqa: SLF001

        # A scoped search must not expose a hit from a different collection,
        # even if the upstream stopped honoring the filter.
        if scoped and action == "read" and targets and isinstance(raw_result, dict):
            data = raw_result.get("data")
            if isinstance(data, dict):
                for key in ("matches", "documents"):
                    for row in data.get(key) or []:
                        if not isinstance(row, dict):
                            raise AuthorizationError("Unverifiable collection response")
                        meta = row.get("metadata")
                        for source in (row, meta if isinstance(meta, dict) else {}):
                            if "collection" in source and source["collection"] not in targets:
                                raise AuthorizationError("Octo returned a different collection")
        return scrub_secret_variants(raw_result, all_secrets, mask_acs_tokens=True)
