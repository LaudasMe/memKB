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

from . import db, kb_draft, kb_store, pref_store
from .kb_parser import (
    ASSETS_ROOT,
    FORMAL_DIRECTORIES,
    KIT_ASSETS_DIR,
    KNOWLEDGE_DIRECTORIES,
    TEMPLATES_DIR,
    parse_frontmatter,
)
from .runtime import (
    RESTORE_MARKER,
    TEMPLATE_VERSION,
    MemKBError,
    RuntimePaths,
    WorkspaceConfig,
    atomic_create_text,
    atomic_replace_text,
    check_directory,
    existing_path_mode,
    lock_directory,
    paths_overlap,
    publish_workspace_config,
    resolve_child_path,
    resolve_runtime_paths,
    verify_directory_lock,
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
    for config in _protected_host_paths():
        if any(_overlap(root, config) for root in (paths.state_root, paths.vault_root)):
            raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Workspace overlaps host configuration: {config}")
    vault = paths.vault_root
    check_directory(vault)
    for directory in _VAULT_DIRS:
        _check_vault_directory(vault / directory)
    for name in (".gitignore", *_VAULT_MARKERS, *_VAULT_ASSETS):
        _vault_file_exists(vault, name)
    _existing_git(vault)


def _check_vault_directory(path: Path) -> None:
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
        _check_vault_directory(path)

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


def _protected_host_paths():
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
        _check_vault_directory(root)


@contextmanager
def _install_directory(root: Path, target: Path):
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
        if any(_overlap(config, path) for config in _protected_host_paths()):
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
        with _install_directory(home, step.path.parent) as parent:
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
        with _install_directory(root, step.path.parent):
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
    with _install_directory(root, path.parent) as parent:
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


_DRAFT_COLUMNS = """SELECT name, type, "notnull", pk FROM pragma_table_info('draft_idempotency')"""


def _check_database(paths: RuntimePaths, name: str, tables: tuple, state_lock) -> dict:
    queries = [
        ("PRAGMA quick_check", ()),
        ("PRAGMA foreign_key_check", ()),
        ("SELECT name FROM sqlite_master WHERE type = 'table'", ()),
    ]
    if name == kb_draft.DRAFT_DATABASE:
        queries.append((_DRAFT_COLUMNS, ()))
    rows = db.read_snapshot(paths.state_root, name, queries, state_lock=state_lock) if state_lock is not None else None
    if rows is None:
        return {"status": "missing", "reason": "created on first use"}
    integrity, foreign_keys, existing_tables, *columns = rows
    if (
        integrity != [{"quick_check": "ok"}] or foreign_keys
        or not set(tables).issubset(row["name"] for row in existing_tables)
    ):
        raise sqlite3.DatabaseError(f"Database integrity or schema check failed: {name}")
    if columns:
        with closing(sqlite3.connect(":memory:")) as schema:
            schema.execute(kb_draft._SCHEMA)
            expected = set(schema.execute(_DRAFT_COLUMNS))
        if not expected.issubset(tuple(row.values()) for row in columns[0]):
            raise sqlite3.DatabaseError(f"Database schema check failed: {name}")
    return {"status": "ready"}


def _check_preferences(paths: RuntimePaths, state_lock) -> dict:
    result = _check_database(
        paths, pref_store.DATABASE,
        ("shared_preferences", "preference_candidates", "preference_statement_history",
         "idempotency_keys", "view_sync_meta"), state_lock,
    )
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
            rel_path, expected = kb_draft.load_template_sections(paths, doc_type)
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
    assets_real, kits_real, assets_ok = kb_store._resolve_assets_root(vault_root)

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

                inspection = kb_store.inspect_kit_assets(paths, note.template_files, list_entries=False)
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
                            if name not in kb_store._IGNORED_ASSET_ENTRIES
                        ]
                    except OSError:
                        orphan_scan_incomplete = True
                        dirnames.remove(dirname)
                        continue
                    if not non_ignored:
                        orphan_assets.append(rel_item)
                        dirnames.remove(dirname)
                for filename in filenames:
                    if filename in kb_store._IGNORED_ASSET_ENTRIES:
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
            "draft_state": _checked(_check_database, paths, kb_draft.DRAFT_DATABASE, ("draft_idempotency",), descriptor),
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


