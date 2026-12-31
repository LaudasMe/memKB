"""Resolve workspace paths and protect shared filesystem operations."""

import errno
import fcntl
import json
import os
import stat
import sys
from collections import deque
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Optional, Tuple, Union
from unicodedata import normalize
from uuid import UUID, uuid4

from . import SCHEMA_VERSION

PathLike = Union[str, Path]
TEMPLATE_VERSION = "1.4.0"
RESTORE_MARKER = ".restore-in-progress.json"


class MemKBError(Exception):
    """An operational error with a stable code for command entry points."""

    def __init__(self, code: str, message: str, **details: object) -> None:
        super().__init__(message)
        self.code = code
        self.details = details


@dataclass(frozen=True)
class WorkspaceConfig:
    schema_version: int
    vault_id: str
    vault_path: str
    template_version: str
    created_at: str
    updated_at: str
    # Tools configuration is independent of the workspace binding.
    tools_root: Optional[str] = field(default=None, compare=False)


@dataclass(frozen=True)
class RuntimePaths:
    state_root: Path
    vault_root: Path
    config: Optional[WorkspaceConfig]
    # Resolve this configured path only when an operation needs to inspect tools.
    tools_root: Optional[Path] = field(default=None, compare=False)
    tools_root_source: Optional[str] = field(default=None, compare=False)
    tools_root_error: Optional[str] = field(default=None, compare=False)
    tools_root_config_invalid: bool = field(default=False, compare=False)


def real_path(path: Path) -> Path:
    """Expand and resolve a filesystem path, raising PATH_BOUNDARY_VIOLATION on error."""
    try:
        return path.expanduser().resolve()
    except (OSError, RuntimeError, ValueError) as error:
        raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Cannot resolve {path}: {error}") from error


def same_path(first: Path, second: Path) -> bool:
    """Compare paths by identity, handling macOS case/Unicode aliases for missing paths."""
    if first == second:
        return True
    try:
        # Existing paths can have different spelling on a case-insensitive volume.
        return first.samefile(second)
    except OSError:
        # Missing aliases on the macOS volume cannot be checked by inode.
        first_name = normalize("NFD", str(first)).casefold()
        second_name = normalize("NFD", str(second)).casefold()
        if sys.platform != "darwin" or first_name != second_name:
            return False
        for ancestor in first.parents:
            try:
                return os.pathconf(ancestor, 11) == 0  # Darwin's _PC_CASE_SENSITIVE
            except FileNotFoundError:
                continue
            except OSError:
                return False
        return False


def contains_path(root: Path, target: Path) -> bool:
    """Return True when target is strictly inside root (excluding root itself)."""
    return any(same_path(root, parent) for parent in target.parents)


def paths_overlap(first: Path, second: Path) -> bool:
    """Detect identical or nested physical paths, including volume spelling aliases."""
    return same_path(first, second) or contains_path(first, second) or contains_path(second, first)


def _validate_tools_root_syntax(raw_path: object) -> str:
    if (
        not isinstance(raw_path, str)
        or not raw_path
        or raw_path != raw_path.strip()
        or any(ord(character) < 32 or character == "\x7f" for character in raw_path)
    ):
        raise MemKBError("INVALID_ARGUMENT", "Invalid tools root syntax", reason="invalid_syntax")
    if not Path(raw_path).is_absolute():
        raise MemKBError(
            "PATH_BOUNDARY_VIOLATION", "Tools root must be absolute", reason="root_boundary_violation"
        )
    return raw_path


def _resolve_tools_directory(path: Path) -> Path:
    """Resolve existing components without cancelling invalid parents against '..'."""
    root = Path("/")
    current = root
    pending = deque(path.parts[1:])
    link_count = 0
    while pending:
        part = pending.popleft()
        if part == "..":
            current = current.parent
            continue
        candidate = current / part
        try:
            mode = candidate.lstat().st_mode
        except FileNotFoundError:
            if ".." in pending:
                raise
            return candidate.joinpath(*pending)
        if stat.S_ISLNK(mode):
            link_count += 1
            if link_count > 40:
                raise OSError(errno.ELOOP, "Too many symbolic links in tools root")
            target = Path(os.readlink(candidate))
            if target.is_absolute():
                current = root
                pending.extendleft(reversed(target.parts[1:]))
            else:
                pending.extendleft(reversed(target.parts))
        elif not stat.S_ISDIR(mode):
            raise NotADirectoryError(errno.ENOTDIR, "A tools root component is not a directory")
        else:
            current = candidate
    return current


def _tools_root_overlaps_workspace(locations: Tuple[Path, ...], workspace_roots: Tuple[Path, ...]) -> bool:
    # Reject lexical overlaps before samefile can follow a link at the leaf.
    for path in locations:
        if path == Path(path.anchor) or any(
            path == root or path in root.parents or root in path.parents for root in workspace_roots
        ):
            return True
    return any(paths_overlap(path, root) for path in locations for root in workspace_roots)


