"""Workspace initialization, installation, diagnostics and recovery."""

import errno
import json
import os
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Optional
from uuid import uuid4

from . import db, kb_draft, kb_resources, kb_store, pref_store
from .kb_parser import (
    ASSETS_ROOT,
    FORMAL_DIRECTORIES,
    KIT_ASSETS_DIR,
    KNOWLEDGE_DIRECTORIES,
    TEMPLATES_DIR,
    parse_frontmatter,
)
from .runtime import (
    TEMPLATE_VERSION,
    MemKBError,
    RuntimePaths,
    WorkspaceConfig,
    atomic_create_text,
    atomic_replace_text,
    check_directory,
    existing_path_mode,
    lock_directory,
    publish_workspace_config,
    resolve_child_path,
    resolve_runtime_paths,
)

_REPO = Path(__file__).resolve().parents[1]
_VAULT_ASSETS_ROOT = _REPO / "assets/vault"
_SKILL_SOURCE = _REPO / "assets/skill/memory-kb/SKILL.md"
_COMMAND_SOURCE = _REPO / "bin/memkb"
_VAULT_IGNORE = ".DS_Store\n.obsidian/workspace.json\n.obsidian/workspace-mobile.json\n"
_VAULT_DIRS = (*KNOWLEDGE_DIRECTORIES, TEMPLATES_DIR, ASSETS_ROOT, KIT_ASSETS_DIR)
_VAULT_ASSETS = (
    "INDEX.md",
    "治理看板.base",
    f"{TEMPLATES_DIR}/research.md",
    f"{TEMPLATES_DIR}/decision.md",
    f"{TEMPLATES_DIR}/playbook.md",
    f"{TEMPLATES_DIR}/concept.md",
    f"{TEMPLATES_DIR}/kit.md",
)
_VAULT_MARKERS = tuple(
    f"{directory}/.gitkeep" for directory in (*KNOWLEDGE_DIRECTORIES, KIT_ASSETS_DIR)
)


def _read_git_marker(vault: Path, path: Path) -> bytes:
    marker = resolve_child_path(vault, path)
    if marker.is_file():
        with marker.open("rb") as stream:
            contents = stream.read(4097)
        if len(contents) <= 4096:
            return contents.rstrip(b"\r\n")
    raise MemKBError("INVALID_CONFIG", f"Invalid local Git marker: {path}")


def _existing_git(vault: Path) -> bool:
    mode = existing_path_mode(vault, ".git")
    if mode is None:
        return False
    git_dir = resolve_child_path(vault, ".git")
    if stat.S_ISREG(mode):
        pointer = _read_git_marker(vault, git_dir)
        if not pointer.startswith(b"gitdir: ") or not pointer[8:]:
            raise MemKBError("INVALID_CONFIG", f"Invalid local Git pointer: {git_dir}")
        git_dir = resolve_child_path(vault, os.fsdecode(pointer[8:]))

    head = _read_git_marker(vault, git_dir / "HEAD")
    if not (
        (head.startswith(b"ref: refs/") and head[10:] and b"\n" not in head)
        or re.fullmatch(rb"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?", head)
    ):
        raise MemKBError("INVALID_CONFIG", f"Invalid local Git HEAD: {git_dir}")
    common_dir = git_dir
    common_marker = resolve_child_path(vault, git_dir / "commondir")
    if common_marker.exists():
        pointer = _read_git_marker(vault, common_marker)
        common_dir = resolve_child_path(vault, git_dir / os.fsdecode(pointer))
    for name in ("objects", "refs"):
        if not resolve_child_path(vault, common_dir / name).is_dir():
            raise MemKBError("INVALID_CONFIG", f"Missing local Git {name} directory: {common_dir}")
    return True


def _preflight(paths: RuntimePaths) -> None:
    for config in protected_host_paths():
        if any(_overlap(root, config) for root in (paths.state_root, paths.vault_root)):
            raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Workspace overlaps host configuration: {config}")
    vault = paths.vault_root
    check_directory(vault)
    for directory in _VAULT_DIRS:
        check_real_directory(vault / directory)
    for name in (".gitignore", *_VAULT_MARKERS, *_VAULT_ASSETS):
        _vault_file_exists(vault, name)
    _existing_git(vault)


def check_real_directory(path: Path) -> None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(mode):
        raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a real Vault directory: {path}")


def _vault_file_exists(vault: Path, name: str) -> bool:
    mode = existing_path_mode(vault, name)
    if mode is not None and not stat.S_ISREG(mode):
        raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a regular file: {vault / name}")
    return mode is not None


def _init_vault_files(vault: Path) -> None:
    for directory in _VAULT_DIRS:
        path = vault / directory
        path.mkdir(exist_ok=True)
        check_real_directory(path)

    for name in (".gitignore", *_VAULT_MARKERS, *_VAULT_ASSETS):
        if _vault_file_exists(vault, name):
            continue
        relative = Path(name)
        if name == ".gitignore":
            contents = _VAULT_IGNORE
        elif relative.name == ".gitkeep":
            contents = ""
        else:
            contents = (_VAULT_ASSETS_ROOT / relative).read_text(encoding="utf-8")
        try:
            atomic_create_text(vault, name, contents)
        except FileExistsError:
            # A concurrent writer may have supplied the asset after our check.
            if not _vault_file_exists(vault, name):
                raise


