"""Host MCP configuration rendering, parsing (TOML/JSON/YAML) and comparison."""

import json
import os
import re
import shlex
import stat
from pathlib import Path
from typing import Optional

from .kb_parser import parse_frontmatter
from .ops import COMMAND_SOURCE, correct_link, home_path, install_targets, same_location
from .runtime import RuntimePaths, resolve_runtime_paths

def connection_settings(paths: RuntimePaths) -> dict:
    entry, _ = install_targets(home_path())
    command = entry if correct_link(entry) else COMMAND_SOURCE
    return {
        "command": str(command),
        "args": ["mcp"],
        "env": {"MEMKB_ROOT": str(paths.state_root), "MEMKB_VAULT": str(paths.vault_root)},
    }


def _quoted(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def print_config() -> str:
    """Render copyable settings for the selected workspace."""
    server = connection_settings(resolve_runtime_paths())
    command = server["command"]
    environment = server["env"]
    codex = ["codex", "mcp", "add", "memkb"]
    for key, value in environment.items():
        codex.extend(("--env", f"{key}={value}"))
    codex.extend(("--", command, "mcp"))
    quoted_command = _quoted(command)
    yaml_fields = [
        f"command: {quoted_command}", "args: [mcp]", "env:",
        *(f"  {key}: {_quoted(value)}" for key, value in environment.items()),
    ]
    return "\n".join((
        "Codex command", shlex.join(codex), "",
        "Codex TOML", "[mcp_servers.memkb]", f"command = {quoted_command}", 'args = ["mcp"]',
        "[mcp_servers.memkb.env]",
        *(f"{key} = {_quoted(value)}" for key, value in environment.items()), "",
        "Antigravity JSON", json.dumps({"mcpServers": {"memkb": server}}, indent=2, ensure_ascii=False), "",
        "DeepSeek Harness YAML (mcpServers-compatible clients)", "mcpServers:", "  memkb:",
        *("    " + line for line in yaml_fields), "",
        "DeepSeek Harness native Cordis overlay (cordis.patch.yml)", "- insert:",
        "    - id: memkb", "      name: '@deepseek-ai/dsh-mcp-client'", "      config:",
        "        serverName: memkb", "        transport: stdio",
        *("        " + line for line in yaml_fields),
    ))


def _toml_string(token: str) -> str:
    if token.startswith("'") and token.endswith("'") and "'" not in token[1:-1]:
        return token[1:-1]
    value = json.loads(token)
    if not isinstance(value, str):
        raise ValueError("expected a TOML string")
    return value


_TOML_TOKEN = r"""(?:"(?:[^"\\]|\\.)*"|'[^']*')"""


def _toml_value(raw: str):
    token = re.fullmatch(rf"({_TOML_TOKEN}|true|false)(?:\s*#.*)?", raw)
    if token:
        value = token[1]
        return value == "true" if value in ("true", "false") else _toml_string(value)
    array = re.fullmatch(rf"\[\s*((?:{_TOML_TOKEN}\s*,\s*)*{_TOML_TOKEN}?\s*,?)\s*\](?:\s*#.*)?", raw)
    if array:
        return [_toml_string(value) for value in re.findall(_TOML_TOKEN, array[1])]
    raise ValueError("unsupported TOML value in memKB entry")


def codex_server(text: str):
    try:
        import tomllib
    except ImportError:
        return _codex_server_legacy(text)
    document = tomllib.loads(text)
    servers = document.get("mcp_servers", {})
    if not isinstance(servers, dict):
        raise ValueError("mcp_servers is not a TOML table")
    return servers.get("memkb")


def _codex_server_legacy(text: str):
    """Read direct memKB tables on Python 3.9/3.10 without a TOML dependency."""
    sections = {}
    fields = None
    multiline = None
    for line in text.splitlines():
        line = line.strip()
        if multiline:
            if re.search(rf"(?<!\\){multiline}", line):
                multiline = None
            continue
        if line.startswith("["):
            header = re.fullmatch(r"\[([^\[\]]+)\](?:\s*#.*)?", line)
            array_table = re.fullmatch(r"\[\[[^\[\]]+\]\](?:\s*#.*)?", line)
            if not header and not array_table:
                raise ValueError("invalid or unsupported TOML table")
            section = header[1].strip() if header else ""
            fields = None
            if section in ("mcp_servers.memkb", "mcp_servers.memkb.env"):
                if section in sections:
                    raise ValueError("duplicate memKB TOML table")
                fields = sections.setdefault(section, {})
            continue
        key, separator, value = line.partition("=")
        value = value.strip()
        if not line or line.startswith("#"):
            continue
        if not separator or not key.strip() or not value or value.startswith("#"):
            raise ValueError("invalid or unsupported TOML assignment")
        if value.startswith(('"""', "'''")) and value.count(value[:3]) == 1:
            if fields is not None and key.strip() in ("command", "args", "MEMKB_ROOT", "MEMKB_VAULT"):
                raise ValueError("unsupported multiline TOML setting in memKB entry")
            multiline = value[:3]
            continue
        key = key.strip()
        if fields is not None and key in ("command", "args", "enabled", "MEMKB_ROOT", "MEMKB_VAULT"):
            if key in fields:
                raise ValueError("duplicate memKB TOML setting")
            fields[key] = _toml_value(value)
    if multiline:
        raise ValueError("unterminated TOML multiline string")
    if not sections:
        return None
    server = sections.get("mcp_servers.memkb", {})
    server["env"] = sections.get("mcp_servers.memkb.env", {})
    return server


def agy_server(text: str):
    document = json.loads(text)
    if not isinstance(document, dict) or not isinstance(document.get("mcpServers", {}), dict):
        raise ValueError("mcpServers is not a JSON object")
    servers = document.get("mcpServers", {})
    if "memkb" in servers and servers["memkb"] is None:
        raise ValueError("memkb is null")
    return servers.get("memkb")


def _yaml_blocks(lines: list):
    """Return siblings and their children for a block in the supported YAML subset."""
    if not lines:
        return []
    indentation = len(lines[0]) - len(lines[0].lstrip(" "))
    blocks = []
    for line in lines:
        spaces = len(line) - len(line.lstrip(" "))
        if spaces < indentation:
            raise ValueError("inconsistent YAML indentation")
        if spaces == indentation:
            blocks.append((line.strip(), []))
        else:
            blocks[-1][1].append(line)
    return blocks


def _yaml_mapping(lines: list) -> dict:
    fields = {}
    for header, children in _yaml_blocks(lines):
        match = re.fullmatch(r"""([\w.-]+|'[^']+'|"[^"]+"):\s*(.*)""", header)
        if not match:
            raise ValueError("unsupported YAML mapping entry")
        name, value = match.groups()
        name = name.strip("'\"")
        if name in fields:
            raise ValueError("duplicate YAML mapping key")
        fields[name] = (value, children)
    return fields


def _yaml_value(raw: str, children: list):
    prefix = " " * (len(children[0]) - len(children[0].lstrip(" "))) if children else ""
    lines = [" " * 2 + line[len(prefix):] for line in children]
    parsed = parse_frontmatter("\n".join(("---", f"value: {raw}", *lines, "---")))
    if parsed.parse_error:
        raise ValueError("unsupported YAML setting in memKB entry")
    value = parsed.fields.get("value")
    return list(value) if isinstance(value, tuple) else value


def _yaml_map_field(field) -> dict:
    raw, children = field
    if not raw or raw.startswith("#"):
        return _yaml_mapping(children)
    if raw.strip() == "{}":
        return {}
    # The verified Cordis format also permits a flat inline env mapping.
    pattern = re.compile(rf"\s*([\w.-]+)\s*:\s*({_TOML_TOKEN}|[^,}}]+)")
    if children or not raw.startswith("{") or not raw.endswith("}"):
        raise ValueError("unsupported YAML mapping value")
    fields = {}
    tail = raw[1:-1].strip()
    while tail:
        match = pattern.match(tail)
        if match is None or match[1] in fields:
            raise ValueError("invalid inline YAML mapping")
        fields[match[1]] = (match[2].strip(), [])
        tail = tail[match.end():].lstrip()
        if tail and not tail.startswith(","):
            raise ValueError("invalid separator in inline YAML mapping")
        tail = tail[1:].lstrip()
    return fields


def _yaml_server(fields: dict) -> dict:
    server = {
        name: _yaml_value(*fields[name])
        for name in ("command", "args", "transport", "enabled") if name in fields
    }
    environment = _yaml_map_field(fields.get("env", ("", [])))
    server["env"] = {
        name: _yaml_value(*environment[name]) for name in ("MEMKB_ROOT", "MEMKB_VAULT")
        if name in environment
    }
    return server


def dsh_server(text: str):
    lines = [
        line for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#") and line.strip() not in ("---", "...")
    ]
    if not lines or (len(lines) == 1 and re.fullmatch(r"\[\s*\](?:\s*#.*)?", lines[0].strip())):
        return None
    if not lines[0].startswith("- "):
        document = _yaml_mapping(lines)
        servers = _yaml_map_field(document.get("mcpServers", ("", [])))
        if "memkb" not in servers:
            return None
        return {**_yaml_server(_yaml_map_field(servers["memkb"])), "compatibility_only": True}
    found = []
    for operation, entries in _yaml_blocks(lines):
        if not re.fullmatch(r"-\s+insert:\s*(?:#.*)?", operation):
            continue
        for item, children in _yaml_blocks(entries):
            if not item.startswith("- "):
                raise ValueError("expected a Cordis insert item")
            offset = len(entries[0]) - len(entries[0].lstrip(" ")) + 2
            plugin = _yaml_mapping([" " * offset + item[2:], *children])
            if _yaml_value(*plugin.get("name", ("", []))) != "@deepseek-ai/dsh-mcp-client":
                continue
            config = _yaml_map_field(plugin.get("config", ("", [])))
            if _yaml_value(*config.get("serverName", ("", []))) == "memkb":
                found.append(_yaml_server(config))
    if len(found) > 1:
        raise ValueError("duplicate Cordis memKB server")
    if not found:
        return None
    if found[0].get("transport") != "stdio":
        raise ValueError("Cordis memKB transport must be stdio")
    return found[0]


def check_host(path: Path, parser, expected: Optional[dict], defaults: dict) -> dict:
    report = {"path": str(path)}
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("host configuration is not a regular file")
            raw = stream.read(4 * 1024 * 1024 + 1)
        if len(raw) > 4 * 1024 * 1024:
            raise ValueError("host configuration exceeds 4 MiB")
        server = parser(raw.decode("utf-8"))
    except FileNotFoundError:
        return {**report, "status": "missing", "reason": "host configuration file is missing"}
    except (OSError, ValueError, RecursionError):
        return {**report, "status": "invalid", "reason": "host configuration is unreadable or uses unsupported syntax"}
    if server is None:
        return {**report, "status": "pending", "reason": "memKB server entry is missing"}
    if not isinstance(server, dict):
        return {**report, "status": "invalid", "reason": "memKB server entry is not an object"}
    if expected is None:
        return {**report, "status": "unverified", "reason": "resolve the local workspace to verify the entry"}
    mismatches = []
    command = server.get("command")
    try:
        launchable = (
            isinstance(command, str) and Path(command).is_absolute() and Path(command).resolve() == COMMAND_SOURCE
            and os.access(command, os.X_OK)
        )
    except (OSError, RuntimeError, ValueError):
        launchable = False
    if not launchable:
        mismatches.append("command")
    if server.get("args") != expected["args"]:
        mismatches.append("args")
    environment = server.get("env", {})
    for name, value in expected["env"].items():
        try:
            configured = Path(environment.get(name, defaults.get(name)))
            if not configured.is_absolute() or not same_location(configured.resolve(), Path(value)):
                mismatches.append(name)
        except (AttributeError, TypeError, OSError, RuntimeError, ValueError):
            mismatches.append(name)
    if server.get("enabled") is False or server.get("disabled") is True:
        mismatches.append("enabled")
    if mismatches:
        return {**report, "status": "invalid", "fields": mismatches}
    if parser is dsh_server and server.get("compatibility_only"):
        return {
            **report, "status": "compatibility_only",
            "reason": "mcpServers fields match; native Cordis requires a loader patch array",
        }
    return {**report, "status": "configured"}