def validate_tools_root(raw_path: object, *, state_root: Path, vault_root: Path) -> Path:
    """Resolve a directory outside the workspace, allowing a missing suffix."""
    path = Path(_validate_tools_root_syntax(raw_path))
    try:
        workspace_roots = tuple(dict.fromkeys((
            state_root, vault_root, real_path(state_root), real_path(vault_root),
        )))
        # Check the supplied location before expanding its links. The normalized
        # spelling is only for the boundary check, never for walking components.
        raw_locations = tuple(dict.fromkeys((path, Path(os.path.normpath(path)))))
        if not _tools_root_overlaps_workspace(raw_locations, workspace_roots):
            tools_root = _resolve_tools_directory(path)
            if not _tools_root_overlaps_workspace((tools_root,), workspace_roots):
                return tools_root
    except (MemKBError, OSError, RuntimeError, ValueError):
        raise MemKBError(
            "PATH_BOUNDARY_VIOLATION", "Cannot resolve tools root", reason="root_inaccessible"
        ) from None
    raise MemKBError(
        "PATH_BOUNDARY_VIOLATION",
        "Tools root must be separate from the State and Vault roots and below the filesystem root",
        reason="root_boundary_violation",
    )


def resolve_child_path(root: Path, target: PathLike) -> Path:
    """Return a physical path strictly below root for subsequent I/O."""
    root = real_path(root)
    resolved = real_path(root / target)
    if same_path(root, resolved) or not contains_path(root, resolved):
        raise MemKBError(
            "PATH_BOUNDARY_VIOLATION", f"Path {resolved} must be inside {root}"
        )
    return resolved


def resolve_vault_path(
    paths: RuntimePaths, target: PathLike, *, within_inbox: bool = False
) -> Path:
    """Validate a Vault-relative or absolute target, optionally inside 00-inbox."""
    resolved = resolve_child_path(paths.vault_root, target)
    if within_inbox:
        inbox = resolve_child_path(paths.vault_root, "00-inbox")
        return resolve_child_path(inbox, resolved)
    return resolved


def check_directory(path: Path) -> None:
    """Reject existing non-directory components while allowing a missing root."""
    try:
        if stat.S_ISDIR(path.stat().st_mode):
            return
    except FileNotFoundError:
        return
    except NotADirectoryError:
        pass
    raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a directory path: {path}")


def existing_path_mode(root: Path, name: str) -> Optional[int]:
    """Validate and inspect a child, returning None when it doesn't exist."""
    child = resolve_child_path(root, name)
    try:
        return child.stat().st_mode
    except FileNotFoundError:
        if (root / name).is_symlink():
            raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Dangling symbolic link: {root / name}")
        return None


def _load_config(state_root: Path) -> Tuple[Optional[WorkspaceConfig], Optional[str]]:
    mode = existing_path_mode(state_root, "config.json")
    if mode is None:
        return None, None
    if not stat.S_ISREG(mode):
        raise MemKBError("INVALID_CONFIG", "config.json must be a regular file")

    path = resolve_child_path(state_root, "config.json")
    try:
        with path.open(encoding="utf-8") as stream:
            data = json.load(stream)
        if not isinstance(data, dict) or type(data.get("schema_version")) is not int:
            raise ValueError("schema_version must be an integer")
        version = data["schema_version"]
        if version > SCHEMA_VERSION:
            raise MemKBError(
                "UNSUPPORTED_SCHEMA_VERSION", f"Unsupported config schema version: {version}"
            )
        if version != SCHEMA_VERSION:
            raise ValueError(f"Invalid schema_version: {version}")

        fields = ("vault_path", "vault_id", "template_version", "created_at", "updated_at")
        if any(not isinstance(data.get(field), str) or not data[field] for field in fields):
            raise ValueError("Missing or invalid workspace fields")
        if data["template_version"] not in ("1.0.0", "1.1.0", TEMPLATE_VERSION):
            raise ValueError("Unsupported workspace template_version")
        if not Path(data["vault_path"]).is_absolute():
            raise ValueError("vault_path must be absolute")
        vault_id = data["vault_id"]
        if not vault_id.startswith("vault-") or UUID(vault_id[6:]).version != 4:
            raise ValueError("vault_id must use the vault-<uuid4> format")
        for field in ("created_at", "updated_at"):
            value = data[field]
            timestamp = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
            if timestamp.utcoffset() != timezone.utc.utcoffset(timestamp):
                raise ValueError(f"{field} must use UTC")
        tools_root = data.get("tools_root")
        tools_root_error = None
        if tools_root is not None:
            try:
                tools_root = _validate_tools_root_syntax(tools_root)
            except MemKBError as error:
                tools_root = None
                tools_root_error = str(error.details["reason"])
        config = WorkspaceConfig(
            version, **{field: data[field] for field in fields}, tools_root=tools_root
        )
        return config, tools_root_error
    except (OSError, ValueError, RecursionError) as error:
        raise MemKBError("INVALID_CONFIG", f"Cannot use {path}: {error}") from error


