"""Hardened local MCP JSON-RPC 2.0 server with physical single-profile binding and read-time redaction."""

import hmac
import json
import os
import secrets
import sys
from typing import Any, Dict, List, Optional, TextIO
from urllib.parse import urlparse, urlsplit

from . import __version__
from . import context as ach_context
from . import crypto as ach_crypto
from . import db as ach_db
from .redactor import redact_secrets

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

MCP_TOOLS = [
    {
        "name": "search_sessions",
        "description": "Full-text search across the single bound local Ach! profile (BM25 ranked).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query string"},
                "limit": {"type": "integer", "default": 10},
            },
            "required": ["query"],
        },
    },
    {
        "name": "recall_session",
        "description": "Recall a session from the bound profile wrapped in nonce-fenced untrusted-data XML tags.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "Session/conversation ID"},
                "max_chars": {"type": "integer", "default": 8000},
            },
            "required": ["session_id"],
        },
    },
]


def write_runtime_token(path: str) -> str:
    """Generate a 256-bit per-launch Bearer token and persist it with 0o600 permissions."""
    token = secrets.token_hex(32)
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    ach_crypto.enforce_private_permissions(parent, is_dir=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(token + "\n")
    ach_crypto.enforce_private_permissions(path, is_dir=False)
    return token


def validate_http_bind(
    host: str,
    host_header: Optional[str] = None,
    origin: Optional[str] = None,
    auth_header: Optional[str] = None,
    expected_token: Optional[str] = None,
) -> None:
    """
    Security guard for optional HTTP/SSE MCP transport:
    - Mandates loopback-only binding (127.0.0.1 / localhost / ::1).
    - Validates Host (including IPv6 `[::1]:port`) and Origin headers strictly via URL parsing.
    - Requires a constant-time Bearer token match when `expected_token` is set.
    """
    if host not in _LOOPBACK_HOSTS:
        raise ValueError(f"MCP HTTP server must bind to loopback only (127.0.0.1), got: {host!r}")

    if host_header is not None:
        try:
            parsed_host = urlsplit(f"http://{host_header}").hostname
        except ValueError as exc:
            raise PermissionError(f"Malformed Host header: {host_header!r}") from exc
        if parsed_host not in _LOOPBACK_HOSTS:
            raise PermissionError(f"Rejected non-local Host header: {host_header!r}")

    if origin is not None:
        parsed_origin = urlparse(origin)
        if parsed_origin.scheme != "http" or parsed_origin.hostname not in _LOOPBACK_HOSTS:
            raise PermissionError(f"Rejected non-local Origin header: {origin!r}")

    if expected_token is not None:
        prefix = "Bearer "
        if not auth_header or not auth_header.startswith(prefix):
            raise PermissionError("Missing or malformed Authorization Bearer token.")
        provided = auth_header[len(prefix):]
        if not hmac.compare_digest(provided, expected_token):
            raise PermissionError("Invalid Authorization Bearer token.")


def _parse_int_param(args: Dict[str, Any], key: str, default: int) -> int:
    val = args.get(key, default)
    if isinstance(val, bool):
        raise ValueError(f"Parameter '{key}' must be an integer, not bool.")
    try:
        return int(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Parameter '{key}' must be an integer, got: {val!r}") from exc


class MCPServer:
    """
    Physically single-profile-bound MCP JSON-RPC 2.0 server.
    Never loads other profiles' DBs or keys, rejects cross-profile overrides,
    re-redacts at read time, and enforces hard limit/max_chars caps.
    """

    def __init__(
        self,
        db_path: Optional[str] = None,
        profile_id: str = "default",
        max_limit: int = 25,
        max_chars_cap: int = 16000,
    ):
        self.db_path = db_path
        self.profile_id = profile_id
        self.max_limit = max(1, int(max_limit))
        self.max_chars_cap = max(256, int(max_chars_cap))

    def _reject_cross_profile(self, args: Dict[str, Any]) -> Optional[str]:
        requested = args.get("profile") or args.get("profile_id")
        if requested and str(requested) != self.profile_id:
            return (
                f"Cross-profile access denied: MCP server is physically bound to "
                f"profile '{self.profile_id}', cannot query '{requested}'."
            )
        if args.get("all_profiles"):
            return "Cross-profile --all-profiles is disabled in single-profile MCP mode."
        return None

    def _tool_search_sessions(self, args: Dict[str, Any]) -> Dict[str, Any]:
        query = str(args.get("query", "")).strip()
        raw_limit = _parse_int_param(args, "limit", 10)
        limit = max(1, min(raw_limit, self.max_limit))
        results = ach_db.search_sessions_fts(query, db_path=self.db_path)[:limit]
        payload: List[Dict[str, Any]] = [
            {
                "id": r.get("id", ""),
                "profile_id": self.profile_id,
                "cli_id": r.get("cli_id", "antigravity"),
                "title": redact_secrets(str(r.get("title", ""))),
                "workspace": r.get("workspace", ""),
                "timestamp": r.get("timestamp", ""),
                "snippet": redact_secrets(str(r.get("snippet", ""))),
            }
            for r in results
        ]
        return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]}

    def _tool_recall_session(self, args: Dict[str, Any]) -> Dict[str, Any]:
        sid = str(args.get("session_id", "")).strip()
        raw_max_chars = _parse_int_param(args, "max_chars", 8000)
        max_chars = max(256, min(raw_max_chars, self.max_chars_cap))

        conn = ach_db.get_db_connection(self.db_path, read_only=True)
        try:
            row = conn.execute(
                """
                SELECT conversation_id, title, group_name, workspace, timestamp, step_count, last_modified_time, cli_id, source_path
                FROM sessions
                WHERE conversation_id = ?;
                """,
                (sid,),
            ).fetchone()
            if not row:
                return {
                    "isError": True,
                    "content": [{"type": "text", "text": f"Session not found in profile '{self.profile_id}': {sid}"}],
                }
            match: Dict[str, Any] = {
                "id": row["conversation_id"],
                "cli_id": row["cli_id"] or "antigravity",
                "source_path": row["source_path"] or "",
                "title": row["title"] or "Untitled Chat",
                "group": row["group_name"] or "General",
                "workspace": row["workspace"] or "",
                "timestamp": row["timestamp"] or "",
                "profile_id": self.profile_id,
            }
            fts_row = conn.execute(
                "SELECT content FROM sessions_fts WHERE conversation_id = ?;", (sid,)
            ).fetchone()
            if fts_row and fts_row["content"]:
                match["content"] = fts_row["content"]
        finally:
            conn.close()

        formatted = ach_context.format_context(
            match,
            max_chars=max_chars,
            redact=True,
            check_git=False,
        )
        return {"content": [{"type": "text", "text": formatted}]}

    def handle_request(self, req: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(req, dict):
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request: payload must be a JSON object."},
            }

        # JSON-RPC 2.0 notifications omit "id" and expect no response
        if "id" not in req:
            return None

        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}
        if not isinstance(params, dict):
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Invalid params: expected JSON object."},
            }

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "serverInfo": {"name": "ach-mcp", "version": __version__, "profile": self.profile_id},
                    "capabilities": {"tools": {}},
                },
            }

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}

        if method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments") or {}
            if not isinstance(arguments, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "Invalid arguments: expected JSON object."},
                }

            denied = self._reject_cross_profile(arguments)
            if denied:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": denied}}

            try:
                if name == "search_sessions":
                    return {"jsonrpc": "2.0", "id": req_id, "result": self._tool_search_sessions(arguments)}
                if name == "recall_session":
                    return {"jsonrpc": "2.0", "id": req_id, "result": self._tool_recall_session(arguments)}
            except ValueError as exc:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": str(exc)}}

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Unknown tool: {name}"},
            }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def serve_stdio(
        self,
        in_stream: Optional[TextIO] = None,
        out_stream: Optional[TextIO] = None,
    ) -> None:
        """Read newline-delimited JSON-RPC requests from stdin and write responses to stdout."""
        src = in_stream or sys.stdin
        dst = out_stream or sys.stdout
        for raw_line in src:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
                resp = self.handle_request(req)
            except json.JSONDecodeError as exc:
                resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
            if resp is not None:
                dst.write(json.dumps(resp, ensure_ascii=False) + "\n")
                dst.flush()
