"""JSON-RPC stdio transport, MCP lifecycle and protocol compatibility."""

import json
import sqlite3
import sys

from . import __version__, contracts, pref_store
from .runtime import MemKBError

SUPPORTED_PROTOCOL_VERSIONS = ("2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
_MODERN_VERSION, *_LEGACY_VERSIONS = SUPPORTED_PROTOCOL_VERSIONS
_MAX_BODY_BYTES = 4 * 1024 * 1024
_DISCARD_BYTES = 64 * 1024
_PROTOCOL_VERSION = "io.modelcontextprotocol/protocolVersion"
_CLIENT_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
_CLIENT_INFO = "io.modelcontextprotocol/clientInfo"
_SERVER_INFO = "io.modelcontextprotocol/serverInfo"
_IDENTITY = {"name": "memkb", "version": __version__}
_CAPABILITIES = {"tools": {"listChanged": False}}
_UNCACHED = {"ttlMs": 0, "cacheScope": "private"}
_CLIENT_NAMES = {
    "codex": "codex",
    "codex-cli": "codex",
    "codex-mcp-client": "codex",
    "agy": "agy",
    "antigravity": "agy",
    "antigravity-client": "agy",
    "dsh": "dsh",
    "dsh-mcp-client": "dsh",
    "deepseek-harness": "dsh",
    "deepseek harness": "dsh",
}


class _ProtocolError(Exception):
    def __init__(self, code, message, data=None):
        super().__init__(message)
        self.code = code
        self.data = data


def _response(request_id, **body):
    return {"jsonrpc": "2.0", "id": request_id, **body}


def _error_response(request_id, error):
    body = {"code": error.code, "message": str(error)}
    if error.data is not None:
        body["data"] = error.data
    return _response(request_id, error=body)


def _reject_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


def _messages(stream):
    """Yield a decoded request or one framing error per input line."""
    while True:
        frame = stream.readline(_MAX_BODY_BYTES + 2)
        if not frame:
            return
        terminated = frame.endswith(b"\n")
        if terminated:
            frame = frame[:-2] if frame.endswith(b"\r\n") else frame[:-1]
        if len(frame) > _MAX_BODY_BYTES:
            if not terminated:
                while True:
                    tail = stream.readline(_DISCARD_BYTES)
                    if not tail or tail.endswith(b"\n"):
                        break
            yield _ProtocolError(-32700, "Message exceeds the 4 MiB limit")
            continue
        try:
            yield json.loads(frame.decode("utf-8"), parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            yield _ProtocolError(-32700, "Invalid JSON")


def _normalize_client(info):
    name = info.get("name") if isinstance(info, dict) else None
    if not isinstance(name, str) or len(name) > 64:
        return "unknown"
    return _CLIENT_NAMES.get(name.strip().casefold(), "unknown")


def _tool_result(name, arguments, version, client):
    try:
        payload = contracts.dispatch(name, arguments, client=client)
        is_error = False
    except MemKBError as error:
        payload = {"code": error.code, "message": str(error), "details": error.details}
        is_error = True
    result = {"content": [{"type": "text", "text": json.dumps(payload)}], "isError": is_error}
    # Structured tool results were introduced in the June 2025 revision.
    if version in (_MODERN_VERSION, "2025-11-25", "2025-06-18"):
        result["structuredContent"] = payload
    return result


class _Session:
    def __init__(self):
        self.legacy_version = None
        self.legacy_ready = False
        self.legacy_client = "unknown"

    def _initialize(self, params):
        if self.legacy_version is not None:
            raise _ProtocolError(-32600, "Legacy initialization is already underway or complete")
        requested = params.get("protocolVersion")
        client = params.get("clientInfo")
        if (
            not isinstance(requested, str) or not requested
            or not isinstance(params.get("capabilities"), dict)
            or not isinstance(client, dict)
            or any(not isinstance(client.get(key), str) for key in ("name", "version"))
        ):
            raise _ProtocolError(-32602, "initialize requires protocolVersion, capabilities and clientInfo")
        self.legacy_version = requested if requested in _LEGACY_VERSIONS else _LEGACY_VERSIONS[0]
        self.legacy_client = _normalize_client(client)
        return {
            "protocolVersion": self.legacy_version,
            "serverInfo": _IDENTITY,
            "capabilities": _CAPABILITIES,
        }

    def _request(self, method, params):
        meta = params.get("_meta", {})
        if not isinstance(meta, dict):
            raise _ProtocolError(-32602, "_meta must be an object")
        modern = method == "server/discover" or _PROTOCOL_VERSION in meta or _CLIENT_CAPABILITIES in meta
        if modern:
            version = meta.get(_PROTOCOL_VERSION)
            if not isinstance(version, str) or not isinstance(meta.get(_CLIENT_CAPABILITIES), dict):
                raise _ProtocolError(-32602, "Request _meta must declare a protocol version and client capabilities")
            if version != _MODERN_VERSION:
                raise _ProtocolError(-32022, "Unsupported protocol version", {
                    "requested": version, "supported": list(SUPPORTED_PROTOCOL_VERSIONS),
                })
            result = self._dispatch(method, params, version, _normalize_client(meta.get(_CLIENT_INFO)))
            if method in ("server/discover", "tools/list"):
                result.update(_UNCACHED)
            return {**result, "resultType": "complete", "_meta": {_SERVER_INFO: _IDENTITY}}

        if method == "initialize":
            return self._initialize(params)
        if method != "ping" and not self.legacy_ready:
            raise _ProtocolError(-32602, "Complete legacy initialization or declare the request's protocol metadata")
        return self._dispatch(method, params, self.legacy_version, self.legacy_client)

    def _dispatch(self, method, params, version, client):
        if method == "ping":
            return {}
        if method == "server/discover":
            if params.keys() - {"_meta"}:
                raise _ProtocolError(-32602, "server/discover accepts only _meta")
            return {"supportedVersions": list(SUPPORTED_PROTOCOL_VERSIONS), "capabilities": _CAPABILITIES}
        if method == "tools/list":
            if "cursor" in params:
                raise _ProtocolError(-32602, "The tool list fits on one page and has no continuation cursor")
            return {"tools": [tool.descriptor() for tool in contracts.TOOLS.values()]}
        if method == "tools/call":
            if params.keys() - {"_meta", "name", "arguments"}:
                raise _ProtocolError(-32602, "Unexpected tools/call parameter")
            name = params.get("name")
            if not isinstance(name, str) or not name:
                raise _ProtocolError(-32602, "tools/call requires a tool name")
            if name not in contracts.TOOLS:
                raise _ProtocolError(-32602, f"Unknown tool: {name}")
            arguments = params.get("arguments", {})
            if not isinstance(arguments, dict):
                raise _ProtocolError(-32602, "tools/call arguments must be an object")
            return _tool_result(name, arguments, version, client)
        raise _ProtocolError(-32601, f"Unknown method: {method}")

    def handle(self, message):
        if isinstance(message, _ProtocolError):
            return _error_response(None, message)
        if not isinstance(message, dict):
            return _error_response(None, _ProtocolError(-32600, "Expected a JSON-RPC request object"))
        request_id = message.get("id")
        valid_id = type(request_id) in (str, int)
        method = message.get("method")
        if message.get("jsonrpc") != "2.0" or not isinstance(method, str) or ("id" in message and not valid_id):
            return _error_response(request_id if valid_id else None, _ProtocolError(-32600, "Invalid JSON-RPC request"))

        params = message.get("params", {})
        if not valid_id:
            if method == "notifications/initialized" and isinstance(params, dict) and self.legacy_version is not None:
                self.legacy_ready = True
            return None
        try:
            if not isinstance(params, dict):
                raise _ProtocolError(-32602, "Request params must be an object")
            return _response(request_id, result=self._request(method, params))
        except _ProtocolError as error:
            return _error_response(request_id, error)


def serve() -> int:
    """Check the preference store and serve until the client closes stdin."""
    try:
        pref_store.check_preferences()
    except (MemKBError, OSError, sqlite3.Error) as error:
        code = error.code if isinstance(error, MemKBError) else "PREFERENCE_UNAVAILABLE"
        print(f"{code}: {error}", file=sys.stderr)
        return 1

    session = _Session()
    try:
        for message in _messages(sys.stdin.buffer):
            response = session.handle(message)
            if response is not None:
                sys.stdout.buffer.write(json.dumps(response).encode("utf-8") + b"\n")
                sys.stdout.buffer.flush()
    except BrokenPipeError:
        return 0
    return 0