def _init_git(vault: Path) -> None:
    if _existing_git(vault):
        return

    # Git must own only the staging directory until initialization succeeds.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    try:
        with tempfile.TemporaryDirectory(prefix=".memkb-git-", dir=vault) as staging:
            subprocess.run(
                ["git", "init", "--quiet", "--template=", staging],
                cwd=staging,
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            target = resolve_child_path(vault, ".git")
            if _existing_git(vault):
                return
            try:
                (Path(staging) / ".git").rename(target)
            except OSError as error:
                if error.errno not in (errno.EEXIST, errno.ENOTEMPTY) or not _existing_git(vault):
                    raise
    except subprocess.CalledProcessError as error:
        detail = error.stderr.strip() or f"exit status {error.returncode}"
        raise MemKBError("GIT_INIT_FAILED", f"Git initialization failed: {detail}") from error
    except OSError as error:
        raise MemKBError("GIT_INIT_FAILED", f"Git initialization failed: {error}") from error


def init_workspace() -> WorkspaceConfig:
    """Initialize a local workspace or reuse its existing Vault binding."""
    try:
        paths = resolve_runtime_paths()
        _preflight(paths)
        paths.state_root.mkdir(parents=True, exist_ok=True)

        with lock_directory(paths.state_root) as state_lock:
            # A competing init may have bound the state while we waited.
            paths = resolve_runtime_paths(state_lock=state_lock)
            _preflight(paths)
            return _initialize_workspace(paths)
    except (OSError, UnicodeError) as error:
        raise MemKBError("INIT_FAILED", f"Workspace initialization failed: {error}") from error


def _initialize_workspace(paths: RuntimePaths) -> WorkspaceConfig:
    paths.vault_root.mkdir(parents=True, exist_ok=True)
    _init_git(paths.vault_root)
    _init_vault_files(paths.vault_root)
    return paths.config if paths.config is not None else publish_workspace_config(paths)


# Exact bytes from the published V1.0.0 skeleton (f44f201).
_ORIGINAL_ASSET_HASHES = {
    "INDEX.md": "137db1a12c640827d0df04874481e5d154e019a590be9a7eff2969790352c0d8",
    "_templates/concept.md": "eb907176f99a6c73c8b55b1673335d4155da4e95872ce90d872fb52a9d5174a3",
    "_templates/decision.md": "1d22049e326e915e421fb266c24646ff90500ed75e32ae15abd568952c16e188",
    "_templates/playbook.md": "a043fd7f21c072e05204123f1d247cd43e13c4a8bb5587f22464ccd72d10ad22",
    "_templates/research.md": "6810c5f2ed344aa4ea5eaa99be338bd4ccb808adb0f4d83bb8842f4db0b6be63",
    "治理看板.base": "607d624d7d466ab0e1ce319a5c48c48ec604a90e4f58457f453502b9704cd2ee",
}


@dataclass(frozen=True)
class InstallStep:
    action: str
    path: Path
    reason: str
    content: Optional[bytes] = None
    original: Optional[bytes] = None


@dataclass(frozen=True)
class InstallReport:
    steps: list
    trigram: dict


def _home_path() -> Path:
    return Path.home().resolve()


def _host_paths(*, dsh_config=None) -> dict:
    home = _home_path()
    codex_home = Path(os.environ.get("CODEX_HOME") or home / ".codex").expanduser().absolute()
    dsh_home = Path(os.environ.get("DSH_HOME") or home / ".dsh").expanduser().absolute()
    return {
        "codex": codex_home / "config.toml",
        "agy": home / ".gemini/config/mcp_config.json",
        "dsh": Path(dsh_config).expanduser().absolute() if dsh_config else dsh_home / "cordis.patch.yml",
    }


def protected_host_paths():
    for path in _host_paths().values():
        yield path
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError):
            continue
        if resolved != path:
            yield resolved


def _install_targets(home: Path):
    return home / ".local/bin/memkb", home / ".agents/skills/memory-kb/SKILL.md"


def _overlap(first: Path, second: Path) -> bool:
    for left, right in ((first, second), (second, first)):
        if any(_same_location(left, path) for path in (right, *right.parents)):
            return True
    return False


def _same_location(first: Path, second: Path) -> bool:
    if first == second:
        return True
    try:
        return first.samefile(second)
    except OSError:
        return False


def _require_real_directories(root: Path, parent: Path) -> None:
    for part in parent.relative_to(root).parts:
        root = root / part
        check_real_directory(root)


@contextmanager
def ensure_private_directory(root: Path, target: Path):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        parent = os.open(root, flags)
        stack.callback(os.close, parent)
        for part in target.relative_to(root).parts:
            try:
                os.mkdir(part, dir_fd=parent)
            except FileExistsError:
                pass
            try:
                parent = os.open(part, flags, dir_fd=parent)
            except OSError as error:
                if error.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Install directory changed: {target}") from error
                raise
            stack.callback(os.close, parent)
        yield parent


def _regular_contents(path: Path, *, dir_fd=None) -> Optional[bytes]:
    try:
        descriptor = os.open(
            path.name if dir_fd is not None else path,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=dir_fd,
        )
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a regular file: {path}") from error
        raise
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a regular file: {path}")
        return stream.read()


def _correct_link(path: Path) -> bool:
    return path.is_symlink() and path.exists() and path.resolve() == _COMMAND_SOURCE


def _link_step(entry: Path) -> InstallStep:
    if _correct_link(entry):
        return InstallStep("skip", entry, "already linked to this checkout")
    if entry.exists() or entry.is_symlink():
        raise MemKBError("INSTALL_CONFLICT", f"Existing command is not owned by this checkout: {entry}")
    return InstallStep("link", entry, f"link to {_COMMAND_SOURCE}")