_MANIFEST = "manifest.json"
_DATABASES = (pref_store.DATABASE, kb_draft.DRAFT_DATABASE)
_RESTORE_WARNING = "Restoring an older snapshot may roll back recent revocations and request receipts."
_PURGE_BACKUP_WARNING = "Existing backups may still contain this preference and its related data."
_PURGE_STEPS = ("view", "vacuum", "wal")
_STALE_VIEW_TEMPORARY = re.compile(r"\.USER\.md\.[0-9]+\.[0-9a-f]{32}\.tmp")


def _sync_directory(path):
    # Flush renames and removals independently of the SQLite file data.
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_file(path):
    with path.open("rb") as stream:
        os.fsync(stream.fileno())


def _sync_restore_view(paths):
    _fsync_file(paths.state_root / pref_store.VIEW_PATH)
    _fsync_file(paths.state_root / pref_store.DATABASE)
    wal = paths.state_root / (pref_store.DATABASE + "-wal")
    if wal.exists():
        _fsync_file(wal)
    _sync_directory(paths.state_root / "views")
    _sync_directory(paths.state_root)


def _absolute_backup_path(location):
    try:
        return Path(location).expanduser().absolute()
    except RuntimeError as error:
        raise MemKBError("INVALID_ARGUMENT", f"Cannot expand backup path: {location}") from error


def _backup_path(paths, location):
    path = _absolute_backup_path(location)
    try:
        physical = path.resolve()
    except (OSError, RuntimeError) as error:
        raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Cannot resolve backup path: {path}") from error
    if path.is_symlink() or any(
        paths_overlap(candidate, protected)
        for candidate in (path, physical)
        for protected in (paths.vault_root, *_protected_host_paths())
    ):
        raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Unsafe backup path: {path}")
    if paths_overlap(physical, paths.state_root):
        # Only the dedicated directory may hold ordinary backup packages.
        backups = paths.state_root / "backups"
        if backups.resolve() != backups:
            raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a real backup directory: {backups}")
        if physical != backups:
            resolve_child_path(backups, physical)
    return physical


@contextmanager
def _private_reader(directory_fd, name):
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Symbolic link is not a package file: {name}") from error
        raise
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a private regular file: {name}")
        yield stream


@contextmanager
def _directory_fd(path):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        try:
            descriptor = os.open(path.anchor, flags)
            stack.callback(os.close, descriptor)
            for part in path.parts[1:]:
                descriptor = os.open(part, flags, dir_fd=descriptor)
                stack.callback(os.close, descriptor)
        except OSError as error:
            if error.errno in (errno.ELOOP, errno.ENOTDIR):
                raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a real package directory: {path}") from error
            raise
        verify_directory_lock(path, descriptor)
        yield descriptor


@contextmanager
def _private_writer(directory_fd, name):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(os.open(name, flags, 0o600, dir_fd=directory_fd), "wb") as stream:
        yield stream
        stream.flush()
        os.fsync(stream.fileno())


def _package_data(directory_fd, name):
    with _private_reader(directory_fd, name) as stream:
        raw = stream.read(64 * 1024 + 1)
    if len(raw) > 64 * 1024:
        raise ValueError(f"Package metadata is too large: {name}")
    return raw


