"""Stdlib-only JSON-RPC 2.0 MCP server (stdio + HTTP transports).

Exposes strictly the 6 high-level workflow tools in ``mcp_tools.py``.
Logs go to ``stderr`` only so ``stdio`` JSON-RPC framing stays clean.
"""

from __future__ import annotations

import hmac
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, TextIO

from . import __version__
from .mcp_tools import TOOL_DEFINITIONS, TOOL_HANDLERS, redact_secrets

PROTOCOL_VERSION = "2024-11-05"
MAX_HTTP_BODY_BYTES = 1_048_576


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": redact_secrets(message)}}


def handle_rpc_message(message: Any) -> dict[str, Any] | None:
    """Process one parsed JSON-RPC 2.0 request or notification."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _jsonrpc_error(None, -32600, "Invalid JSON-RPC 2.0 request")

    req_id = message.get("id")
    method = str(message.get("method") or "")
    params = message.get("params") or {}
    if not isinstance(params, dict):
        return _jsonrpc_error(req_id, -32602, "Request params must be a JSON object")

    # Notifications have no `id` and expect no reply.
    if method.startswith("notifications/") and "id" not in message:
        return None

    if method == "initialize":
        return _jsonrpc_result(
            req_id,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "agent-stack-mcp", "version": __version__},
            },
        )

    if method == "ping":
        return _jsonrpc_result(req_id, {})

    if method == "tools/list":
        return _jsonrpc_result(req_id, {"tools": TOOL_DEFINITIONS})

    if method == "tools/call":
        name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return _jsonrpc_error(req_id, -32602, "Tool arguments must be a JSON object")
        handler = TOOL_HANDLERS.get(name)
        if handler is None:
            return _jsonrpc_error(req_id, -32602, f"Unknown tool '{name}'")
        try:
            output = redact_secrets(handler(arguments))
            return _jsonrpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": json.dumps(output, indent=2)}],
                    "structuredContent": output,
                    "isError": False,
                },
            )
        except Exception as exc:
            err_text = redact_secrets(str(exc))
            return _jsonrpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": err_text}],
                    "isError": True,
                },
            )

    if "id" not in message:
        return None
    return _jsonrpc_error(req_id, -32601, f"Method '{method}' not found")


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


def _authorize(header_value: str | None, expected_token: str | None) -> bool:
    if not expected_token:
        return True
    if not header_value or not header_value.startswith("Bearer "):
        return False
    supplied = header_value[len("Bearer ") :].strip()
    return hmac.compare_digest(supplied, expected_token)


def create_http_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    auth_token: str | None = None,
) -> ThreadingHTTPServer:
    """Create the HTTP MCP + healthcheck server without blocking."""
    expected_token = auth_token if auth_token is not None else (os.environ.get("AGENT_STACK_MCP_TOKEN") or None)

    class _McpHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            print(f"[agent-stack-mcp] {self.address_string()} - {format % args}", file=sys.stderr)

        def _send_json(self, status: int, body: Any) -> None:
            encoded = json.dumps(body).encode("utf-8") if body is not None else b""
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if encoded:
                self.wfile.write(encoded)

        def do_GET(self) -> None:  # noqa: N802
            if self.path.split("?", 1)[0] == "/health":
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "service": "agent-stack-mcp",
                        "version": __version__,
                        "tools": len(TOOL_DEFINITIONS),
                    },
                )
                return
            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path.split("?", 1)[0] != "/mcp":
                self._send_json(404, {"error": "not_found"})
                return
            if not _authorize(self.headers.get("Authorization"), expected_token):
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
                self._send_json(200, _jsonrpc_error(None, -32700, "Parse error"))
                return

            reply = handle_rpc_message(payload)
            if reply is None:
                self._send_json(202, None)
                return
            self._send_json(200, reply)

    ThreadingHTTPServer.allow_reuse_address = True
    return ThreadingHTTPServer((host, port), _McpHandler)


def serve_http(host: str = "127.0.0.1", port: int = 8765, *, auth_token: str | None = None) -> int:
    """Run the HTTP MCP server until interrupted."""
    server = create_http_server(host, port, auth_token=auth_token)
    bound_host, bound_port = server.server_address[:2]
    print(f"[agent-stack-mcp] listening on http://{bound_host}:{bound_port} (6 tools)", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