def _copy_step(path: Path, content: bytes, reason: str) -> InstallStep:
    current = _regular_contents(path)
    if current is None:
        return InstallStep("create", path, reason, content)
    if current == content:
        return InstallStep("skip", path, "already matches")
    raise MemKBError("INSTALL_CONFLICT", f"Existing file conflicts with {reason}: {path}")


def _asset_steps(paths: RuntimePaths, upgrade: bool):
    vault = paths.vault_root
    for name in _VAULT_ASSETS:
        asset = vault / name
        payload = (_VAULT_ASSETS_ROOT / name).read_bytes()
        previous = _regular_contents(asset)
        if previous is None:
            yield InstallStep("create", asset, "initialize system asset")
        elif previous == payload:
            yield InstallStep("skip", asset, "current system asset")
        elif not upgrade:
            yield InstallStep("skip", asset, "preserve existing asset")
        else:
            digest = sha256(previous).hexdigest()
            if digest == _ORIGINAL_ASSET_HASHES.get(name):
                directory = paths.state_root / "backups/template-assets"
                _require_real_directories(paths.state_root, directory)
                backup = directory / f"{digest}-{asset.name}"
                yield _copy_step(backup, previous, "backup of original system asset")
                yield InstallStep("replace", asset, "upgrade backed-up system asset", payload, previous)
            else:
                version = TEMPLATE_VERSION
                current_digest = sha256(payload).hexdigest()[:12]
                reference = asset.with_name(f"{asset.stem}.memkb-{version}-{current_digest}{asset.suffix}")
                yield InstallStep("skip", asset, "preserve customized or unrecognized asset")
                yield _copy_step(reference, payload, "reference for customized asset")


