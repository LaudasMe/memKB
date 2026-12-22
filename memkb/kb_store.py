"""Read-only Vault scanning, knowledge maps and diagnostics."""

import errno
import os
import stat
from collections import Counter
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Optional, Tuple

from .kb_parser import (
    FORMAL_DIRECTORIES,
    KNOWLEDGE_DIRECTORIES,
    Frontmatter,
    Note,
    classify_note,
    inspect_relationships,
    parse_frontmatter,
)
from .runtime import MemKBError, RuntimePaths, resolve_runtime_paths, resolve_vault_path

_DIRECTORY_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY


@dataclass(frozen=True)
class ScannedNote:
    note: Note
    inode: int
    mtime_ns: int
    size: int
    content_sha256: str


@dataclass(frozen=True)
class VaultSnapshot:
    notes: Tuple[ScannedNote, ...]
    missing_directories: Tuple[str, ...]


@contextmanager
def _open_vault_target(root: int, relative: Path, flags: int):
    """Open a resolved path beneath an already opened Vault directory."""
    with ExitStack() as stack:
        parent = root
        for part in relative.parts[:-1]:
            parent = os.open(part, _DIRECTORY_FLAGS, dir_fd=parent)
            stack.callback(os.close, parent)
        descriptor = os.open(relative.name, flags, dir_fd=parent)
        stack.callback(os.close, descriptor)
        yield descriptor


def _unavailable(path: Path, error: OSError) -> MemKBError:
    code = "PATH_BOUNDARY_VIOLATION" if error.errno == errno.ELOOP else "VAULT_UNAVAILABLE"
    return MemKBError(code, f"Cannot read Vault path {path}: {error}")


def _relative_to_vault(paths: RuntimePaths, physical: Path) -> Path:
    try:
        return physical.relative_to(paths.vault_root)
    except ValueError:
        # A resolved link can retain a different spelling of the same Vault root.
        for ancestor in physical.parents:
            try:
                if ancestor.samefile(paths.vault_root):
                    return physical.relative_to(ancestor)
            except OSError:
                continue
        raise MemKBError(
            "PATH_BOUNDARY_VIOLATION", f"Path {physical} must be inside {paths.vault_root}"
        ) from None


def read_note(paths: RuntimePaths, rel_path: str, *, vault_fd: Optional[int] = None) -> ScannedNote:
    """Read one Markdown note after validating the path against the Vault root."""
    relative = Path(rel_path)
    if relative.is_absolute() or ".." in relative.parts:
        raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a Vault-relative path: {rel_path}")
    physical = resolve_vault_path(paths, relative)
    relative = _relative_to_vault(paths, physical)
    with ExitStack() as stack:
        try:
            if vault_fd is None:
                vault_fd = os.open(paths.vault_root, _DIRECTORY_FLAGS)
                stack.callback(os.close, vault_fd)
            descriptor = stack.enter_context(_open_vault_target(
                vault_fd, relative,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            ))
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                raise MemKBError("VAULT_UNAVAILABLE", f"Expected a regular note file: {rel_path}")
            with open(descriptor, "rb", closefd=False) as stream:
                data = stream.read()
            current = os.fstat(descriptor)
            if (info.st_mtime_ns, info.st_ctime_ns, info.st_size) != (
                current.st_mtime_ns, current.st_ctime_ns, current.st_size
            ):
                raise MemKBError("VAULT_UNAVAILABLE", f"Note changed during scan: {rel_path}")
        except OSError as error:
            raise _unavailable(physical, error) from error
    try:
        parsed = parse_frontmatter(data.decode("utf-8-sig"))
    except UnicodeDecodeError as error:
        parsed = Frontmatter({}, "", f"invalid UTF-8 at byte {error.start}")
    note = classify_note(relative.as_posix(), parsed, mtime_ns=info.st_mtime_ns)
    return ScannedNote(note, info.st_ino, info.st_mtime_ns, info.st_size, sha256(data).hexdigest())


def _scan_directory(paths, vault_fd, directory, notes):
    physical = resolve_vault_path(paths, directory)
    relative = _relative_to_vault(paths, physical)
    if relative != directory:
        return True  # The target is covered through its own path if it is a knowledge directory.
    try:
        with _open_vault_target(vault_fd, relative, _DIRECTORY_FLAGS) as descriptor:
            with os.scandir(descriptor) as entries:
                children = sorted(
                    (entry.name, entry.is_dir(follow_symlinks=False), entry.is_symlink())
                    for entry in entries
                )
    except FileNotFoundError as error:
        if len(directory.parts) == 1 and not (paths.vault_root / directory).is_symlink():
            return False
        raise _unavailable(physical, error) from error
    except OSError as error:
        raise _unavailable(physical, error) from error

    for name, is_dir, is_link in children:
        child = directory / name
        if is_link:
            # Check for escapes. The scan already includes actual notes at their own paths.
            resolve_vault_path(paths, child)
        elif is_dir:
            _scan_directory(paths, vault_fd, child, notes)
        elif child.suffix.lower() == ".md":
            entry = read_note(paths, child.as_posix(), vault_fd=vault_fd)
            if entry.note.rel_path == child.as_posix():
                notes.append(entry)
    return True