def resolve_runtime_paths(*, state_lock: Optional[int] = None, allow_restore: bool = False) -> RuntimePaths:
    """Resolve workspace roots and read the optional tools root without inspecting it."""
    state = os.environ.get("MEMKB_ROOT") or "~/.memkb"
    state_root = real_path(Path(state))
    if state_lock is not None:
        verify_directory_lock(state_root, state_lock)
    check_directory(state_root)
    if not allow_restore:
        try:
            (state_root / RESTORE_MARKER).lstat()
        except FileNotFoundError:
            pass
        else:
            raise MemKBError(
                "RESTORE_IN_PROGRESS",
                "A workspace restore is incomplete. Retry restore with the original manifest and --confirm.",
            )
    config, config_tools_error = _load_config(state_root)

    env_vault = os.environ.get("MEMKB_VAULT")
    bound_vault = real_path(Path(config.vault_path)) if config else None
    selected = real_path(Path(env_vault)) if env_vault else bound_vault
    vault_root = selected if selected is not None else real_path(Path("~/Documents/AgentKB"))
    if bound_vault is not None and not same_path(bound_vault, vault_root):
        raise MemKBError(
            "CONFIG_CONFLICT", f"State is already bound to {bound_vault}; requested {vault_root}"
        )
    if paths_overlap(state_root, vault_root):
        raise MemKBError(
            "PATH_BOUNDARY_VIOLATION", f"State and Vault roots overlap: {state_root}, {vault_root}"
        )

    config_tools_root = config.tools_root if config else None
    tools_root = Path(config_tools_root) if config_tools_root is not None else None
    tools_root_error = config_tools_error
    tools_root_source = "config.json" if config_tools_root is not None or config_tools_error else None
    env_tools_root = os.environ.get("MEMKB_TOOLS_ROOT")
    if env_tools_root:
        tools_root_source = "MEMKB_TOOLS_ROOT"
        try:
            tools_root = Path(_validate_tools_root_syntax(env_tools_root))
            tools_root_error = None
        except MemKBError as error:
            tools_root = None
            tools_root_error = str(error.details["reason"])
    return RuntimePaths(
        state_root,
        vault_root,
        config,
        tools_root=tools_root,
        tools_root_source=tools_root_source,
        tools_root_error=tools_root_error,
        tools_root_config_invalid=config_tools_error is not None,
    )


@contextmanager
def lock_directory(path: Path, *, shared: bool = False, nonblocking: bool = False) -> Iterator[int]:
    """Lock the directory inode without creating a persistent lock file."""
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        flags = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        if nonblocking:
            flags |= fcntl.LOCK_NB
        fcntl.flock(descriptor, flags)
        yield descriptor
    finally:
        os.close(descriptor)


def verify_directory_lock(path: Path, descriptor: int) -> None:
    """Check that subsequent path-based I/O still starts at the locked inode."""
    try:
        matches = os.path.samestat(path.lstat(), os.fstat(descriptor))
    except (FileNotFoundError, NotADirectoryError):
        matches = False
    if not matches:
        raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Directory changed while acquiring lock: {path}")


def atomic_create_text(root: Path, name: str, contents: str) -> None:
    """Atomically publish a relative file using directory descriptors anchored at root."""
    _atomic_publish_text(root, name, contents, replace=False)


def atomic_replace_text(root: Path, name: str, contents: str) -> None:
    """Atomically replace a relative file using directory descriptors anchored at root."""
    _atomic_publish_text(root, name, contents, replace=True)


def _atomic_publish_text(root: Path, name: str, contents: str, *, replace: bool) -> None:
    path = Path(name)
    if path.is_absolute() or not path.parts or ".." in path.parts:
        raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a relative file path: {name}")
    resolve_child_path(root, path)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        try:
            parent = os.open(root, flags)
            stack.callback(os.close, parent)
            for part in path.parts[:-1]:
                parent = os.open(part, flags, dir_fd=parent)
                stack.callback(os.close, parent)
        except OSError as error:
            if error.errno in (errno.ELOOP, errno.ENOTDIR):
                raise MemKBError(
                    "PATH_BOUNDARY_VIOLATION", f"Expected a real directory for: {root / path}"
                ) from error
            raise

        temporary = f".{path.name}.{os.getpid()}.{uuid4().hex}.tmp"
        descriptor = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(contents)
                stream.flush()
                os.fsync(stream.fileno())
            if replace:
                os.replace(temporary, path.name, src_dir_fd=parent, dst_dir_fd=parent)
            else:
                os.link(temporary, path.name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
        finally:
            try:
                os.unlink(temporary, dir_fd=parent)
            except FileNotFoundError:
                pass


def publish_workspace_config(paths: RuntimePaths, *, tools_root: Optional[str] = None) -> WorkspaceConfig:
    """Publish the first Vault binding after initialization succeeds."""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    config = WorkspaceConfig(
        SCHEMA_VERSION, f"vault-{uuid4()}", str(paths.vault_root), TEMPLATE_VERSION, now, now,
        tools_root=tools_root,
    )
    data = asdict(config)
    if config.tools_root is None:
        data.pop("tools_root")
    atomic_create_text(
        paths.state_root, "config.json", json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    )
    return config