def _transfer(directory_fd, name, destination_fd=None, *, destination_name=None):
    digest = sha256()
    with _private_reader(directory_fd, name) as source, ExitStack() as stack:
        before = os.fstat(source.fileno())
        target = None if destination_fd is None else stack.enter_context(
            _private_writer(destination_fd, destination_name or name)
        )
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
            if target is not None:
                target.write(chunk)
        after = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if (
            not os.path.samestat(before, after)
            or (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
        ):
            raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Package file changed while reading: {name}")
    return digest.hexdigest()


def _initialize_draft(connection):
    connection.execute(kb_draft._SCHEMA)


class _InvalidSnapshot(sqlite3.DatabaseError):
    pass


class _UninitializedDraft(_InvalidSnapshot):
    pass


def _check_preference_value_types(connection):
    for table in ("shared_preferences", "preference_statement_history", "preference_candidates",
                  "idempotency_keys", "view_sync_meta", *sorted(pref_store._PURGE_TABLES)):
        checks = []
        for column, kind in connection.execute(
            "SELECT name, lower(type) FROM pragma_table_info(?) WHERE upper(type) IN ('INTEGER', 'TEXT')", (table,)
        ):
            quoted = '"' + column.replace('"', '""') + '"'
            checks.append(f"typeof({quoted}) NOT IN ('null', '{kind}')")
        if checks and connection.execute(f"SELECT 1 FROM {table} WHERE {' OR '.join(checks)} LIMIT 1").fetchone():
            raise _InvalidSnapshot(f"Invalid value type in preference table {table}")
    for (receipt,) in connection.execute("SELECT response_json FROM idempotency_keys"):
        if not isinstance(json.loads(receipt), dict):
            raise ValueError("Invalid preference request receipt")


def _validate_packaged_database(path):
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)) as connection:
        connection.execute("PRAGMA trusted_schema=OFF")
        if connection.execute("PRAGMA foreign_key_check").fetchone():
            raise _InvalidSnapshot(f"Foreign key check failed for {path.name}")
        if path.name == pref_store.DATABASE:
            try:
                pref_store.validate_database(connection)
            except sqlite3.DatabaseError as error:
                if type(error) is not sqlite3.DatabaseError:
                    raise
                raise _InvalidSnapshot(str(error)) from error
            connection.row_factory = sqlite3.Row
            view = connection.execute(
                "SELECT last_commit_seq, last_rendered_seq FROM view_sync_meta WHERE view_name = ?",
                (pref_store.VIEW_NAME,),
            ).fetchone()
            if any(type(sequence) is not int or sequence < 0 for sequence in view):
                raise _InvalidSnapshot("Invalid preference view sequence")
            try:
                _check_preference_value_types(connection)
                pref_store.view_snapshot(connection)
                for row in connection.execute(
                    "SELECT created_at FROM preference_candidates WHERE status = 'PENDING'"
                ):
                    pref_store._parse_timestamp(row[0])
            except (AttributeError, TypeError, ValueError, RecursionError) as error:
                raise _InvalidSnapshot("Preference snapshot cannot produce a valid view or request receipt") from error
            return max(view)
        if not connection.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
            raise _UninitializedDraft("Draft store exists without an initialized schema")
        with closing(sqlite3.connect(":memory:")) as schema:
            _initialize_draft(schema)
            expected = schema.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall()
        if (
            connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]
            or connection.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall() != expected
        ):
            raise _InvalidSnapshot("Draft database integrity or schema check failed")
        for row in connection.execute(
            "SELECT request_id, payload_hash, note_id, initial_rel_path, write_state, indexed,"
            " response_json, created_at, updated_at FROM draft_idempotency"
        ):
            request, digest, note_id, rel_path, state, indexed, response, created, updated = row
            try:
                if (
                    any(not isinstance(value, str) for value in
                        (request, digest, note_id, rel_path, state, response, created, updated))
                    or type(indexed) is not int or indexed not in (0, 1)
                    or not isinstance(json.loads(response), dict)
                ):
                    raise ValueError("invalid value in draft request")
            except (TypeError, ValueError, RecursionError) as error:
                raise _InvalidSnapshot(f"Invalid draft request row: {request!r}") from error
        return None


