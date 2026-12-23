"""Vault scanning, derived SQLite search and live Markdown reads."""

import errno
import fcntl
import json
import os
import re
import sqlite3
import stat
import subprocess
from collections import Counter
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Optional, Tuple

from . import db
from .kb_parser import (
    ASSETS_ROOT,
    FORMAL_DIRECTORIES,
    KIT_ASSETS_DIR,
    KNOWLEDGE_DIRECTORIES,
    Frontmatter,
    Note,
    _file_extension,
    classify_note,
    infer_file_format,
    inspect_relationships,
    markdown_sections,
    parse_frontmatter,
    resolve_kit_format,
    validate_kit_asset_rel_path,
)
from .runtime import (
    MemKBError,
    RuntimePaths,
    _contains,
    _real_path,
    _same_path,
    lock_directory,
    resolve_child_path,
    resolve_runtime_paths,
    resolve_vault_path,
    verify_directory_lock,
)

_DIRECTORY_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
_UNVERIFIED_DRAFT_ID = re.compile(
    rb"""(?:id|"id"|'id'):[ 	]*['"]?(kb-[0-9]{8}-[0-9a-f]{6})(?:['" 	#]|$)"""
)
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


@dataclass(frozen=True)
class ScannedNote:
    note: Note
    inode: int
    mtime_ns: int
    size: int
    content_sha256: str
    is_utf8: bool = True
    unverified_ids: Tuple[str, ...] = ()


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


def _unverified_draft_ids(data):
    lines = data.splitlines()
    if not lines or lines[0].removeprefix(b"\xef\xbb\xbf").rstrip(b" \t") != b"---":
        return ()
    ids = []
    for line in lines[1:]:
        if line.rstrip(b" \t") in (b"---", b"..."):
            break
        match = _UNVERIFIED_DRAFT_ID.match(line)
        if match:
            ids.append(match[1].decode("ascii"))
    return tuple(ids)


def read_note(paths: RuntimePaths, rel_path: str, *, vault_fd: Optional[int] = None) -> ScannedNote:
    """Read one Markdown note after validating the path against the Vault root."""
    relative = Path(rel_path)
    if relative.is_absolute() or ".." in relative.parts:
        raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a Vault-relative path: {rel_path}")
    physical = resolve_vault_path(paths, relative)
    relative = _relative_to_vault(paths, physical)
    with ExitStack() as stack:
        if vault_fd is None:
            try:
                vault_fd = os.open(paths.vault_root, _DIRECTORY_FLAGS)
            except OSError as error:
                raise _unavailable(paths.vault_root, error) from error
            stack.callback(os.close, vault_fd)
        try:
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
            if (
                not os.path.samestat(current, physical.lstat())
                or (info.st_mtime_ns, info.st_ctime_ns, info.st_size) != (
                    current.st_mtime_ns, current.st_ctime_ns, current.st_size
                )
            ):
                raise MemKBError("VAULT_UNAVAILABLE", f"Note changed during scan: {rel_path}")
        except FileNotFoundError as error:
            raise MemKBError(
                "VAULT_UNAVAILABLE", f"Cannot read Vault path {physical}: {error}",
                missing_note=True,
            ) from error
        except OSError as error:
            raise _unavailable(physical, error) from error
    is_utf8 = True
    try:
        parsed = parse_frontmatter(data.decode("utf-8-sig"))
    except UnicodeDecodeError as error:
        parsed = Frontmatter({}, "", f"invalid UTF-8 at byte {error.start}")
        is_utf8 = False
    note = classify_note(relative.as_posix(), parsed, mtime_ns=info.st_mtime_ns)
    return ScannedNote(
        note, info.st_ino, info.st_mtime_ns, info.st_size, sha256(data).hexdigest(), is_utf8,
        _unverified_draft_ids(data) if parsed.parse_error else (),
    )


def _directory_stamp(info):
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns


def _directory_stamp_at(vault_fd, directory):
    try:
        return _directory_stamp(os.stat(directory, dir_fd=vault_fd, follow_symlinks=False))
    except FileNotFoundError:
        return None


def _scan_directory(paths, vault_fd, directory, notes, directory_stamps=None):
    if directory_stamps is not None:
        directory_stamps[directory] = _directory_stamp_at(vault_fd, directory)
    physical = resolve_vault_path(paths, directory)
    relative = _relative_to_vault(paths, physical)
    if relative != directory:
        if len(directory.parts) == 1:
            return True  # A top-level alias is covered through its own path.
        raise MemKBError("VAULT_UNAVAILABLE", f"Directory changed during scan: {directory}")
    with ExitStack() as stack:
        try:
            descriptor = stack.enter_context(_open_vault_target(vault_fd, relative, _DIRECTORY_FLAGS))
        except FileNotFoundError as error:
            if len(directory.parts) == 1 and not (paths.vault_root / directory).is_symlink():
                return False
            raise _unavailable(physical, error) from error
        except OSError as error:
            raise _unavailable(physical, error) from error
        try:
            if directory_stamps is not None and (
                _directory_stamp(os.fstat(descriptor)) != directory_stamps[directory]
            ):
                raise MemKBError("VAULT_UNAVAILABLE", f"Directory changed during scan: {directory}")
            with os.scandir(descriptor) as entries:
                children = sorted(
                    (entry.name, entry.is_dir(follow_symlinks=False), entry.is_symlink())
                    for entry in entries
                )
        except OSError as error:
            raise _unavailable(physical, error) from error

    for name, is_dir, is_link in children:
        child = directory / name
        if is_link:
            # Check for escapes. The scan already includes actual notes at their own paths.
            resolve_vault_path(paths, child)
        elif is_dir:
            _scan_directory(paths, vault_fd, child, notes, directory_stamps)
        elif child.suffix.lower() == ".md":
            entry = read_note(paths, child.as_posix(), vault_fd=vault_fd)
            if entry.note.rel_path != child.as_posix():
                raise MemKBError("VAULT_UNAVAILABLE", f"Note changed during scan: {child}")
            notes.append(entry)
    return True