def scan_vault(paths: Optional[RuntimePaths] = None) -> VaultSnapshot:
    """Return a checked, read-only snapshot for indexing and health checks."""
    paths = paths if paths is not None else resolve_runtime_paths()
    try:
        vault_fd = os.open(paths.vault_root, _DIRECTORY_FLAGS)
    except OSError as error:
        raise _unavailable(paths.vault_root, error) from error

    notes = []
    missing = []
    try:
        for directory in KNOWLEDGE_DIRECTORIES:
            if not _scan_directory(paths, vault_fd, Path(directory), notes):
                missing.append(directory)
    finally:
        os.close(vault_fd)
    classified = inspect_relationships(entry.note for entry in notes)
    return VaultSnapshot(
        tuple(
            ScannedNote(note, entry.inode, entry.mtime_ns, entry.size, entry.content_sha256)
            for note, entry in zip(classified, notes)
        ),
        tuple(missing),
    )


def _map_item(note: Note) -> dict:
    by_id = bool(note.doc_id and not note.has_duplicate_id)
    return {
        "target_kind": "id" if by_id else "path",
        "target": note.doc_id if by_id else note.rel_path,
        "title": note.title,
        "doc_type": note.doc_type,
        "effective_status": note.effective_status,
        "status_label": note.status_label,
        "labels": list(note.labels),
        "anomalies": list(note.anomalies),
        "parse_error": note.parse_error,
    }


def _counts(notes: list) -> dict:
    return {
        "invalid_count": sum(note.effective_status == "invalid" for note in notes),
        "duplicate_id_count": sum(note.has_duplicate_id for note in notes),
    }


def kb_map(
    *, include_drafts: bool = False, max_recent_per_type: int = 5,
    paths: Optional[RuntimePaths] = None,
) -> dict:
    """Build a small map of verified and unmarked notes, with drafts on request."""
    if type(include_drafts) is not bool:
        raise MemKBError("INVALID_ARGUMENT", "include_drafts must be a boolean")
    if type(max_recent_per_type) is not int or not 1 <= max_recent_per_type <= 20:
        raise MemKBError("INVALID_ARGUMENT", "max_recent_per_type must be an integer from 1 to 20")
    return map_snapshot(scan_vault(paths), include_drafts, max_recent_per_type)


def map_snapshot(snapshot: VaultSnapshot, include_drafts: bool, max_recent_per_type: int) -> dict:
    """Build the map from an existing scan (also used by the index)."""
    notes = [entry.note for entry in snapshot.notes]
    recent = sorted(notes, key=lambda note: note.updated_at, reverse=True)
    types = {}
    for doc_type in FORMAL_DIRECTORIES.values():
        matching = [note for note in recent if note.doc_type == doc_type]
        counts = Counter(note.effective_status for note in matching)
        visible = [
            note for note in matching
            if note.default_visible or (include_drafts and note.effective_status == "draft")
        ]
        section = {
            "verified_count": counts["verified"],
            "unmarked_formal_count": counts["unmarked_formal"],
            "recent": [_map_item(note) for note in visible[:max_recent_per_type]],
        }
        if include_drafts:
            section["draft_count"] = counts["draft"]
        types[doc_type] = section
    result = {"types": types, **_counts(notes)}
    if include_drafts:
        untyped = [note for note in recent if note.effective_status == "draft" and not note.doc_type]
        result["untyped_drafts"] = {
            "count": len(untyped),
            "recent": [_map_item(note) for note in untyped[:max_recent_per_type]],
        }
    return result


def diagnose_vault(paths: Optional[RuntimePaths] = None) -> dict:
    """Report Vault anomalies without opening or modifying any SQLite file."""
    snapshot = scan_vault(paths)
    notes = [entry.note for entry in snapshot.notes]
    anomalies = Counter(code for note in notes for code in note.anomalies)
    return {
        "note_count": len(notes),
        "missing_directories": list(snapshot.missing_directories),
        **_counts(notes),
        "anomaly_counts": dict(sorted(anomalies.items())),
        "notes": [
            {
                "rel_path": note.rel_path,
                "effective_status": note.effective_status,
                "labels": list(note.labels),
                "anomalies": list(note.anomalies),
                "missing_fields": list(note.missing_fields),
                "invalid_fields": list(note.invalid_fields),
                "parse_error": note.parse_error,
            }
            for note in notes if note.anomalies or note.missing_fields
        ],
    }