def _install_plan(paths: RuntimePaths, home: Path, upgrade: bool) -> list:
    _preflight(paths)
    if sys.version_info < (3, 9) or shutil.which("git") is None:
        raise MemKBError("INSTALL_PREREQUISITE", "Installing memKB requires Python 3.9 or later and Git")
    entry, skill = _install_targets(home)
    for path in (entry, skill):
        _require_real_directories(home, path.parent)
        if any(_overlap(root, path) for root in (paths.state_root, paths.vault_root)):
            raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Workspace overlaps install target: {path}")
        if any(_overlap(config, path) for config in protected_host_paths()):
            raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Install target overlaps host configuration: {path}")

    steps = [_link_step(entry), _copy_step(skill, _SKILL_SOURCE.read_bytes(), "bundled memory-kb Skill")]
    directories = (
        paths.state_root, paths.vault_root,
        *(paths.vault_root / name for name in _VAULT_DIRS),
    )
    for directory in directories:
        steps.append(InstallStep("skip" if directory.exists() else "create", directory, "workspace directory"))
    git = paths.vault_root / ".git"
    steps.append(InstallStep("skip" if _existing_git(paths.vault_root) else "create", git, "local Vault Git"))
    for name in (".gitignore", *_VAULT_MARKERS):
        exists = _vault_file_exists(paths.vault_root, name)
        steps.append(InstallStep("skip" if exists else "create", paths.vault_root / name, "Vault marker"))
    steps.extend(_asset_steps(paths, upgrade))
    config_path = paths.state_root / "config.json"
    if paths.config is None:
        steps.append(InstallStep("create", config_path, "bind state to Vault"))
    elif upgrade and paths.config.template_version != TEMPLATE_VERSION:
        previous = _regular_contents(config_path)
        if previous is None:
            raise MemKBError("INSTALL_CONFLICT", f"Workspace binding changed: {config_path}")
        contents = json.loads(previous)
        contents.update(
            template_version=TEMPLATE_VERSION,
            updated_at=datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        )
        payload = (json.dumps(contents, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        steps.append(InstallStep("replace", config_path, "record template delivery version", payload, previous))
    else:
        steps.append(InstallStep("skip", config_path, "preserve workspace binding"))
    return steps


def _apply_install_step(paths: RuntimePaths, home: Path, step: InstallStep) -> None:
    if step.action == "link":
        with ensure_private_directory(home, step.path.parent) as parent:
            try:
                os.symlink(_COMMAND_SOURCE, step.path.name, dir_fd=parent)
            except FileExistsError:
                _link_step(step.path)
        return
    if step.content is None:
        return
    root = next(directory for directory in (paths.state_root, paths.vault_root, home) if directory in step.path.parents)
    _require_real_directories(root, step.path.parent)
    name = str(step.path.relative_to(root))
    contents = step.content.decode("utf-8")
    if step.action == "create":
        with ensure_private_directory(root, step.path.parent):
            try:
                atomic_create_text(root, name, contents)
            except FileExistsError:
                _copy_step(step.path, step.content, step.reason)
    elif step.action == "replace":
        if root == paths.state_root and name == "config.json":
            if _regular_contents(step.path) != step.original:
                raise MemKBError("INSTALL_CONFLICT", f"Workspace binding changed: {step.path}")
            # The state lock serializes writers. Keep the original binding visible until publication.
            atomic_replace_text(root, name, contents)
        else:
            _publish_upgrade(root, step, contents)


def _publish_upgrade(root: Path, step: InstallStep, contents: str) -> None:
    """Keep the displaced inode recoverable and publish without replacing a racing file."""
    path = step.path
    recovery_dir = f".memkb-preserved-{uuid4().hex}"
    preserved = path.parent / recovery_dir / path.name
    with ensure_private_directory(root, path.parent) as parent:
        os.mkdir(recovery_dir, mode=0o700, dir_fd=parent)
        try:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            recovery = os.open(recovery_dir, flags, dir_fd=parent)
            try:
                os.rename(path.name, path.name, src_dir_fd=parent, dst_dir_fd=recovery)
                try:
                    if _regular_contents(preserved, dir_fd=recovery) != step.original:
                        raise MemKBError("INSTALL_CONFLICT", f"File changed during upgrade: {path}")
                    atomic_create_text(root, str(path.relative_to(root)), contents)
                except BaseException as error:
                    try:
                        os.link(path.name, path.name, src_dir_fd=recovery, dst_dir_fd=parent, follow_symlinks=False)
                    except OSError as restore_error:
                        raise MemKBError(
                            "INSTALL_CONFLICT", f"Upgrade interrupted for {path}; previous contents saved at {preserved}",
                            preserved_path=str(preserved),
                        ) from restore_error
                    os.unlink(path.name, dir_fd=recovery)
                    if isinstance(error, FileExistsError):
                        raise MemKBError("INSTALL_CONFLICT", f"File appeared during upgrade: {path}") from error
                    raise
                # Retain a captured inode if an editor holding it open has changed its bytes.
                if _regular_contents(preserved, dir_fd=recovery) != step.original:
                    raise MemKBError(
                        "INSTALL_CONFLICT", f"Concurrent edit preserved at {preserved}",
                        preserved_path=str(preserved),
                    )
                os.unlink(path.name, dir_fd=recovery)
            finally:
                os.close(recovery)
        finally:
            try:
                os.rmdir(recovery_dir, dir_fd=parent)
            except OSError as error:
                if error.errno != errno.ENOTEMPTY:
                    raise


def install_workspace(*, dry_run=False, upgrade_templates=False) -> InstallReport:
    """Preview or perform the same preflighted installation."""
    try:
        paths = resolve_runtime_paths()
        home = _home_path()
        trigram = _checked(_check_trigram)
        steps = _install_plan(paths, home, upgrade_templates)
        if dry_run:
            return InstallReport(steps, trigram)
        try:
            paths.state_root.mkdir(parents=True)
            created_state = True
        except FileExistsError:
            created_state = False
        with lock_directory(paths.state_root) as descriptor:
            paths = resolve_runtime_paths(state_lock=descriptor)
            steps = _install_plan(paths, home, upgrade_templates)
            if created_state:
                steps = [
                    InstallStep("create", step.path, step.reason) if step.path == paths.state_root else step
                    for step in steps
                ]
            _initialize_workspace(paths)
            for step in steps:
                _apply_install_step(paths, home, step)
        return InstallReport(steps, trigram)
    except (OSError, RuntimeError, ValueError) as error:
        raise MemKBError("INSTALL_FAILED", f"Installation failed: {error}") from error


def _connection_settings(paths: RuntimePaths) -> dict:
    entry, _ = _install_targets(_home_path())
    command = entry if _correct_link(entry) else _COMMAND_SOURCE
    return {
        "command": str(command),
        "args": ["mcp"],
        "env": {"MEMKB_ROOT": str(paths.state_root), "MEMKB_VAULT": str(paths.vault_root)},
    }


def _quoted(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def print_config() -> str:
    """Render copyable settings for the selected workspace."""
    server = _connection_settings(resolve_runtime_paths())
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


def _codex_server(text: str):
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


def _agy_server(text: str):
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


def _dsh_server(text: str):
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


def _check_host(path: Path, parser, expected: Optional[dict], defaults: dict) -> dict:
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
            isinstance(command, str) and Path(command).is_absolute() and Path(command).resolve() == _COMMAND_SOURCE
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
            if not configured.is_absolute() or not _same_location(configured.resolve(), Path(value)):
                mismatches.append(name)
        except (AttributeError, TypeError, OSError, RuntimeError, ValueError):
            mismatches.append(name)
    if server.get("enabled") is False or server.get("disabled") is True:
        mismatches.append("enabled")
    if mismatches:
        return {**report, "status": "invalid", "fields": mismatches}
    if parser is _dsh_server and server.get("compatibility_only"):
        return {
            **report, "status": "compatibility_only",
            "reason": "mcpServers fields match; native Cordis requires a loader patch array",
        }
    return {**report, "status": "configured"}


def _checked(check, *args):
    try:
        return check(*args)
    except MemKBError as error:
        return {"status": "error", "code": error.code, "message": str(error), **error.details}
    except (OSError, sqlite3.Error, subprocess.SubprocessError, UnicodeError) as error:
        return {"status": "error", "message": str(error)}


def _check_trigram() -> dict:
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute("CREATE VIRTUAL TABLE probe USING fts5(body, tokenize='trigram')")
    return {"status": "ready"}


def _check_preferences(paths: RuntimePaths, state_lock) -> dict:
    result = pref_store.diagnose_database(paths, state_lock)
    preferences = pref_store.read_preferences(paths, state_lock)
    return {
        **result,
        "active_preference_count": len(preferences["preferences"]),
        "pending_candidate_count": preferences["pending_candidate_count"],
        "organizer_hint": preferences["organizer_hint"],
        "view_sync_status": preferences["view_sync_status"],
    }


def _extract_view_filters(view_text: str) -> str:
    match = re.search(r"(?m)^    filters:\s*\n(.*?)(?=^    (?:order|sort|groupBy|limit|columnSize|summaries|name):|\Z)", view_text, re.S)
    return match[1] if match else ""


def _check_base_views(text: str) -> Optional[str]:
    blocks = re.split(r"(?m)^\s+- type: table\s*$", text)[1:]
    views = {}
    for block in blocks:
        match = re.search(r"(?m)^\s+name:\s*(.+?)\s*$", block)
        if match:
            views[match[1].strip("'\"")] = _extract_view_filters(block)
    expected_names = ("待审草稿", "缺元数据待整理", "已废弃归档", "复用模板")
    if len(blocks) != 4 or set(views) != set(expected_names):
        return "expected four views: 待审草稿, 缺元数据待整理, 已废弃归档, 复用模板"
    formal_dirs = tuple(FORMAL_DIRECTORIES.keys())

    def has_all_formal(filters_text: str) -> bool:
        return all(
            re.search(rf"""file\.inFolder\(\s*["']{re.escape(directory)}["']\s*\)""", filters_text)
            for directory in formal_dirs
        )

    if (
        not has_all_formal(views["待审草稿"])
        or not re.search(r"""file\.inFolder\(\s*["']00-inbox["']\s*\)""", views["待审草稿"])
        or not re.search(r"""note\.status\s*==\s*["']draft["']""", views["待审草稿"])
    ):
        return "legacy 待审草稿 filters"
    missing_filters = views["缺元数据待整理"]
    formal_group = re.split(r"""note\.status\s*!=\s*["']deprecated["']""", missing_filters, maxsplit=1)[0]
    after_status = missing_filters[len(formal_group):] if formal_group != missing_filters else ""
    kit_missing_group = re.search(
        r"""(?s)-\s*and:\s*.*?file\.inFolder\(\s*["']50-kits["']\s*\).*?if\(\s*note\.template_files\.isType\("boolean"\)\s*,\s*"boolean"\s*,\s*note\.template_files\s*\)\.isEmpty\(\)""",
        after_status,
    )
    if (
        not has_all_formal(formal_group)
        or "00-inbox" in missing_filters
        or not re.search(r"""note\.status\s*!=\s*["']deprecated["']""", missing_filters)
        or kit_missing_group is None
    ):
        return "legacy 缺元数据待整理 filters"
    if (
        not has_all_formal(views["已废弃归档"])
        or "00-inbox" in views["已废弃归档"]
        or not re.search(r"""note\.status\s*==\s*["']deprecated["']""", views["已废弃归档"])
    ):
        return "legacy 已废弃归档 filters"
    if (
        not re.search(r"""file\.inFolder\(\s*["']50-kits["']\s*\)""", views["复用模板"])
        or "00-inbox" in views["复用模板"]
        or not re.search(r"""note\.status\s*!=\s*["']deprecated["']""", views["复用模板"])
    ):
        return "legacy 复用模板 filters"
    return None


def _check_vault(paths: RuntimePaths) -> dict:
    diagnostics = kb_store.diagnose_vault(paths)
    missing = []
    old = {}
    for name in _VAULT_ASSETS:
        try:
            if not _vault_file_exists(paths.vault_root, name):
                missing.append(name)
                continue
            text = resolve_child_path(paths.vault_root, name).read_text(encoding="utf-8")
        except (MemKBError, OSError, UnicodeError) as error:
            old[name] = str(error)
            continue
        if name == "INDEX.md":
            if re.search(r"\bkb\s+promote\b", text):
                old[name] = "legacy kb promote instructions"
        elif name.endswith(".base"):
            problem = _check_base_views(text)
            if problem is not None:
                old[name] = problem
        else:
            template = parse_frontmatter(text)
            if template.parse_error or template.fields.get("id") != "":
                old[name] = "expected a blank template ID and valid frontmatter"
    git = _checked(lambda: {"status": "ready" if _existing_git(paths.vault_root) else "missing"})
    status = "attention" if missing or old or diagnostics["missing_directories"] or git["status"] != "ready" else "ready"
    return {
        **diagnostics,
        "status": status,
        "missing_assets": missing,
        "old_skeleton": old,
        "git": git,
        "history": "Commit Vault history yourself or explicitly run memkb vault-snapshot.",
    }


def _check_vault_templates(paths: RuntimePaths) -> dict:
    items = []
    has_error = False
    for doc_type in FORMAL_DIRECTORIES.values():
        rel_path = f"{TEMPLATES_DIR}/{doc_type}.md"
        try:
            rel_path, expected = kb_resources.load_template_sections(paths, doc_type)
            items.append({
                "doc_type": doc_type,
                "template_rel_path": rel_path,
                "status": "ready",
                "expected_sections": list(expected),
            })
        except MemKBError as error:
            has_error = True
            items.append({
                "doc_type": doc_type,
                "template_rel_path": rel_path,
                "status": "error",
                "code": error.code,
                "message": str(error),
                **error.details,
            })
    return {
        "status": "attention" if has_error else "ready",
        "templates": items,
    }


def _check_kit_assets(paths: RuntimePaths) -> dict:
    broken_formal_kits = []
    invalid_kit_metadata = []
    pending_draft_kits = []
    unreadable_notes = []
    orphan_scan_incomplete = False
    normal_refs = set()
    historical_refs = set()
    normal_ref_inodes = set()
    normal_dir_inodes = set()
    normal_parent_inodes = set()
    historical_ref_inodes = set()
    historical_dir_inodes = set()
    historical_parent_inodes = set()

    vault_root = paths.vault_root
    assets_real, kits_real, assets_ok = kb_resources.resolve_assets_root(vault_root)

    def _on_walk_error(error: OSError, *, fallback: str) -> None:
        nonlocal orphan_scan_incomplete
        orphan_scan_incomplete = True
        failed = getattr(error, "filename", None) or ""
        try:
            rel_failed = Path(failed).relative_to(vault_root).as_posix() if failed else fallback
        except ValueError:
            rel_failed = fallback
        unreadable_notes.append({
            "rel_path": rel_failed,
            "code": "VAULT_UNAVAILABLE",
            "message": str(error),
        })

    def _record_ref_inodes(asset: dict, *, is_historical: bool) -> None:
        if asset.get("blocked") or not asset.get("exists"):
            return
        resolved = Path(asset["resolved_path"])
        try:
            info = os.stat(resolved)
        except OSError:
            return
        identity = (info.st_dev, info.st_ino)
        if is_historical:
            historical_ref_inodes.add(identity)
            if asset.get("is_dir"):
                historical_dir_inodes.add(identity)
        else:
            normal_ref_inodes.add(identity)
            if asset.get("is_dir"):
                normal_dir_inodes.add(identity)
        parent = resolved.parent
        while parent != parent.parent:
            try:
                pinfo = os.stat(parent)
            except OSError:
                break
            pid = (pinfo.st_dev, pinfo.st_ino)
            if is_historical:
                historical_parent_inodes.add(pid)
            else:
                normal_parent_inodes.add(pid)
            if kits_real is not None and _same_location(parent, kits_real):
                break
            if _same_location(parent, assets_real):
                break
            parent = parent.parent

    for top_dir in KNOWLEDGE_DIRECTORIES:
        top_path = vault_root / top_dir
        if not os.path.lexists(top_path):
            continue
        if top_path.is_symlink():
            orphan_scan_incomplete = True
            unreadable_notes.append({
                "rel_path": top_dir,
                "code": "PATH_BOUNDARY_VIOLATION",
                "message": "Knowledge directory is a symbolic link",
            })
            continue
        if not top_path.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(
            top_path, followlinks=False, onerror=lambda err, fb=top_dir: _on_walk_error(err, fallback=fb),
        ):
            dirnames.sort()
            filenames.sort()
            for dirname in list(dirnames):
                child_dir = Path(dirpath) / dirname
                if child_dir.is_symlink():
                    orphan_scan_incomplete = True
                    unreadable_notes.append({
                        "rel_path": child_dir.relative_to(vault_root).as_posix(),
                        "code": "PATH_BOUNDARY_VIOLATION",
                        "message": "Skipped symbolic link directory",
                    })
                    dirnames.remove(dirname)
            for filename in filenames:
                if not filename.lower().endswith(".md"):
                    continue
                rel_path = (Path(dirpath) / filename).relative_to(vault_root).as_posix()
                try:
                    entry = kb_store.read_note(paths, rel_path)
                except (MemKBError, OSError, UnicodeError) as error:
                    orphan_scan_incomplete = True
                    unreadable_notes.append({
                        "rel_path": rel_path,
                        "code": getattr(error, "code", "VAULT_UNAVAILABLE"),
                        "message": str(error),
                    })
                    continue
                note = entry.note
                if not entry.is_utf8 or note.parse_error:
                    orphan_scan_incomplete = True
                    unreadable_notes.append({
                        "rel_path": rel_path,
                        "code": "YAML_PARSE_ERROR" if note.parse_error else "VAULT_UNAVAILABLE",
                        "message": note.parse_error or "Note is not valid UTF-8",
                    })
                    continue

                is_kit = note.doc_type == "kit" or note.raw_type == "kit" or note.rel_path.startswith("50-kits/")
                if not is_kit:
                    continue

                if "INVALID_TEMPLATE_FILES" in note.anomalies or "INVALID_KIT_METADATA" in note.anomalies:
                    invalid_kit_metadata.append({
                        "rel_path": note.rel_path,
                        "effective_status": note.effective_status,
                        "anomalies": list(note.anomalies),
                        "invalid_fields": list(note.invalid_fields),
                    })
                    if "INVALID_TEMPLATE_FILES" in note.anomalies:
                        orphan_scan_incomplete = True

                inspection = kb_resources.inspect_kit_assets(paths, note.template_files, list_entries=False)
                is_historical = note.effective_status == "deprecated"
                for allowed in inspection["template_files"]:
                    normalized = allowed.rstrip("/")
                    if is_historical:
                        historical_refs.add(normalized)
                    else:
                        normal_refs.add(normalized)
                for asset in inspection["resolved_assets"]:
                    _record_ref_inodes(asset, is_historical=is_historical)

                missing_assets = [
                    asset["relative_path"]
                    for asset in inspection["resolved_assets"]
                    if not asset.get("blocked") and (not asset["exists"] or asset["empty_dir"] is True)
                ]
                if note.effective_status in ("verified", "unmarked_formal"):
                    reasons = []
                    if not note.template_files and "INVALID_TEMPLATE_FILES" not in note.anomalies:
                        reasons.append("missing_template_files")
                    if inspection["blocked_asset_count"] > 0:
                        reasons.append("boundary_violation")
                    if inspection["has_symlink_outside"]:
                        reasons.append("symlink_outside_assets")
                    if inspection["has_type_mismatch"]:
                        reasons.append("type_mismatch")
                    for asset in inspection["resolved_assets"]:
                        if asset.get("blocked"):
                            continue
                        if not asset["exists"] and "asset_missing" not in reasons:
                            reasons.append("asset_missing")
                        elif asset["empty_dir"] is True and "empty_dir" not in reasons:
                            reasons.append("empty_dir")
                    if reasons:
                        broken_formal_kits.append({
                            "rel_path": note.rel_path,
                            "effective_status": note.effective_status,
                            "reasons": reasons,
                            "blocked_asset_count": inspection["blocked_asset_count"],
                            "missing_assets": missing_assets,
                        })
                elif note.effective_status == "draft":
                    if (
                        not note.template_files
                        or inspection["has_missing_or_empty"]
                        or inspection["has_type_mismatch"]
                        or inspection["blocked_asset_count"] > 0
                    ):
                        pending_draft_kits.append({
                            "rel_path": note.rel_path,
                            "effective_status": "draft",
                            "severity": "info",
                            "blocked_asset_count": inspection["blocked_asset_count"],
                            "missing_assets": missing_assets,
                        })

    historical_only_assets = []
    orphan_assets = []
    all_refs = normal_refs | historical_refs

    def _under_any(rel_item: str, refs: set) -> bool:
        return any(rel_item.startswith(f"{ref}/") for ref in refs)

    def _is_parent_of_any(rel_item: str, refs: set) -> bool:
        return any(ref.startswith(f"{rel_item}/") for ref in refs)

    def _lstat_id(path: Path) -> Optional[tuple]:
        try:
            info = path.lstat()
            return (info.st_dev, info.st_ino)
        except OSError:
            return None

    kits_candidate = vault_root / KIT_ASSETS_DIR
    mixed_historical_dirs = set()
    if not assets_ok:
        orphan_scan_incomplete = True
    elif os.path.lexists(kits_candidate):
        if kits_real is None:
            orphan_scan_incomplete = True
        elif kits_candidate.is_symlink():
            orphan_scan_incomplete = True
        elif kits_real.is_dir():
            for dirpath, dirnames, filenames in os.walk(
                kits_real, followlinks=False, onerror=lambda err: _on_walk_error(err, fallback=KIT_ASSETS_DIR),
            ):
                dirnames.sort()
                filenames.sort()
                dirpath_obj = Path(dirpath)
                rel_dir_base = dirpath_obj.relative_to(kits_real)
                in_mixed_historical = dirpath_obj in mixed_historical_dirs
                for dirname in list(dirnames):
                    full_dir = dirpath_obj / dirname
                    rel_item = f"{KIT_ASSETS_DIR}/{(rel_dir_base / dirname).as_posix()}"
                    item_id = _lstat_id(full_dir)
                    has_normal_child = (
                        _is_parent_of_any(rel_item, normal_refs)
                        or (item_id is not None and item_id in normal_parent_inodes)
                    )
                    is_hist_dir = (
                        rel_item in historical_refs
                        or (item_id is not None and item_id in historical_dir_inodes)
                    )
                    if full_dir.is_symlink():
                        if (
                            rel_item in normal_refs
                            or _under_any(rel_item, normal_refs)
                            or has_normal_child
                        ):
                            pass
                        elif rel_item in historical_refs:
                            historical_only_assets.append(rel_item)
                        elif (
                            _under_any(rel_item, historical_refs)
                            or in_mixed_historical
                            or _is_parent_of_any(rel_item, historical_refs)
                            or (item_id is not None and item_id in historical_parent_inodes)
                        ):
                            pass
                        else:
                            orphan_assets.append(rel_item)
                        dirnames.remove(dirname)
                        continue
                    if (
                        rel_item in normal_refs
                        or _under_any(rel_item, normal_refs)
                        or (item_id is not None and item_id in normal_dir_inodes)
                    ):
                        dirnames.remove(dirname)
                        continue
                    if has_normal_child:
                        if is_hist_dir or in_mixed_historical:
                            mixed_historical_dirs.add(full_dir)
                        continue
                    if is_hist_dir:
                        historical_only_assets.append(rel_item)
                        dirnames.remove(dirname)
                        continue
                    if _under_any(rel_item, historical_refs) or in_mixed_historical:
                        dirnames.remove(dirname)
                        continue
                    if (
                        _is_parent_of_any(rel_item, all_refs)
                        or (item_id is not None and item_id in historical_parent_inodes)
                    ):
                        continue
                    try:
                        non_ignored = [
                            name for name in os.listdir(full_dir)
                            if name not in kb_resources.IGNORED_ASSET_ENTRIES
                        ]
                    except OSError:
                        orphan_scan_incomplete = True
                        dirnames.remove(dirname)
                        continue
                    if not non_ignored:
                        orphan_assets.append(rel_item)
                        dirnames.remove(dirname)
                for filename in filenames:
                    if filename in kb_resources.IGNORED_ASSET_ENTRIES:
                        continue
                    full_file = dirpath_obj / filename
                    rel_item = f"{KIT_ASSETS_DIR}/{(rel_dir_base / filename).as_posix()}"
                    item_id = _lstat_id(full_file)
                    if (
                        rel_item in normal_refs
                        or _under_any(rel_item, normal_refs)
                        or (item_id is not None and item_id in normal_ref_inodes)
                    ):
                        continue
                    if (
                        rel_item in historical_refs
                        or (item_id is not None and item_id in historical_ref_inodes)
                    ):
                        historical_only_assets.append(rel_item)
                        continue
                    if _under_any(rel_item, historical_refs) or in_mixed_historical:
                        continue
                    orphan_assets.append(rel_item)

    historical_only_assets.sort()
    orphan_assets.sort()
    has_attention = bool(
        broken_formal_kits
        or invalid_kit_metadata
        or orphan_assets
        or unreadable_notes
        or orphan_scan_incomplete
    )
    result = {
        "status": "attention" if has_attention else "ready",
        "broken_formal_kits": broken_formal_kits,
        "invalid_kit_metadata": invalid_kit_metadata,
        "pending_draft_kits": pending_draft_kits,
        "historical_only_assets": historical_only_assets,
        "orphan_assets": orphan_assets,
        "orphan_scan_incomplete": orphan_scan_incomplete,
        "unreadable_notes": unreadable_notes,
    }
    if orphan_scan_incomplete:
        result["warning"] = (
            "Orphan asset scan is incomplete because one or more notes could not be parsed; "
            "verify manually before removing any asset."
        )
    return result


def _check_entry(entry: Path) -> dict:
    if _correct_link(entry) and os.access(entry, os.X_OK):
        status = "ready"
    elif entry.is_symlink() and not entry.exists():
        status = "broken"
    else:
        status = "invalid" if entry.exists() or entry.is_symlink() else "missing"
    return {"path": str(entry), "status": status}


def _check_skill(skill: Path) -> dict:
    contents = _regular_contents(skill)
    if contents is None:
        status = "missing"
    elif contents == _SKILL_SOURCE.read_bytes():
        status = "ready"
    else:
        status = "modified"
    return {"path": str(skill), "status": status}


def _check_workspace_databases(paths):
    with db.state_access(paths.state_root, shared=True) as descriptor:
        return {
            "preferences": _checked(_check_preferences, paths, descriptor),
            "draft_state": _checked(kb_draft.diagnose_database, paths, descriptor),
            "kb_index": kb_store.diagnose_index(paths, state_lock=descriptor),
        }


def doctor(*, dsh_config=None) -> dict:
    """Report local and host state without creating files or refreshing derived data."""
    entry, skill = _install_targets(_home_path())
    report = {
        "python": {"version": sys.version.split()[0], "status": "ready" if sys.version_info >= (3, 9) else "error"},
        "sqlite": {"version": sqlite3.sqlite_version, "trigram": _checked(_check_trigram)},
        "command": _checked(_check_entry, entry),
        "skill": _checked(_check_skill, skill),
    }
    paths = _checked(resolve_runtime_paths)
    expected = None
    defaults = {}
    if isinstance(paths, RuntimePaths):
        expected = _connection_settings(paths)
        default_root = _home_path() / ".memkb"
        if _same_location(paths.state_root, default_root):
            default_vault = Path(paths.config.vault_path) if paths.config else _home_path() / "Documents/AgentKB"
            defaults = {"MEMKB_ROOT": str(default_root), "MEMKB_VAULT": str(default_vault)}
        report["workspace"] = {
            "status": "initialized" if paths.config else "missing",
            "state_root": str(paths.state_root),
            "state_source": "MEMKB_ROOT" if os.environ.get("MEMKB_ROOT") else "default",
            "vault_root": str(paths.vault_root),
            "vault_source": "MEMKB_VAULT" if os.environ.get("MEMKB_VAULT") else (
                "config.json" if paths.config else "default"
            ),
            "config": {
                "schema_version": paths.config.schema_version, "vault_id": paths.config.vault_id,
                "template_version": paths.config.template_version,
            } if paths.config else None,
        }
        report["vault"] = _checked(_check_vault, paths)
        report["vault_templates"] = _checked(_check_vault_templates, paths)
        report["kit_assets"] = _checked(_check_kit_assets, paths)
        report["databases"] = _checked(_check_workspace_databases, paths)
    else:
        report["workspace"] = paths
    parsers = {"codex": _codex_server, "agy": _agy_server, "dsh": _dsh_server}
    report["hosts"] = {
        name: _check_host(path, parsers[name], expected, defaults)
        for name, path in _host_paths(dsh_config=dsh_config).items()
    }
    return report


def bound_workspace(*, restoring=False):
    paths = resolve_runtime_paths(allow_restore=restoring)
    if paths.config is None:
        raise MemKBError("CONFIG_CONFLICT", "Initialize the workspace before backing up or restoring it")
    return paths


def vault_snapshot():
    """Stage and commit the current Vault in its own local Git repository."""
    paths = bound_workspace()
    try:
        with db.state_access(paths.state_root):
            if not paths.vault_root.is_dir():
                raise MemKBError("VAULT_UNAVAILABLE", f"Vault is unavailable: {paths.vault_root}")
            if not _existing_git(paths.vault_root):
                raise MemKBError("CONFIG_CONFLICT", "Initialize the Vault Git repository first")
            env = {
                key: value for key, value in os.environ.items()
                if not key.startswith("GIT_") or key.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_"))
            }
            command = [
                "git", "-C", str(paths.vault_root), "-c", "core.hooksPath=/dev/null",
                "-c", "core.fsmonitor=false", "-c", "commit.gpgSign=false",
            ]

            def git(*arguments, check=True):
                return subprocess.run(
                    [*command, *arguments], env=env, check=check, capture_output=True, text=True,
                )

            git("add", "-A", "--", ".")
            different = git("diff", "--cached", "--quiet", "--exit-code", check=False)
            if different.returncode == 1:
                git("commit", "-m", "Snapshot memKB Vault")
            elif different.returncode != 0:
                raise MemKBError("GIT_SNAPSHOT_FAILED", different.stderr.strip())
            return {"committed": different.returncode == 1, "commit": git("rev-parse", "HEAD").stdout.strip()}
    except subprocess.CalledProcessError as error:
        raise MemKBError("GIT_SNAPSHOT_FAILED", error.stderr.strip() or str(error)) from error
    except OSError as error:
        raise MemKBError("GIT_SNAPSHOT_FAILED", str(error)) from error