def scan_vault(paths: Optional[RuntimePaths] = None, *, stable: bool = False) -> VaultSnapshot:
    """Return a checked, read-only snapshot for indexing and health checks."""
    paths = paths if paths is not None else resolve_runtime_paths()
    try:
        vault_fd = os.open(paths.vault_root, _DIRECTORY_FLAGS)
    except OSError as error:
        raise _unavailable(paths.vault_root, error) from error

    notes = []
    missing = []
    try:
        root_stamp = _directory_stamp(os.fstat(vault_fd)) if stable else None
        directory_stamps = {} if stable else None
        try:
            for directory in KNOWLEDGE_DIRECTORIES:
                if not _scan_directory(paths, vault_fd, Path(directory), notes, directory_stamps):
                    missing.append(directory)
            current_root = paths.vault_root.lstat()
            if not os.path.samestat(os.fstat(vault_fd), current_root):
                raise MemKBError("VAULT_UNAVAILABLE", f"Vault changed during scan: {paths.vault_root}")
            if directory_stamps is not None:
                for directory, stamp in directory_stamps.items():
                    if _directory_stamp_at(vault_fd, directory) != stamp:
                        raise MemKBError("VAULT_UNAVAILABLE", f"Directory changed during scan: {directory}")
                if _directory_stamp(paths.vault_root.lstat()) != root_stamp:
                    raise MemKBError("VAULT_UNAVAILABLE", "Vault directories changed during scan")
        except OSError as error:
            raise _unavailable(paths.vault_root, error) from error
    finally:
        os.close(vault_fd)
    classified = inspect_relationships(entry.note for entry in notes)
    return VaultSnapshot(
        tuple(
            ScannedNote(
                note, entry.inode, entry.mtime_ns, entry.size, entry.content_sha256, entry.is_utf8,
                entry.unverified_ids,
            )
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
    _require_flag("include_drafts", include_drafts)
    if type(max_recent_per_type) is not int or not 1 <= max_recent_per_type <= 20:
        raise MemKBError("INVALID_ARGUMENT", "max_recent_per_type must be an integer from 1 to 20")
    return map_snapshot(sync_index(paths=paths), include_drafts, max_recent_per_type)


def _updated_at_order(value):
    timestamp = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    elapsed = timestamp - _EPOCH
    return (elapsed.days * 86400 + elapsed.seconds) * 1_000_000 + elapsed.microseconds


def _recent_notes(notes):
    return sorted(notes, key=lambda note: (-_updated_at_order(note.updated_at), note.rel_path))


def map_snapshot(snapshot: VaultSnapshot, include_drafts: bool, max_recent_per_type: int) -> dict:
    """Build the map from an existing scan (also used by the index)."""
    notes = [entry.note for entry in snapshot.notes]
    recent = _recent_notes(notes)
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


INDEX_DATABASE = "kb-index.sqlite"
INDEX_SCHEMA_VERSION = "1"
_SYNC_LOCK = ".kb_sync.lock"
_INDEX_COMPANIONS = ("-journal", "-wal", "-shm")

_INDEX_SCHEMA = (
    "CREATE TABLE index_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE kb_docs (
        rel_path TEXT PRIMARY KEY,
        inode INTEGER NOT NULL,
        mtime_ns INTEGER NOT NULL,
        size INTEGER NOT NULL,
        content_sha256 TEXT NOT NULL,
        doc_id TEXT,
        has_duplicate_id INTEGER NOT NULL DEFAULT 0,
        title TEXT NOT NULL,
        doc_type TEXT NOT NULL,
        raw_type TEXT,
        raw_status TEXT,
        effective_status TEXT NOT NULL,
        default_visible INTEGER NOT NULL,
        tags_json TEXT NOT NULL,
        tags_search TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        summary TEXT NOT NULL,
        sources_json TEXT NOT NULL,
        supersedes TEXT NOT NULL DEFAULT '',
        missing_fields_json TEXT NOT NULL,
        anomalies_json TEXT NOT NULL,
        body_text TEXT NOT NULL
    )""",
    "CREATE INDEX idx_kb_docs_id ON kb_docs(doc_id)",
    "CREATE INDEX idx_kb_docs_vis ON kb_docs(default_visible, doc_type, updated_at DESC)",
    """CREATE VIRTUAL TABLE kb_fts USING fts5(
        rel_path UNINDEXED, title, tags_search, summary, body_text, tokenize='trigram'
    )""",
)
_DOC_COLUMNS = (
    "rel_path", "inode", "mtime_ns", "size", "content_sha256", "doc_id", "has_duplicate_id",
    "title", "doc_type", "raw_type", "raw_status", "effective_status", "default_visible",
    "tags_json", "tags_search", "updated_at", "summary", "sources_json", "supersedes",
    "missing_fields_json", "anomalies_json", "body_text",
)
_SEARCH_FIELDS = ("title", "tags_search", "summary", "body_text")
_FINGERPRINT_FIELDS = ("inode", "mtime_ns", "size", "content_sha256")
_UPSERT_DOC = (
    f"INSERT INTO kb_docs ({', '.join(_DOC_COLUMNS)}) "
    f"VALUES ({', '.join(':' + column for column in _DOC_COLUMNS)}) "
    "ON CONFLICT(rel_path) DO UPDATE SET "
    + ", ".join(f"{column}=excluded.{column}" for column in _DOC_COLUMNS[1:])
)
_META_SELECT = "SELECT key, value FROM index_meta"
_INDEX_MISMATCH = """SELECT (
    (SELECT count(*) FROM kb_docs) != (SELECT count(*) FROM kb_fts)
    OR EXISTS (
        SELECT 1
        FROM kb_docs AS doc LEFT JOIN kb_fts AS fts ON doc.rowid = fts.rowid
        WHERE fts.rel_path IS NOT doc.rel_path OR fts.title IS NOT doc.title
           OR fts.tags_search IS NOT doc.tags_search OR fts.summary IS NOT doc.summary
           OR fts.body_text IS NOT doc.body_text
    )
) AS mismatch"""


def _index_paths(paths):
    current = resolve_runtime_paths()
    if paths is not None and current != paths:
        raise MemKBError("CONFIG_CONFLICT", "Workspace changed before knowledge index access")
    if current.config is None:
        raise MemKBError("CONFIG_CONFLICT", "Initialize the workspace before accessing its index")
    return current


def _verify_workspace(paths, *, state_lock=None):
    current = resolve_runtime_paths(state_lock=state_lock)
    if current != paths:
        raise MemKBError("CONFIG_CONFLICT", "Workspace changed during knowledge index access")


def _check_index_file(root, name):
    resolve_child_path(root, name)
    try:
        info = (root / name).lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a private regular file: {root / name}")
    return True


@contextmanager
def _sync_lock(paths):
    root = paths.state_root
    # Open the lock relative to a checked state directory, without locking that
    # directory across scan or re-entering the lock held by db.write_connection.
    directory = os.open(root, _DIRECTORY_FLAGS)
    try:
        verify_directory_lock(root, directory)
        _check_index_file(root, _SYNC_LOCK)
        flags = os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        descriptor = os.open(_SYNC_LOCK, flags, 0o600, dir_fd=directory)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            verify_directory_lock(root, directory)
            info = os.fstat(descriptor)
            actual = os.stat(_SYNC_LOCK, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not os.path.samestat(info, actual):
                raise MemKBError("PATH_BOUNDARY_VIOLATION", "Knowledge sync lock changed while acquiring it")
            _verify_workspace(paths)
            yield
        finally:
            os.close(descriptor)
    finally:
        os.close(directory)


def _degraded(error):
    return MemKBError("KB_DEGRADED", f"Knowledge index is unavailable: {error}")


def _validate_meta(meta, paths):
    if not all(meta.get(key) for key in ("vault_id", "index_schema_version", "last_sync_at")):
        raise sqlite3.DatabaseError("Knowledge index metadata is incomplete")
    if meta["vault_id"] != paths.config.vault_id:
        raise MemKBError("CONFIG_CONFLICT", "Knowledge index belongs to a different Vault. Rebuild it explicitly.")
    if meta["index_schema_version"] != INDEX_SCHEMA_VERSION:
        raise sqlite3.DatabaseError("Unsupported knowledge index schema. Rebuild it explicitly.")


def _raw_value(value):
    if value is None or isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _document_values(entry, tags_search, anomalies_json):
    note = entry.note
    return {
        "rel_path": note.rel_path,
        **{key: getattr(entry, key) for key in _FINGERPRINT_FIELDS},
        "doc_id": note.doc_id,
        "has_duplicate_id": note.has_duplicate_id,
        "title": note.title,
        "doc_type": note.doc_type or "",
        "raw_type": _raw_value(note.raw_type),
        "raw_status": _raw_value(note.raw_status),
        "effective_status": note.effective_status,
        "default_visible": note.default_visible,
        "tags_json": json.dumps(note.tags, ensure_ascii=False),
        "tags_search": tags_search,
        "updated_at": note.updated_at,
        "summary": note.summary,
        "sources_json": json.dumps(note.sources, ensure_ascii=False),
        "supersedes": note.supersedes,
        "missing_fields_json": json.dumps(note.missing_fields, ensure_ascii=False),
        "anomalies_json": anomalies_json,
        "body_text": note.body_text,
    }


def _apply_snapshot(connection, paths, snapshot):
    tables = connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' LIMIT 1"
    ).fetchone()
    if tables is None:
        for statement in _INDEX_SCHEMA:
            connection.execute(statement)
        connection.executemany(
            "INSERT INTO index_meta VALUES (?, ?)",
            (("vault_id", paths.config.vault_id), ("index_schema_version", INDEX_SCHEMA_VERSION)),
        )
    else:
        _validate_meta(dict(connection.execute(_META_SELECT)), paths)

    if connection.execute(_INDEX_MISMATCH).fetchone()["mismatch"]:
        raise sqlite3.DatabaseError("Knowledge documents and search rows disagree. Rebuild the index explicitly.")
    existing = {
        row["rel_path"]: row for row in connection.execute(
            "SELECT rowid, rel_path, inode, mtime_ns, size, content_sha256, has_duplicate_id, "
            "anomalies_json, title, tags_search, summary, doc_type, effective_status, default_visible "
            "FROM kb_docs"
        )
    }
    for entry in snapshot.notes:
        note = entry.note
        previous = existing.pop(note.rel_path, None)
        anomalies_json = json.dumps(note.anomalies, ensure_ascii=False)
        doc_type = note.doc_type or ""
        default_visible = int(note.default_visible)
        if previous is not None and entry.content_sha256 == previous["content_sha256"]:
            if any(getattr(entry, key) != previous[key] for key in _FINGERPRINT_FIELDS) or (
                note.has_duplicate_id != previous["has_duplicate_id"]
                or anomalies_json != previous["anomalies_json"]
                or doc_type != previous["doc_type"]
                or note.effective_status != previous["effective_status"]
                or default_visible != previous["default_visible"]
            ):
                connection.execute(
                    "UPDATE kb_docs SET inode=?, mtime_ns=?, size=?, updated_at=?, "
                    "has_duplicate_id=?, anomalies_json=?, doc_type=?, effective_status=?, "
                    "default_visible=? WHERE rowid=?",
                    (entry.inode, entry.mtime_ns, entry.size, note.updated_at,
                     note.has_duplicate_id, anomalies_json, doc_type, note.effective_status,
                     default_visible, previous["rowid"]),
                )
            continue

        tags_search = " ".join(note.tags)
        values = _document_values(entry, tags_search, anomalies_json)
        connection.execute(_UPSERT_DOC, values)
        if previous is None:
            rowid = connection.execute("SELECT last_insert_rowid()").fetchone()[0]
        else:
            rowid = previous["rowid"]
            prior_fts = connection.execute(
                "SELECT body_text FROM kb_fts WHERE rowid=?", (rowid,)
            ).fetchone()
            if prior_fts is None:
                raise sqlite3.DatabaseError("Knowledge index is missing a search document")
            if prior_fts["body_text"] == note.body_text and all(
                previous[key] == values[key] for key in _SEARCH_FIELDS[:-1]
            ):
                continue
            connection.execute("DELETE FROM kb_fts WHERE rowid=?", (rowid,))
        connection.execute(
            "INSERT INTO kb_fts (rowid, rel_path, title, tags_search, summary, body_text) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (rowid, note.rel_path, note.title, tags_search, note.summary, note.body_text),
        )

    for removed in existing.values():
        key = (removed["rowid"],)
        connection.execute("DELETE FROM kb_fts WHERE rowid=?", key)
        connection.execute("DELETE FROM kb_docs WHERE rowid=?", key)
    timestamp = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    connection.execute(
        "INSERT OR REPLACE INTO index_meta VALUES ('last_sync_at', ?)", (timestamp,)
    )


def _check_index_files(paths):
    for suffix in ("", *_INDEX_COMPANIONS):
        _check_index_file(paths.state_root, INDEX_DATABASE + suffix)


@contextmanager
def _synchronized_index(paths):
    paths = _index_paths(paths)
    try:
        with _sync_lock(paths):
            snapshot = scan_vault(paths)
            _verify_workspace(paths)
            _check_index_files(paths)
            # Reject an unusable binding before the writable connection can
            # change journal mode or recover a previous transaction.
            prior = db.read_snapshot(paths.state_root, INDEX_DATABASE, ((_META_SELECT, ()),))
            if prior is not None:
                fields, = prior
                _validate_meta({row["key"]: row["value"] for row in fields}, paths)
            with db.write_connection(paths.state_root, INDEX_DATABASE) as connection:
                _verify_workspace(paths)
                with db.write_transaction(connection):
                    _apply_snapshot(connection, paths, snapshot)
                yield snapshot, connection
    except (sqlite3.Error, OSError, subprocess.SubprocessError) as error:
        raise _degraded(error) from error


def sync_index(*, paths: Optional[RuntimePaths] = None) -> VaultSnapshot:
    """Refresh the derived index from one complete, serialized Vault scan."""
    with _synchronized_index(paths) as (snapshot, _):
        return snapshot


def reindex(*, paths: Optional[RuntimePaths] = None) -> dict:
    """Build a fresh index and publish it only after a complete scan and commit."""
    paths = _index_paths(paths)
    root = paths.state_root
    try:
        with _sync_lock(paths):
            snapshot = scan_vault(paths)
            _verify_workspace(paths)
            _check_index_files(paths)
            with TemporaryDirectory(prefix=".kb-reindex-", dir=root) as directory:
                staging = Path(directory)
                with db.write_connection(root, f"{staging.name}/{INDEX_DATABASE}") as connection:
                    with db.write_transaction(connection):
                        _apply_snapshot(connection, paths, snapshot)
                with lock_directory(root) as descriptor:
                    _verify_workspace(paths, state_lock=descriptor)
                    _check_index_files(paths)
                    # Keep committed WAL frames recoverable until the new main file is installed.
                    retired = []
                    try:
                        for suffix in _INDEX_COMPANIONS:
                            name = INDEX_DATABASE + suffix
                            backup = staging / f"previous{suffix}"
                            try:
                                os.rename(name, backup, src_dir_fd=descriptor)
                            except FileNotFoundError:
                                continue
                            retired.append((name, backup))
                        os.replace(staging / INDEX_DATABASE, INDEX_DATABASE, dst_dir_fd=descriptor)
                    except BaseException:
                        for name, backup in reversed(retired):
                            os.rename(backup, name, dst_dir_fd=descriptor)
                        raise
            return {"note_count": len(snapshot.notes)}
    except (sqlite3.Error, OSError) as error:
        raise _degraded(error) from error


def diagnose_index(paths: Optional[RuntimePaths] = None, *, state_lock=None) -> dict:
    """Inspect the index and its binding without initializing or updating state."""
    try:
        paths = _index_paths(paths)
        _check_index_file(paths.state_root, _SYNC_LOCK)
        _check_index_files(paths)
        report = db.read_snapshot(
            paths.state_root, INDEX_DATABASE,
            (
                (_META_SELECT, ()),
                ("PRAGMA quick_check", ()),
                ("SELECT count(*) AS count FROM kb_docs", ()),
                (_INDEX_MISMATCH, ()),
                ("SELECT rowid FROM kb_fts WHERE kb_fts MATCH 'memkb' LIMIT 1", ()),
            ),
            state_lock=state_lock,
        )
        if report is None:
            return {"status": "missing"}
        fields, integrity, documents, mismatch, _ = report
        meta = {row["key"]: row["value"] for row in fields}
        _validate_meta(meta, paths)
        if integrity != [{"quick_check": "ok"}] or mismatch[0]["mismatch"]:
            raise sqlite3.DatabaseError("Knowledge index failed its integrity check")
        return {"status": "ready", **meta, "note_count": documents[0]["count"]}
    except MemKBError as error:
        return {"status": "error", "code": error.code, "message": str(error)}
    except (sqlite3.Error, OSError, subprocess.SubprocessError) as error:
        return {"status": "error", "code": "KB_DEGRADED", "message": str(error)}


def _require_text(name, value):
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise MemKBError("INVALID_ARGUMENT", f"{name} must be nonempty text without NUL characters")
    try:
        value.encode("utf-8")
    except UnicodeError as error:
        raise MemKBError("INVALID_ARGUMENT", f"{name} must be valid Unicode") from error


def _require_flag(name, value):
    if type(value) is not bool:
        raise MemKBError("INVALID_ARGUMENT", f"{name} must be a boolean")


def _in_visibility(note, drafts, deprecated):
    return (
        note.default_visible
        or (drafts and note.effective_status == "draft")
        or (deprecated and note.effective_status == "deprecated")
    )


def _search_sql(terms, doc_type, drafts, deprecated):
    phrases = ['"' + term.replace('"', '""') + '"' for term in terms if len(term) >= 3]
    patterns = [
        "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        for term in terms if len(term) < 3
    ]
    parameters = {}
    for index, pattern in enumerate(patterns):
        parameters[f"short_{index}"] = pattern

    def short_matches(field, index):
        return f"{field} LIKE :short_{index} ESCAPE '\\'"

    visibility = ["default_visible=1"]
    if drafts:
        visibility.append("effective_status='draft'")
    if deprecated:
        visibility.append("effective_status='deprecated'")
    filters = ["(" + " OR ".join(visibility) + ")"]
    if doc_type is not None:
        filters.append("doc_type=:doc_type")
        parameters["doc_type"] = doc_type
    fts_match = "rowid IN (SELECT rowid FROM kb_fts WHERE kb_fts MATCH :{})"
    if phrases:
        filters.append(fts_match.format("all_long_terms"))
        parameters["all_long_terms"] = " AND ".join(phrases)
    for index in range(len(patterns)):
        filters.append("(" + " OR ".join(short_matches(field, index) for field in _SEARCH_FIELDS) + ")")

    ranking = []
    for index, field in enumerate(_SEARCH_FIELDS[:-1]):
        matches = [short_matches(field, index) for index in range(len(patterns))]
        if phrases:
            parameters[field] = f"{field} : (" + " OR ".join(phrases) + ")"
            matches.append(fts_match.format(field))
        ranking.append(f"WHEN {' OR '.join(matches)} THEN {index}")
    rank = "CASE " + " ".join(ranking) + " ELSE 3 END"
    return (
        "SELECT rel_path FROM kb_docs WHERE " + " AND ".join(filters)
        + f" ORDER BY {rank}, updated_at_order(updated_at) DESC, rel_path",
        parameters,
    )


def _successors(notes):
    """Pick the newest visible replacement per ID, with a stable path tie-break."""
    successors = {}
    for note in _recent_notes(notes):
        if note.default_visible and note.supersedes:
            successors.setdefault(note.supersedes, note)
    return successors


def _is_within_or_same(root: Path, candidate: Path) -> bool:
    return _same_path(root, candidate) or _contains(root, candidate)


def _is_strictly_within(root: Path, candidate: Path) -> bool:
    return not _same_path(root, candidate) and _contains(root, candidate)


_KIT_ENTRY_LIMIT = 30
_IGNORED_ASSET_ENTRIES = frozenset((".gitkeep", ".DS_Store"))


def _resolve_assets_root(vault_root: Path) -> Tuple[Path, Optional[Path], bool]:
    """Return (assets_real, kits_real_or_none, ok) without exposing escaped targets."""
    vault_real = _real_path(vault_root)
    assets_candidate = vault_real / ASSETS_ROOT
    if os.path.lexists(assets_candidate):
        try:
            assets_real = Path(os.path.realpath(assets_candidate))
        except (OSError, RuntimeError, ValueError):
            return assets_candidate, None, False
        if not _is_strictly_within(vault_real, assets_real):
            return assets_candidate, None, False
    else:
        assets_real = assets_candidate

    kits_real = None
    kits_candidate = assets_real / Path(KIT_ASSETS_DIR).relative_to(ASSETS_ROOT)
    if os.path.lexists(kits_candidate):
        try:
            candidate_real = Path(os.path.realpath(kits_candidate))
        except (OSError, RuntimeError, ValueError):
            return assets_real, None, True
        if _is_strictly_within(assets_real, candidate_real):
            kits_real = candidate_real
    return assets_real, kits_real, True


def _check_asset_disk_path(
    vault_real: Path, assets_real: Path, kits_real: Optional[Path], trimmed: str
) -> Optional[Path]:
    """Validate an asset path against _assets/ realpath; return resolved Path or None if escaped."""
    assets_candidate = vault_real / ASSETS_ROOT
    rel_inside_assets = Path(trimmed).relative_to(ASSETS_ROOT)
    target = vault_real / trimmed
    try:
        if os.path.lexists(target):
            resolved = Path(os.path.realpath(target))
            if not _is_strictly_within(assets_real, resolved):
                return None
            if kits_real is not None and _same_path(resolved, kits_real):
                return None
            return resolved

        # Walk up to nearest existing ancestor to catch symlinked missing parents.
        ancestor = target.parent
        missing_parts = [target.name]
        while not os.path.lexists(ancestor):
            if _same_path(ancestor, vault_real) or ancestor == ancestor.parent:
                break
            missing_parts.append(ancestor.name)
            ancestor = ancestor.parent
        if _same_path(ancestor, vault_real) and not os.path.lexists(assets_candidate):
            return assets_real / rel_inside_assets
        ancestor_real = Path(os.path.realpath(ancestor))
        if not _is_within_or_same(assets_real, ancestor_real):
            return None
        resolved = ancestor_real.joinpath(*reversed(missing_parts))
        if not _is_strictly_within(assets_real, resolved):
            return None
        if kits_real is not None and _same_path(resolved, kits_real):
            return None
        return resolved
    except (OSError, RuntimeError, ValueError):
        return None


def inspect_kit_assets(
    paths: RuntimePaths, template_files: Tuple[str, ...], *, list_entries: bool = False
) -> dict:
    """Validate and inspect kit asset paths strictly within <vault_root>/_assets/."""
    raw_list = list(template_files)
    vault_real = _real_path(paths.vault_root)
    assets_real, kits_real, assets_ok = _resolve_assets_root(vault_real)

    allowed_paths = []
    resolved_assets = []
    existing_is_dir = {}
    blocked_count = 0
    has_symlink_outside = False
    has_missing_or_empty = False
    has_type_mismatch = False

    if not assets_ok:
        blocked_count = len(raw_list)
        resolved_assets = [
            {"blocked": True, "reason": "PATH_BOUNDARY_VIOLATION"} for _ in raw_list
        ]
        inferred = infer_file_format(())
        return {
            "template_files": [],
            "blocked_asset_count": blocked_count,
            "resolved_assets": resolved_assets,
            "inferred_file_format": inferred,
            "has_missing_or_empty": False,
            "has_type_mismatch": False,
            "has_symlink_outside": False,
        }

    for raw_path in raw_list:
        error = validate_kit_asset_rel_path(raw_path)
        if error is not None:
            blocked_count += 1
            resolved_assets.append({"blocked": True, "reason": "PATH_BOUNDARY_VIOLATION"})
            continue
        trimmed = raw_path[:-1] if raw_path.endswith("/") else raw_path
        resolved = _check_asset_disk_path(vault_real, assets_real, kits_real, trimmed)
        if resolved is None:
            blocked_count += 1
            resolved_assets.append({"blocked": True, "reason": "PATH_BOUNDARY_VIOLATION"})
            continue

        allowed_paths.append(raw_path)
        exists = False
        is_dir = False
        is_reg = False
        empty_dir = None
        entries = []
        entries_truncated = False

        try:
            info = os.stat(resolved)
        except OSError:
            info = None

        if info is not None:
            exists = True
            is_dir = stat.S_ISDIR(info.st_mode)
            is_reg = stat.S_ISREG(info.st_mode)
            existing_is_dir[raw_path] = is_dir
            if is_dir:
                valid_names = []
                found_valid = False
                try:
                    with os.scandir(resolved) as scan:
                        for child in scan:
                            if child.name in _IGNORED_ASSET_ENTRIES:
                                continue
                            if child.is_symlink():
                                try:
                                    child_real = Path(os.path.realpath(child.path))
                                    child_ok = _is_strictly_within(assets_real, child_real)
                                except (OSError, RuntimeError, ValueError):
                                    child_ok = False
                                if not child_ok:
                                    has_symlink_outside = True
                                    continue
                            found_valid = True
                            if not list_entries:
                                break
                            valid_names.append(child.name)
                except OSError:
                    found_valid = False
                    valid_names = []
                if list_entries:
                    valid_names.sort()
                    empty_dir = len(valid_names) == 0
                    entries_truncated = len(valid_names) > _KIT_ENTRY_LIMIT
                    entries = valid_names[:_KIT_ENTRY_LIMIT]
                else:
                    empty_dir = not found_valid

        if exists and is_dir:
            kind_status = "empty_dir" if empty_dir else "dir"
            item_format = "bundle"
        elif exists and is_reg:
            kind_status = "file"
            item_format = _file_extension(raw_path) or "unknown"
        elif exists:
            kind_status = "file"
            item_format = "unknown"
        else:
            if raw_path.endswith("/"):
                kind_status = "missing"
                item_format = "bundle"
            else:
                ext = _file_extension(raw_path)
                kind_status = "missing" if ext is not None else "pending_confirmation"
                item_format = ext or "unknown"

        if (not exists) or (empty_dir is True):
            has_missing_or_empty = True
        if exists and not is_dir and (raw_path.endswith("/") or not is_reg):
            has_type_mismatch = True

        resolved_assets.append({
            "relative_path": raw_path,
            "resolved_path": str(resolved),
            "exists": exists,
            "is_dir": is_dir,
            "kind_status": kind_status,
            "format": item_format,
            "empty_dir": empty_dir,
            "entries": entries,
            "entries_truncated": entries_truncated,
        })

    inferred = infer_file_format(allowed_paths, existing_is_dir)
    return {
        "template_files": allowed_paths,
        "blocked_asset_count": blocked_count,
        "resolved_assets": resolved_assets,
        "inferred_file_format": inferred,
        "has_missing_or_empty": has_missing_or_empty,
        "has_type_mismatch": has_type_mismatch,
        "has_symlink_outside": has_symlink_outside,
    }


def _kit_result_extras(paths: RuntimePaths, note: Note, *, list_entries: bool) -> dict:
    inspection = inspect_kit_assets(paths, note.template_files, list_entries=list_entries)
    effective, mismatch = resolve_kit_format(note.declared_file_format, inspection["inferred_file_format"])
    warnings = []
    if not note.template_files:
        if "INVALID_TEMPLATE_FILES" in note.anomalies:
            warnings.append("INVALID_TEMPLATE_FILES")
        else:
            warnings.append("TEMPLATE_FILES_UNSET")
    if inspection["blocked_asset_count"] > 0:
        warnings.append("TEMPLATE_ASSET_BOUNDARY_VIOLATION")
    if inspection["has_symlink_outside"]:
        warnings.append("SYMLINK_OUTSIDE_ASSETS")
    if inspection["has_missing_or_empty"]:
        if note.effective_status == "draft":
            warnings.append("TEMPLATE_ASSET_NOT_FOUND")
        elif note.effective_status in ("verified", "unmarked_formal"):
            warnings.append("TEMPLATE_ASSET_MISSING")
    if inspection["has_type_mismatch"]:
        warnings.append("TEMPLATE_ASSET_TYPE_MISMATCH")
    if mismatch:
        warnings.append("FILE_FORMAT_MISMATCH")
    if "INVALID_KIT_METADATA" in note.anomalies:
        warnings.append("INVALID_KIT_METADATA")

    extras = {
        "template_files": inspection["template_files"],
        "blocked_asset_count": inspection["blocked_asset_count"],
        "warnings": warnings,
        "file_format": effective,
        "declared_file_format": note.declared_file_format,
        "inferred_file_format": inspection["inferred_file_format"],
        "template_version": note.template_version,
        "missing_fields": list(note.missing_fields),
    }
    if list_entries:
        extras["resolved_assets"] = inspection["resolved_assets"]
    return extras


def _note_result(note, successors, *, paths: Optional[RuntimePaths] = None, list_entries: bool = False):
    replacement = None
    if note.effective_status == "deprecated" and note.doc_id and not note.has_duplicate_id:
        successor = successors.get(note.doc_id)
        if successor is not None:
            mapped = _map_item(successor)
            replacement = {key: mapped[key] for key in ("target_kind", "target", "title")}
    result = {
        **_map_item(note),
        "updated_at": note.updated_at,
        "tags": list(note.tags),
        "summary": note.summary,
        "sources": list(note.sources),
        "superseded_by": replacement,
    }
    if paths is not None and note.doc_type == "kit":
        result.update(_kit_result_extras(paths, note, list_entries=list_entries))
    return result


def kb_search(
    *, query: str, doc_type: Optional[str] = None, tags: Optional[list] = None,
    include_drafts: bool = False, include_deprecated: bool = False, limit: int = 10,
    paths: Optional[RuntimePaths] = None,
) -> dict:
    """Synchronize and return ranked summaries of the visible matches."""
    _require_text("query", query)
    _require_flag("include_drafts", include_drafts)
    _require_flag("include_deprecated", include_deprecated)
    if doc_type is not None and doc_type not in FORMAL_DIRECTORIES.values():
        raise MemKBError("INVALID_ARGUMENT", "doc_type must be research, decision, playbook, concept or kit")
    if tags is not None:
        if not isinstance(tags, list):
            raise MemKBError("INVALID_ARGUMENT", "tags must be an array of strings")
        for tag in tags:
            _require_text("tag", tag)
    if type(limit) is not int or not 1 <= limit <= 50:
        raise MemKBError("INVALID_ARGUMENT", "limit must be an integer from 1 to 50")

    terms = tuple(dict.fromkeys(query.split()))
    statement, parameters = _search_sql(terms, doc_type, include_drafts, include_deprecated)
    result = []
    required_tags = set(tags or ())
    resolved_paths = _index_paths(paths)
    with _synchronized_index(resolved_paths) as (snapshot, connection):
        by_path = {entry.note.rel_path: entry.note for entry in snapshot.notes}
        successors = _successors(by_path.values())
        connection.create_function("updated_at_order", 1, _updated_at_order, deterministic=True)
        for row in connection.execute(statement, parameters):
            note = by_path[row["rel_path"]]
            if required_tags.issubset(note.tags):
                result.append(_note_result(note, successors, paths=resolved_paths, list_entries=False))
                if len(result) == limit:
                    break
    return {"results": result}


def _missing_target(target):
    return MemKBError(
        "PATH_NOT_FOUND_RESCAN", f"Could not locate {target!r}. Search the Vault again.", target=target,
    )


def _read_latest(paths, rel_path):
    try:
        entry = read_note(paths, rel_path)
    except MemKBError as error:
        if error.details.get("missing_note"):
            raise _missing_target(rel_path) from error
        raise
    if not entry.is_utf8:
        raise MemKBError("VAULT_UNAVAILABLE", f"Note is not readable as UTF-8: {rel_path}")
    return entry


def _locate_id(snapshot, target):
    matches = sorted(entry.note.rel_path for entry in snapshot.notes if entry.note.doc_id == target)
    if len(matches) > 1:
        raise MemKBError("DUPLICATE_NOTE_ID", f"Multiple notes use ID {target!r}", paths=matches)
    if not matches:
        raise _missing_target(target)
    return matches[0]


def _matches_scan(snapshot, latest):
    for entry in snapshot.notes:
        if entry.note.rel_path == latest.note.rel_path:
            return all(getattr(latest, key) == getattr(entry, key) for key in _FINGERPRINT_FIELDS)
    return False


def kb_read(
    *, target: str, target_kind: str = "id", section: Optional[str] = None,
    allow_draft: bool = False, allow_deprecated: bool = False,
    paths: Optional[RuntimePaths] = None,
) -> dict:
    """Resolve a current note identity, reread from disk, and extract Markdown."""
    _require_text("target", target)
    if target_kind not in ("id", "path"):
        raise MemKBError("INVALID_ARGUMENT", "target_kind must be id or path")
    if section is not None:
        _require_text("section", section)
    _require_flag("allow_draft", allow_draft)
    _require_flag("allow_deprecated", allow_deprecated)
    if target_kind == "path":
        relative = Path(target)
        if relative.is_absolute() or ".." in relative.parts:
            raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a Vault-relative path: {target}")
        if relative.suffix.lower() != ".md":
            raise MemKBError("INVALID_ARGUMENT", "target must be a Markdown note path")

    paths = _index_paths(paths)
    snapshot = sync_index(paths=paths)
    rel_path = _locate_id(snapshot, target) if target_kind == "id" else target
    _verify_workspace(paths)
    latest = _read_latest(paths, rel_path)
    checked_path = latest.note.rel_path
    if target_kind == "id" and (latest.note.doc_id != target or checked_path != rel_path):
        raise _missing_target(target)

    if latest.note.effective_status != "ignored" and not _matches_scan(snapshot, latest):
        snapshot = scan_vault(paths)
        if target_kind == "id" and _locate_id(snapshot, target) != rel_path:
            raise _missing_target(target)
        _verify_workspace(paths)
        latest = _read_latest(paths, rel_path)
        if target_kind == "id" and (latest.note.doc_id != target or latest.note.rel_path != rel_path):
            raise _missing_target(target)
        if _in_visibility(latest.note, allow_draft, allow_deprecated) and (
            latest.note.rel_path != checked_path or not _matches_scan(snapshot, latest)
        ):
            raise MemKBError("VAULT_UNAVAILABLE", f"Note changed during verification: {rel_path}. Retry the read.")

    others = [entry.note for entry in snapshot.notes if entry.note.rel_path != latest.note.rel_path]
    current, *others = inspect_relationships((latest.note, *others))
    result = _note_result(current, _successors(others))
    if (
        Path(current.rel_path).suffix.lower() != ".md"
        or not _in_visibility(current, allow_draft, allow_deprecated)
    ):
        details = {
            "effective_status": current.effective_status,
            "status_label": current.status_label,
            "superseded_by": result["superseded_by"],
        }
        if current.anomalies:
            details["anomalies"] = list(current.anomalies)
        if current.invalid_fields:
            details["invalid_fields"] = list(current.invalid_fields)
        raise MemKBError(
            "INVALID_ARGUMENT", f"Note is unavailable with the requested visibility: {current.status_label}",
            **details,
        )

    if current.doc_type == "kit":
        result.update(_kit_result_extras(paths, current, list_entries=True))

    if section is None:
        return {**result, "body_md": current.body_text}

    headings, matches = markdown_sections(current.body_text, section.strip())
    if not matches:
        raise MemKBError(
            "INVALID_ARGUMENT", f"Section {section!r} was not found", available_headings=headings,
        )
    return {**result, "section": section.strip(), "sections": matches}