def _bound_workspace(*, restoring=False):
    paths = resolve_runtime_paths(allow_restore=restoring)
    if paths.config is None:
        raise MemKBError("CONFIG_CONFLICT", "Initialize the workspace before backing up or restoring it")
    return paths


@contextmanager
def _backup_destination(directory):
    """Stage an entire package beside its destination and publish one directory entry."""
    with _install_directory(Path(directory.anchor), directory.parent) as parent:
        verify_directory_lock(directory.parent, parent)
        try:
            existing = os.open(
                directory.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent,
            )
        except FileNotFoundError:
            pass
        except OSError as error:
            if error.errno in (errno.ENOTDIR, errno.ELOOP):
                raise MemKBError("BACKUP_CONFLICT", f"Backup destination is not a real directory: {directory}") from error
            raise
        else:
            try:
                if os.listdir(existing):
                    raise MemKBError("BACKUP_CONFLICT", f"Backup destination is not empty: {directory}")
            finally:
                os.close(existing)
        name = f".memkb-backup-{uuid4().hex}"
        os.mkdir(name, 0o700, dir_fd=parent)
        stage = directory.parent / name
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        descriptor = os.open(name, flags, dir_fd=parent)
        try:
            yield descriptor
            os.fsync(descriptor)
            verify_directory_lock(directory.parent, parent)
            verify_directory_lock(stage, descriptor)
            try:
                os.rename(name, directory.name, src_dir_fd=parent, dst_dir_fd=parent)
            except OSError as error:
                if error.errno in (errno.EEXIST, errno.ENOTEMPTY, errno.ENOTDIR, errno.EISDIR):
                    raise MemKBError("BACKUP_CONFLICT", f"Backup destination changed: {directory}") from error
                raise
            os.fsync(parent)
        finally:
            try:
                if stage.exists() and os.path.samestat(stage.lstat(), os.fstat(descriptor)):
                    shutil.rmtree(stage)
            finally:
                os.close(descriptor)


def _preserve_database_files(root, name, output_fd, *, prefix):
    originals = {}
    with _directory_fd(root) as source:
        for suffix, info in db._database_files(root, name).items():
            if info is None:
                continue
            filename = f"{prefix}-{name}{suffix}"
            digest = _transfer(source, name + suffix, output_fd, destination_name=filename)
            if digest != _transfer(output_fd, filename):
                raise OSError(f"Rescue copy failed checksum verification: {filename}")
            originals[filename] = digest
    if f"{prefix}-{name}" not in originals:
        raise OSError(f"Database disappeared before it could be preserved: {name}")
    return originals


def _database_damage(error):
    # Python 3.9 does not expose sqlite_errorcode. Only known SQLite corruption
    # diagnostics qualify, never ordinary permission, I/O or busy failures.
    code = getattr(error, "sqlite_errorcode", 0) & 0xFF
    return (
        isinstance(error, _InvalidSnapshot)
        or code in (11, 26)  # SQLITE_CORRUPT, SQLITE_NOTADB
        or str(error) in ("database disk image is malformed", "file is not a database")
        or str(error).startswith(("malformed database schema", "Could not decode to UTF-8 column"))
    )


def _read_surviving_view_sequence(snapshot):
    try:
        with closing(sqlite3.connect(f"{snapshot.as_uri()}?mode=ro&immutable=1", uri=True)) as connection:
            connection.execute("PRAGMA trusted_schema=OFF")
            row = connection.execute(pref_store._VIEW_META_SQL, (pref_store.VIEW_NAME,)).fetchone()
    except sqlite3.DatabaseError:
        return None
    if row is not None and all(type(value) is int and value >= 0 for value in row[:2]):
        return max(row[:2])
    return None


