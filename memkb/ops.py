"""Workspace initialization and future administrative operations."""

import errno
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path

from .runtime import (
    MemKBError,
    RuntimePaths,
    WorkspaceConfig,
    atomic_create_text,
    check_directory,
    existing_path_mode,
    lock_directory,
    publish_workspace_config,
    resolve_child_path,
    resolve_runtime_paths,
)

_VAULT_IGNORE = ".DS_Store\n.obsidian/workspace.json\n.obsidian/workspace-mobile.json\n"
_KNOWLEDGE_DIRECTORIES = ("00-inbox", "10-research", "20-decisions", "30-playbooks", "40-concepts")
_TEMPLATE_DIRECTORY = "_templates"
_VAULT_ASSETS = (
    "INDEX.md",
    "治理看板.base",
    f"{_TEMPLATE_DIRECTORY}/research.md",
    f"{_TEMPLATE_DIRECTORY}/decision.md",
    f"{_TEMPLATE_DIRECTORY}/playbook.md",
    f"{_TEMPLATE_DIRECTORY}/concept.md",
)
_VAULT_MARKERS = tuple(f"{directory}/.gitkeep" for directory in _KNOWLEDGE_DIRECTORIES)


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
    vault = paths.vault_root
    check_directory(vault)
    for directory in (*_KNOWLEDGE_DIRECTORIES, _TEMPLATE_DIRECTORY):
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
    for directory in (*_KNOWLEDGE_DIRECTORIES, _TEMPLATE_DIRECTORY):
        path = vault / directory
        path.mkdir(exist_ok=True)
        _check_vault_directory(path)

    assets_root = Path(__file__).resolve().parents[1] / "assets/vault"
    for name in (".gitignore", *_VAULT_MARKERS, *_VAULT_ASSETS):
        if _vault_file_exists(vault, name):
            continue
        relative = Path(name)
        if name == ".gitignore":
            contents = _VAULT_IGNORE
        elif relative.name == ".gitkeep":
            contents = ""
        else:
            contents = (assets_root / relative).read_text(encoding="utf-8")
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
            paths.vault_root.mkdir(parents=True, exist_ok=True)
            _init_git(paths.vault_root)
            _init_vault_files(paths.vault_root)
            return paths.config if paths.config is not None else publish_workspace_config(paths)
    except (OSError, UnicodeError) as error:
        raise MemKBError("INIT_FAILED", f"Workspace initialization failed: {error}") from error