def _export_database(root, work, work_fd, output_fd, name, initialize, *, rescue):
    snapshot = work / name
    try:
        # A damaged header is an independent corruption signal. SQLite can
        # otherwise report READONLY_RECOVERY first when old journals exist.
        with _directory_fd(root) as source_fd:
            try:
                with _private_reader(source_fd, name) as stream:
                    header = stream.read(16)
            except FileNotFoundError:
                header = b""
            if header and header != b"SQLite format 3\x00":
                raise _InvalidSnapshot(f"Invalid SQLite header in {name}")
        present = db.online_backup(root, name, snapshot, initialize)
        try:
            sequence = _validate_packaged_database(snapshot)
        except _UninitializedDraft:
            with closing(sqlite3.connect(snapshot)) as connection:
                initialize(connection)
            sequence = _validate_packaged_database(snapshot)
            status = "uninitialized"
        else:
            status = "snapshot" if present else "missing"
    except sqlite3.DatabaseError as error:
        if not rescue or not _database_damage(error):
            raise
        originals = _preserve_database_files(root, name, output_fd, prefix="damaged")
        sequence = _read_surviving_view_sequence(snapshot) if name == pref_store.DATABASE else None
        return {
            "source_present": True, "status": "damaged", "preserved_files": originals, "reason": str(error),
        }, sequence
    digest = _transfer(work_fd, name, output_fd)
    entry = {"sha256": digest, "source_present": present, "status": status}
    if rescue and status == "uninitialized":
        entry["preserved_files"] = _preserve_database_files(root, name, output_fd, prefix="uninitialized")
    return entry, sequence


def _write_backup(paths, directory, *, rescue=False):
    """Export both stores before atomically publishing the package."""
    manifest = {"version": 1, "vault_id": paths.config.vault_id, "databases": {}}
    sequence = None
    with _backup_destination(directory) as output:
        with tempfile.TemporaryDirectory(prefix=".backup-work-", dir=paths.state_root) as work:
            with _directory_fd(Path(work)) as work_fd:
                for name, initialize in zip(_DATABASES, (pref_store.initialize_schema, _initialize_draft)):
                    entry, view_sequence = _export_database(
                        paths.state_root, Path(work), work_fd, output, name, initialize, rescue=rescue,
                    )
                    manifest["databases"][name] = entry
                    if name == pref_store.DATABASE:
                        sequence = view_sequence
        manifest["restorable"] = all(entry["status"] != "damaged" for entry in manifest["databases"].values())
        with _private_writer(output, _MANIFEST) as stream:
            stream.write((json.dumps(manifest, indent=2) + "\n").encode())
    return {"manifest": str(directory / _MANIFEST), **manifest}, sequence


def backup(*, out):
    paths = _bound_workspace()
    try:
        with kb_draft._draft_lock(paths), lock_directory(paths.state_root) as descriptor:
            paths = resolve_runtime_paths(state_lock=descriptor)
            package, _ = _write_backup(paths, _backup_path(paths, out))
            return package
    except (OSError, sqlite3.Error) as error:
        raise MemKBError("BACKUP_FAILED", f"Backup failed: {error}") from error


def _manifest_data(raw, vault_id):
    try:
        manifest = json.loads(raw)
        if (
            not isinstance(manifest, dict)
            or type(manifest.get("version")) is not int or manifest["version"] != 1
            or manifest.get("vault_id") != vault_id
            or not isinstance(manifest.get("databases"), dict)
            or set(manifest["databases"]) != set(_DATABASES)
        ):
            raise ValueError("Unsupported manifest or backup belongs to a different workspace")
        if manifest.get("restorable") is False:
            raise ValueError("This rescue package includes damaged originals and is not a restore source")
        for entry in manifest["databases"].values():
            if (
                not isinstance(entry, dict)
                or entry.get("status", "snapshot") not in ("snapshot", "missing", "uninitialized")
                or type(entry.get("source_present")) is not bool
                or not isinstance(entry.get("sha256"), str)
                or not re.fullmatch("[0-9a-f]{64}", entry["sha256"])
            ):
                raise ValueError("Invalid database checksum or source state")
    except (ValueError, RecursionError) as error:
        raise MemKBError("INVALID_BACKUP", f"Invalid backup manifest: {error}") from error
    return manifest, sha256(raw).hexdigest()


def _read_manifest(source_fd, name):
    try:
        return _package_data(source_fd, name)
    except (FileNotFoundError, ValueError) as error:
        raise MemKBError("INVALID_BACKUP", f"Cannot read backup manifest {name}: {error}") from error


def _verify_restore_files(directory, directory_fd, manifest, *, copy_to=None):
    try:
        view_sequence = None
        with ExitStack() as stack:
            copy_fd = None if copy_to is None else stack.enter_context(_directory_fd(copy_to))
            for name in _DATABASES:
                if _transfer(directory_fd, name, copy_fd) != manifest["databases"][name]["sha256"]:
                    raise MemKBError("INVALID_BACKUP", f"Checksum does not match for {name}")
                verify_directory_lock(copy_to or directory, copy_fd if copy_to is not None else directory_fd)
                sequence = _validate_packaged_database((copy_to or directory) / name)
                if sequence is not None:
                    view_sequence = sequence
        return view_sequence
    except (FileNotFoundError, sqlite3.Error) as error:
        raise MemKBError("INVALID_BACKUP", f"Invalid database snapshot: {error}") from error


def _begin_restore(paths, source, requested):
    root = paths.state_root
    _check_vault_directory(root / Path(pref_store.VIEW_PATH).parent)
    disk_sequence = pref_store._view_sequence(paths) or 0
    staging = Path(tempfile.mkdtemp(prefix=".restore-data-", dir=root))
    try:
        with _directory_fd(source.parent) as source_fd, _directory_fd(staging) as staging_fd:
            raw = _read_manifest(source_fd, source.name)
            manifest, identity = _manifest_data(raw, paths.config.vault_id)
            backup_seq = _verify_restore_files(source.parent, source_fd, manifest, copy_to=staging)
            with _private_writer(staging_fd, _MANIFEST) as stream:
                stream.write(raw)
            os.fsync(staging_fd)
        backups = _backup_path(paths, root / "backups")
        current, current_seq = _write_backup(paths, backups / f"before-restore-{uuid4().hex}", rescue=True)
        sequence = max(backup_seq, current_seq or 0, disk_sequence) + 1
        if sequence >= 2**63 - 1:
            raise MemKBError("RESTORE_FAILED", "Preference view sequence has no space for the next preference write")
        state = {
            "identity": identity, "source": str(requested), "directory": staging.name, "sequence": sequence,
            "previous_backup": current["manifest"], "pre_backup_databases": current["databases"],
        }
        # The exclusive state lock guarantees a single publisher. A rename
        # creates the marker with link count one even if killed immediately.
        atomic_replace_text(root, RESTORE_MARKER, json.dumps(state) + "\n")
        return state, staging
    except BaseException:
        if not (root / RESTORE_MARKER).exists():
            shutil.rmtree(staging)
        raise


def _restore_state(root_fd):
    try:
        state = json.loads(_package_data(root_fd, RESTORE_MARKER))
        if (
            not isinstance(state, dict)
            or not isinstance(state.get("directory"), str)
            or not re.fullmatch(r"\.restore-data-[A-Za-z0-9_]+", state["directory"])
            or not isinstance(state.get("identity"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", state["identity"])
            or not isinstance(state.get("source"), str)
            or not Path(state["source"]).is_absolute()
            or type(state.get("sequence")) is not int or not 1 <= state["sequence"] < 2**63 - 1
            or not isinstance(state.get("previous_backup"), str)
            or not isinstance(state.get("pre_backup_databases"), dict)
        ):
            raise ValueError("Invalid recovery marker")
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError) as error:
        raise MemKBError("RESTORE_FAILED", f"Cannot read recovery marker: {error}") from error
    return state


def _resume_restore(paths, state, source, requested):
    try:
        with _directory_fd(source.parent) as source_fd:
            raw = _package_data(source_fd, source.name)
    except FileNotFoundError:
        if str(requested) != state["source"]:
            raise MemKBError("RESTORE_IN_PROGRESS", "Retry the incomplete restore using its original manifest path")
    except ValueError as error:
        raise MemKBError("RESTORE_IN_PROGRESS", "The selected manifest differs from the ongoing restore") from error
    else:
        if sha256(raw).hexdigest() != state["identity"]:
            raise MemKBError("RESTORE_IN_PROGRESS", "The selected manifest differs from the ongoing restore")
    staging = resolve_child_path(paths.state_root, state["directory"])
    if staging != paths.state_root / state["directory"]:
        raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a real recovery staging directory: {staging}")
    with _directory_fd(staging) as staging_fd:
        manifest, identity = _manifest_data(_read_manifest(staging_fd, _MANIFEST), paths.config.vault_id)
        if identity != state["identity"]:
            raise MemKBError("RESTORE_FAILED", "Private recovery manifest checksum differs from the marker")
        _verify_restore_files(staging, staging_fd, manifest)
    return staging


def _replace_live_database(root, staging, name):
    # WAL and rollback journals from the previous inode must never be used
    # with the snapshot. The recovery marker remains visible across every step.
    files = db._database_files(root, name)
    with _directory_fd(root) as root_fd, _directory_fd(staging) as staging_fd:
        temporary = f".publish-{uuid4().hex}"
        try:
            _transfer(staging_fd, name, staging_fd, destination_name=temporary)
            verify_directory_lock(root, root_fd)
            for suffix, info in files.items():
                if suffix and info is not None:
                    os.unlink(name + suffix, dir_fd=root_fd)
            os.replace(temporary, name, src_dir_fd=staging_fd, dst_dir_fd=root_fd)
            os.fsync(root_fd)
        finally:
            try:
                os.unlink(temporary, dir_fd=staging_fd)
            except FileNotFoundError:
                pass


def _publish_restored_view(paths, sequence, descriptor):
    with db.write_connection(
        paths.state_root, pref_store.DATABASE, create=False, state_lock=descriptor, allow_restore=True,
    ) as connection:
        with db.write_transaction(connection):
            connection.execute(
                "UPDATE view_sync_meta SET last_commit_seq = ?, last_rendered_seq = 0, last_error = NULL "
                "WHERE view_name = ?",
                (sequence, pref_store.VIEW_NAME),
            )
            snapshot = pref_store.view_snapshot(connection)
    warning = pref_store.refresh_view(paths, snapshot, state_lock=descriptor, restoring=True)
    if warning is not None:
        raise MemKBError("RESTORE_FAILED", warning)
    _sync_restore_view(paths)


def restore(*, source, confirm):
    if confirm is not True:
        raise MemKBError("CONFIRMATION_REQUIRED", f"{_RESTORE_WARNING} Rerun with --confirm to continue.")
    paths = _bound_workspace(restoring=True)
    root = paths.state_root
    try:
        with kb_draft._draft_lock(paths, allow_restore=True), lock_directory(root) as descriptor:
            paths = resolve_runtime_paths(state_lock=descriptor, allow_restore=True)
            requested = _absolute_backup_path(source)
            source_path = _backup_path(paths, requested)
            state = _restore_state(descriptor)
            if state is None:
                state, staging = _begin_restore(paths, source_path, requested)
            else:
                staging = _resume_restore(paths, state, source_path, requested)
            # Also sync on retry if the first process exited just after publishing the marker.
            os.fsync(descriptor)
            for name in _DATABASES:
                verify_directory_lock(root, descriptor)
                _replace_live_database(root, staging, name)
            _publish_restored_view(paths, state["sequence"], descriptor)
            os.unlink(RESTORE_MARKER, dir_fd=descriptor)
            os.fsync(descriptor)
            # Once the marker is removed, the complete restored state stands
            # on its own. Cleanup may be interrupted without invalidating it.
            shutil.rmtree(staging, ignore_errors=True)
        return {
            "previous_backup": state["previous_backup"], "view_sequence": state["sequence"],
            "pre_backup_databases": state["pre_backup_databases"],
        }
    except (OSError, sqlite3.Error) as error:
        raise MemKBError("RESTORE_FAILED", f"Restore failed: {error}") from error


def _refresh_purged_view(paths, state_lock):
    snapshot = pref_store.purge_view_snapshot(paths, state_lock)
    if pref_store.refresh_view(paths, snapshot, state_lock=state_lock, force=True) is not None:
        raise MemKBError("VIEW_SYNC_FAILED", "Could not publish the preference view")
    with _directory_fd(paths.state_root / "views") as directory:
        # A previous process can exit between writing and replacing USER.md.
        # The workspace lock makes the application's leftover files safe to remove.
        for name in os.listdir(directory):
            if _STALE_VIEW_TEMPORARY.fullmatch(name):
                os.unlink(name, dir_fd=directory)
        with _private_reader(directory, pref_store.VIEW_NAME) as view:
            os.fsync(view.fileno())
        os.fsync(directory)
    os.fsync(state_lock)


def _maintain_preference_purge(paths, state_lock, progress):
    digest = progress["target_digest"]
    pending = list(_PURGE_STEPS[_PURGE_STEPS.index(progress["next_step"]):])
    if pending[0] != "view":
        # A preference write between attempts may have committed without publishing.
        pending.insert(0, "view")
    operations = {
        "view": _refresh_purged_view,
        "vacuum": pref_store.vacuum_after_purge,
        "wal": lambda paths, lock: pref_store.finish_preference_purge(paths, lock, digest),
    }
    while pending:
        try:
            operations[pending[0]](paths, state_lock)
            if len(pending) > 1 and pending[1] != progress["next_step"]:
                pref_store.purge_step_completed(paths, state_lock, digest, pending[1])
        except (MemKBError, OSError, sqlite3.Error):
            break
        pending.pop(0)
    return {
        "status": "maintenance_pending" if pending else "complete",
        "deleted": True,
        "affected": {"preferences": 1, **{name: progress[name] for name in ("history", "candidates", "receipts")}},
        "pending_steps": pending,
        "backup_warning": _PURGE_BACKUP_WARNING,
    }


def purge_pref(*, pref_id, confirm):
    """Remove one explicitly confirmed preference through the maintenance CLI."""
    if confirm is not True:
        raise MemKBError("CONFIRMATION_REQUIRED", "Specify the target preference ID and rerun with --confirm")
    pref_store._check_text("pref_id", pref_id)
    paths = resolve_runtime_paths()
    try:
        with db.state_access(paths.state_root) as state_lock:
            try:
                progress = pref_store.begin_preference_purge(paths, state_lock, pref_id)
            except sqlite3.OperationalError as error:
                if str(error) not in ("database is locked", "database table is locked"):
                    raise
                raise MemKBError(
                    "PURGE_BUSY",
                    "SQLite is locked. This attempt could not verify purge progress. "
                    "Any previous committed deletion remains in effect. Retry with the same confirmation after the lock clears.",
                ) from error
            if progress is None:
                return {"status": "not_found", "deleted": False, "backup_warning": _PURGE_BACKUP_WARNING}
            return _maintain_preference_purge(paths, state_lock, progress)
    except (OSError, sqlite3.Error, subprocess.SubprocessError, ValueError, RecursionError) as error:
        raise MemKBError("PURGE_FAILED", "Could not process the preference purge. Retry with the same confirmation.") from error


def vault_snapshot():
    """Stage and commit the current Vault in its own local Git repository."""
    paths = _bound_workspace()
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
