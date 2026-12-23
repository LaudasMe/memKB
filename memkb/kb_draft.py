"""Durable draft idempotency and exclusive publication of draft notes."""

import errno
import fcntl
import json
import os
import re
import sqlite3
import stat
import subprocess
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from secrets import token_hex
from typing import Optional
from unicodedata import normalize
from uuid import uuid4

from . import db, kb_store
from .kb_parser import (
    FORMAL_DIRECTORIES,
    INBOX,
    TEMPLATES_DIR,
    extract_template_h2_sections,
    parse_frontmatter,
    validate_body_against_template,
    validate_kit_asset_rel_path,
)
from .runtime import (
    MemKBError,
    RuntimePaths,
    contains_path,
    real_path,
    same_path,
    resolve_child_path,
    resolve_runtime_paths,
    resolve_vault_path,
    verify_directory_lock,
)

DRAFT_DATABASE = "draft_state.sqlite"
DRAFT_LOCK = ".draft_write.lock"
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_SCHEMA = """
    CREATE TABLE IF NOT EXISTS draft_idempotency (
        request_id TEXT PRIMARY KEY,
        payload_hash TEXT NOT NULL,
        note_id TEXT NOT NULL UNIQUE,
        initial_rel_path TEXT NOT NULL,
        write_state TEXT NOT NULL CHECK (write_state IN ('PENDING_WRITE', 'WRITTEN', 'FAILED')),
        indexed INTEGER NOT NULL DEFAULT 0,
        response_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
"""
# Sources arrive pre-redacted. These patterns catch common accidental disclosures
# without requiring citations to be URLs or storing a rejected value in an error.
_PRIVATE_SOURCE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
    r"|\b(?:https?|s?ftp)://[^\s/@]+@"
    r"|\b(?:authorization\s*:\s*)?(?:bearer|basic)\s+[\w+/=.-]{8,}"
    r"|\b(?:password|passwd|secret|api[-_ ]?key|[a-z_]*token)\s*[:=]\s*"
    r"(?!\[redacted\]|<redacted>|\*{3}|已脱敏)[^\s,;]+"
    r"|\b(?:sk-(?:proj-)?[\w-]{16,}|gh[pousr]_[\w]{16,}|AKIA[A-Z0-9]{16})\b"
    r"|\bfile://|(?:^|[\s(\[<`*\"'=:])(?:~/|\.\./|[a-z]:[/\\]|\\\\)"
    r"|(?:^|[\s(\[<`*\"'=])/(?!/)[^\s/]",
    re.IGNORECASE,
)
_NOTE_ID = re.compile(r"kb-[0-9]{8}-[0-9a-f]{6}")
_YAML_SPECIAL = re.compile(r"[\x7f-\x9f\u2028\u2029]")


def _require_text(name, value):
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise MemKBError("INVALID_ARGUMENT", f"{name} must be nonempty text without NUL characters")
    try:
        value.encode("utf-8")
    except UnicodeError as error:
        raise MemKBError("INVALID_ARGUMENT", f"{name} must be valid Unicode") from error


def _validate_shape(request_id, payload):
    _require_text("request_id", request_id)
    for field in ("title", "summary", "body_md"):
        _require_text(field, payload[field])
    if payload["doc_type"] not in FORMAL_DIRECTORIES.values():
        raise MemKBError("INVALID_ARGUMENT", "doc_type must be research, decision, playbook, concept or kit")
    tags = payload["tags"]
    if not isinstance(tags, list) or not tags:
        raise MemKBError("INVALID_ARGUMENT", "tags must be a nonempty array of strings")
    for tag in tags:
        _require_text("tag", tag)
    sources = payload["sources"]
    if not isinstance(sources, list):
        raise MemKBError("INVALID_ARGUMENT", "sources must be an array of strings")
    for source in sources:
        _require_text("source", source)
    source_note = payload["source_note"]
    if source_note is not None:
        _require_text("source_note", source_note)
    if payload["supersedes"] is not None:
        _require_text("supersedes", payload["supersedes"])

    kit_fields = (payload["template_files"], payload["file_format"], payload["template_version"])
    if payload["doc_type"] != "kit":
        if any(value is not None for value in kit_fields):
            raise MemKBError(
                "INVALID_ARGUMENT",
                "template_files, file_format and template_version are only allowed when doc_type is kit",
            )
    else:
        template_files = payload["template_files"]
        if not isinstance(template_files, list) or not template_files:
            raise MemKBError(
                "INVALID_ARGUMENT",
                "template_files must be a nonempty array of strings for kit drafts",
            )
        seen = set()
        for item in template_files:
            _require_text("template_files item", item)
            error = validate_kit_asset_rel_path(item)
            if error is not None:
                code, message = error
                raise MemKBError(code, message)
            normalized = item[:-1] if item.endswith("/") else item
            if normalized in seen:
                raise MemKBError("INVALID_ARGUMENT", "template_files must not contain duplicate paths")
            seen.add(normalized)
        if payload["file_format"] is not None:
            _require_text("file_format", payload["file_format"])
        if payload["template_version"] is not None:
            _require_text("template_version", payload["template_version"])


def initialize_schema(connection):
    """Create the draft schema using the caller's connection."""
    connection.execute(_SCHEMA)


class UninitializedDraft(db.InvalidSnapshot):
    """Raised when a draft database file exists without an initialized schema."""


_DRAFT_COLUMNS = """SELECT name, type, "notnull", pk FROM pragma_table_info('draft_idempotency')"""


def diagnose_database(paths: RuntimePaths, state_lock) -> dict:
    """Strictly read-only health check for draft_state.sqlite (subset column check)."""
    queries = [
        ("PRAGMA quick_check", ()),
        ("PRAGMA foreign_key_check", ()),
        ("SELECT name FROM sqlite_master WHERE type = 'table'", ()),
        (_DRAFT_COLUMNS, ()),
    ]
    rows = db.read_snapshot(paths.state_root, DRAFT_DATABASE, queries, state_lock=state_lock) if state_lock is not None else None
    if rows is None:
        return {"status": "missing", "reason": "created on first use"}
    integrity, foreign_keys, existing_tables, columns = rows
    if (
        integrity != [{"quick_check": "ok"}] or foreign_keys
        or "draft_idempotency" not in {row["name"] for row in existing_tables}
    ):
        raise sqlite3.DatabaseError(f"Database integrity or schema check failed: {DRAFT_DATABASE}")
    with closing(sqlite3.connect(":memory:")) as schema:
        initialize_schema(schema)
        expected = set(schema.execute(_DRAFT_COLUMNS))
    if not expected.issubset(tuple(row.values()) for row in columns):
        raise sqlite3.DatabaseError(f"Database schema check failed: {DRAFT_DATABASE}")
    return {"status": "ready"}


def validate_snapshot(connection: sqlite3.Connection) -> None:
    """Strictly validate an immutable draft database snapshot for backup/restore."""
    if not connection.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
        raise UninitializedDraft("Draft store exists without an initialized schema")
    with closing(sqlite3.connect(":memory:")) as schema:
        initialize_schema(schema)
        expected = schema.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall()
    if (
        connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]
        or connection.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall() != expected
    ):
        raise db.InvalidSnapshot("Draft database integrity or schema check failed")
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
            raise db.InvalidSnapshot(f"Invalid draft request row: {request!r}") from error


def load_template_sections(paths: RuntimePaths, doc_type: str):
    """Safely read _templates/<doc_type>.md and extract required H2 headings (shared with doctor)."""
    template_rel_path = f"{TEMPLATES_DIR}/{doc_type}.md"
    try:
        templates_real = resolve_vault_path(paths, TEMPLATES_DIR)
        template_real = resolve_vault_path(paths, template_rel_path)
    except MemKBError as error:
        raise MemKBError(
            "PATH_BOUNDARY_VIOLATION",
            f"Template path escapes the Vault boundary: {template_rel_path}",
            template_rel_path=template_rel_path,
        ) from error
    if same_path(templates_real, template_real) or not contains_path(templates_real, template_real):
        raise MemKBError(
            "PATH_BOUNDARY_VIOLATION",
            f"Template path must stay inside {TEMPLATES_DIR}/: {template_rel_path}",
            template_rel_path=template_rel_path,
        )

    vault_real = real_path(paths.vault_root)
    with ExitStack() as stack:
        try:
            vault_fd = os.open(vault_real, _DIRECTORY_FLAGS)
            stack.callback(os.close, vault_fd)
        except OSError as error:
            raise MemKBError(
                "VAULT_UNAVAILABLE",
                f"Cannot open Vault root for template check: {template_rel_path}",
                template_rel_path=template_rel_path,
                reason="vault_unreadable",
            ) from error
        try:
            templates_fd = os.open(TEMPLATES_DIR, _DIRECTORY_FLAGS, dir_fd=vault_fd)
            stack.callback(os.close, templates_fd)
        except FileNotFoundError as error:
            raise MemKBError(
                "VAULT_UNAVAILABLE",
                f"Template directory is missing: {TEMPLATES_DIR}/",
                template_rel_path=template_rel_path,
                reason="template_missing",
            ) from error
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise MemKBError(
                    "PATH_BOUNDARY_VIOLATION",
                    f"Template directory must not be a symbolic link: {TEMPLATES_DIR}/",
                    template_rel_path=template_rel_path,
                ) from error
            raise MemKBError(
                "VAULT_UNAVAILABLE",
                f"Template directory is unreadable: {TEMPLATES_DIR}/",
                template_rel_path=template_rel_path,
                reason="template_unreadable",
            ) from error
        try:
            descriptor = os.open(
                f"{doc_type}.md",
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=templates_fd,
            )
            stack.callback(os.close, descriptor)
        except FileNotFoundError as error:
            raise MemKBError(
                "VAULT_UNAVAILABLE",
                f"Template file is missing: {template_rel_path}",
                template_rel_path=template_rel_path,
                reason="template_missing",
            ) from error
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise MemKBError(
                    "PATH_BOUNDARY_VIOLATION",
                    f"Template file must not be a symbolic link: {template_rel_path}",
                    template_rel_path=template_rel_path,
                ) from error
            raise MemKBError(
                "VAULT_UNAVAILABLE",
                f"Template file is unreadable: {template_rel_path}",
                template_rel_path=template_rel_path,
                reason="template_unreadable",
            ) from error
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise MemKBError(
                "VAULT_UNAVAILABLE",
                f"Template must be a regular file: {template_rel_path}",
                template_rel_path=template_rel_path,
                reason="template_not_regular_file",
            )
        try:
            with open(descriptor, "rb", closefd=False) as stream:
                raw = stream.read()
        except OSError as error:
            raise MemKBError(
                "VAULT_UNAVAILABLE",
                f"Template file is unreadable: {template_rel_path}",
                template_rel_path=template_rel_path,
                reason="template_unreadable",
            ) from error

    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise MemKBError(
            "VAULT_UNAVAILABLE",
            f"Template is not valid UTF-8: {template_rel_path}",
            template_rel_path=template_rel_path,
            reason="template_invalid_utf8",
        ) from error

    parsed = parse_frontmatter(text)
    if parsed.parse_error:
        raise MemKBError(
            "VAULT_UNAVAILABLE",
            f"Template Frontmatter is invalid: {template_rel_path}",
            template_rel_path=template_rel_path,
            reason="template_frontmatter_invalid",
        )
    expected, duplicates = extract_template_h2_sections(parsed.body)
    if duplicates:
        raise MemKBError(
            "VAULT_UNAVAILABLE",
            f"Template defines duplicate required H2 sections: {template_rel_path}",
            template_rel_path=template_rel_path,
            reason="duplicate_template_sections",
            duplicate_template_sections=list(duplicates),
        )
    if not expected:
        raise MemKBError(
            "VAULT_UNAVAILABLE",
            f"Template has no valid H2 sections: {template_rel_path}",
            template_rel_path=template_rel_path,
            reason="template_has_no_h2_sections",
        )
    return template_rel_path, expected


def _validate_body_against_vault_template(paths: RuntimePaths, payload: dict, *, pending_unwritten: bool = False):
    template_rel_path, expected = load_template_sections(paths, payload["doc_type"])
    check = validate_body_against_template(payload["body_md"], expected)
    if not check["ok"]:
        details = {
            "missing_sections": check["missing_sections"],
            "empty_sections": check["empty_sections"],
            "duplicate_sections": check["duplicate_sections"],
            "expected_sections": check["expected_sections"],
            "template_rel_path": template_rel_path,
        }
        message = f"Draft body does not match required H2 sections from {template_rel_path}"
        if pending_unwritten:
            details["retry_with_new_request_id"] = True
            message += "; use a new request_id after fixing the draft"
        raise MemKBError("INVALID_ARGUMENT", message, **details)


def _validate_kit_assets_for_draft(paths: RuntimePaths, payload: dict) -> list:
    if payload["doc_type"] != "kit":
        return []
    inspection = kb_store.inspect_kit_assets(paths, tuple(payload["template_files"]), list_entries=False)
    if inspection["blocked_asset_count"] > 0:
        raise MemKBError(
            "PATH_BOUNDARY_VIOLATION",
            "template_files contains a path outside _assets/",
        )
    warnings = []
    if inspection["has_missing_or_empty"]:
        warnings.append("TEMPLATE_ASSET_NOT_FOUND")
    if inspection["has_type_mismatch"]:
        warnings.append("TEMPLATE_ASSET_TYPE_MISMATCH")
    return warnings


def _validate_sources(payload):
    if not payload["sources"] and payload["source_note"] is None:
        raise MemKBError("INVALID_ARGUMENT", "source_note must explain why sources are empty")
    for source in (*payload["sources"], payload["source_note"] or ""):
        if _PRIVATE_SOURCE.search(source):
            raise MemKBError("INVALID_ARGUMENT", "Remove private paths or credentials from the source")


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _workspace(paths, *, state_fd=None, allow_restore=False):
    current = resolve_runtime_paths(state_lock=state_fd, allow_restore=allow_restore)
    if paths is not None and current != paths:
        raise MemKBError("CONFIG_CONFLICT", "Workspace changed during draft access")
    if current.config is None:
        raise MemKBError("CONFIG_CONFLICT", "Initialize the workspace before saving a draft")
    return current


def _private_file(root, name):
    resolve_child_path(root, name)
    try:
        info = (root / name).lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a private regular file: {root / name}")
    return True


@contextmanager
def draft_lock(paths, *, allow_restore=False):
    """Acquire the exclusive draft lock and yield the verified state directory fd."""
    root = paths.state_root
    with ExitStack() as stack:
        directory = os.open(root, _DIRECTORY_FLAGS)
        stack.callback(os.close, directory)
        verify_directory_lock(root, directory)
        _private_file(root, DRAFT_LOCK)
        flags = os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            descriptor = os.open(DRAFT_LOCK, flags, 0o600, dir_fd=directory)
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise MemKBError("PATH_BOUNDARY_VIOLATION", "Draft lock must be a regular file") from error
            raise
        stack.callback(os.close, descriptor)
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise MemKBError("PATH_BOUNDARY_VIOLATION", "Draft lock must be a private regular file")
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        if not os.path.samestat(info, os.stat(DRAFT_LOCK, dir_fd=directory, follow_symlinks=False)):
            raise MemKBError("PATH_BOUNDARY_VIOLATION", "Draft lock changed while acquiring it")
        _workspace(paths, state_fd=directory, allow_restore=allow_restore)
        yield directory


def _check_database(paths):
    exists = _private_file(paths.state_root, DRAFT_DATABASE)
    for suffix in ("-wal", "-shm", "-journal"):
        _private_file(paths.state_root, DRAFT_DATABASE + suffix)
    return exists


def _request(paths, request_id):
    _check_database(paths)
    try:
        result = db.read_snapshot(
            paths.state_root, DRAFT_DATABASE,
            (("SELECT * FROM draft_idempotency WHERE request_id = ?", (request_id,)),),
        )
    except sqlite3.OperationalError as error:
        if str(error) != "no such table: draft_idempotency":
            raise
        # The process may have created the SQLite file before its first commit.
        return None
    if result is None:
        return None
    rows, = result
    return rows[0] if rows else None


def _reserve(paths, request_id, payload_hash, timestamp, rel_path, snapshot):
    vault_ids = {entry.note.doc_id for entry in snapshot.notes}
    vault_ids.update(note_id for entry in snapshot.notes for note_id in entry.unverified_ids)
    _check_database(paths)
    with db.write_connection(paths.state_root, DRAFT_DATABASE) as connection:
        with db.write_transaction(connection):
            initialize_schema(connection)
            while True:
                note_id = f"kb-{timestamp[:10].replace('-', '')}-{uuid4().hex[:6]}"
                if note_id not in vault_ids and connection.execute(
                    "SELECT 1 FROM draft_idempotency WHERE note_id = ?", (note_id,)
                ).fetchone() is None:
                    break
            connection.execute(
                """INSERT INTO draft_idempotency
                   (request_id, payload_hash, note_id, initial_rel_path, write_state, created_at, updated_at)
                   VALUES (?, ?, ?, ?, 'PENDING_WRITE', ?, ?)""",
                (request_id, payload_hash, note_id, rel_path, timestamp, timestamp),
            )
        return connection.execute(
            "SELECT * FROM draft_idempotency WHERE request_id = ?", (request_id,)
        ).fetchone()


def _set_path(paths, request_id, rel_path):
    _check_database(paths)
    with db.write_connection(paths.state_root, DRAFT_DATABASE, create=False) as connection:
        with db.write_transaction(connection):
            connection.execute(
                """UPDATE draft_idempotency SET initial_rel_path = ?, updated_at = ?
                   WHERE request_id = ? AND write_state = 'PENDING_WRITE'""",
                (rel_path, _now(), request_id),
            )


def _save_staging(paths, request_id, staging, warnings=None):
    _check_database(paths)
    stored = {"staging": staging}
    if warnings:
        stored["warnings"] = list(warnings)
    with db.write_connection(paths.state_root, DRAFT_DATABASE, create=False) as connection:
        with db.write_transaction(connection):
            connection.execute(
                """UPDATE draft_idempotency SET response_json = ?
                   WHERE request_id = ? AND write_state = 'PENDING_WRITE'""",
                (json.dumps(stored), request_id),
            )


def _save_receipt(paths, request_id, receipt):
    _check_database(paths)
    with db.write_connection(paths.state_root, DRAFT_DATABASE, create=False) as connection:
        with db.write_transaction(connection):
            connection.execute(
                """UPDATE draft_idempotency
                   SET write_state = 'WRITTEN', indexed = ?, response_json = ?, updated_at = ?
                   WHERE request_id = ?""",
                (int(receipt["indexed"]), json.dumps(receipt), _now(), request_id),
            )


def _require_index(paths):
    report = kb_store.diagnose_index(paths)
    if report["status"] == "error":
        raise MemKBError(report["code"], report["message"])
    if report["status"] == "missing":
        # A missing derived index is normal. Check support without writing a cache.
        try:
            with closing(sqlite3.connect(":memory:")) as connection:
                connection.execute("CREATE VIRTUAL TABLE probe USING fts5(body, tokenize='trigram')")
        except sqlite3.Error as error:
            raise MemKBError("KB_DEGRADED", "Knowledge index requires FTS5 with trigram support") from error


@contextmanager
def _open_inbox(paths, *, missing_ok=False):
    with ExitStack() as stack:
        resolve_vault_path(paths, INBOX)
        try:
            vault_fd = os.open(paths.vault_root, _DIRECTORY_FLAGS)
            stack.callback(os.close, vault_fd)
            try:
                inbox_fd = os.open(INBOX, _DIRECTORY_FLAGS, dir_fd=vault_fd)
            except FileNotFoundError:
                if not missing_ok:
                    raise
                inbox_fd = None
            else:
                stack.callback(os.close, inbox_fd)
        except OSError as error:
            if error.errno in (errno.ELOOP, errno.ENOTDIR):
                raise MemKBError("PATH_BOUNDARY_VIOLATION", "The inbox must be a real directory") from error
            raise MemKBError("VAULT_UNAVAILABLE", "Cannot open the Vault inbox") from error
        yield vault_fd, inbox_fd


def _target_exists(paths, vault_fd, inbox_fd, name):
    if Path(name).name != name or not name.endswith(".md"):
        raise MemKBError("PATH_BOUNDARY_VIOLATION", "Draft path must be a Markdown file in the inbox")
    verify_directory_lock(paths.vault_root, vault_fd)
    verify_directory_lock(paths.vault_root / INBOX, inbox_fd)
    resolve_vault_path(paths, Path(INBOX) / name, within_inbox=True)
    try:
        info = os.stat(name, dir_fd=inbox_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode):
        raise MemKBError("PATH_BOUNDARY_VIOLATION", "Draft target must be a regular file")
    return True


def _candidate_names(date, title):
    slug = re.sub(r"[^\w-]+", "-", normalize("NFKC", title)).strip("-_")[:40] or "draft"
    stem = f"{date}-{slug}"
    yield f"{stem}.md"
    number = 2
    while True:
        yield f"{stem}-{number}.md"
        number += 1


def _markdown(note_id, date, payload):
    fields = {
        "id": note_id, "title": payload["title"], "type": payload["doc_type"],
        "status": "draft", "tags": payload["tags"], "updated_at": date,
        "summary": payload["summary"], "sources": payload["sources"],
    }
    for field in ("source_note", "supersedes"):
        if payload[field] is not None:
            fields[field] = payload[field]
    if payload["doc_type"] == "kit":
        fields["template_files"] = payload["template_files"]
        for field in ("file_format", "template_version"):
            if payload[field] is not None:
                fields[field] = payload[field]

    lines = ["---"]
    for key, value in fields.items():
        encoded = _YAML_SPECIAL.sub(
            lambda match: f"\\u{ord(match[0]):04x}", json.dumps(value, ensure_ascii=False)
        )
        lines.append(f"{key}: {encoded}")
    lines.extend(("---", payload["body_md"]))
    return "\n".join(lines)


def _staging_identity(info):
    # Birth time on macOS detects a replacement even if its inode number is reused.
    return [info.st_dev, info.st_ino, getattr(info, "st_birthtime", None)]


def _remove_temporary(inbox_fd, name, identity):
    if not re.fullmatch(r"\.memkb-draft-[0-9a-f]{32}\.tmp", name):
        raise MemKBError("PATH_BOUNDARY_VIOLATION", "Invalid draft staging path")
    try:
        info = os.stat(name, dir_fd=inbox_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if stat.S_ISREG(info.st_mode) and _staging_identity(info) == identity:
        os.unlink(name, dir_fd=inbox_fd)


def _clean_pending_staging(paths, vault_fd, inbox_fd, staging):
    verify_directory_lock(paths.vault_root, vault_fd)
    verify_directory_lock(paths.vault_root / INBOX, inbox_fd)
    _remove_temporary(inbox_fd, staging["name"], staging["identity"])


def _publish(paths, state_fd, vault_fd, inbox_fd, name, request_id, contents, warnings=None):
    if _target_exists(paths, vault_fd, inbox_fd, name):
        return False
    while True:
        temporary = f".memkb-draft-{token_hex(16)}.tmp"
        try:
            descriptor = os.open(
                temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=inbox_fd
            )
        except FileExistsError:
            continue
        break
    identity = _staging_identity(os.fstat(descriptor))
    try:
        # Reserve the actual inode before any bytes are written. On restart an
        # entry at the planned name may belong to a different file entirely.
        _save_staging(paths, request_id, {"name": temporary, "identity": identity}, warnings=warnings)
        with os.fdopen(descriptor, "w", encoding="utf-8", closefd=False) as stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        _workspace(paths, state_fd=state_fd)
        if _target_exists(paths, vault_fd, inbox_fd, name):
            return False
        actual = os.stat(temporary, dir_fd=inbox_fd, follow_symlinks=False)
        if actual.st_nlink != 1 or _staging_identity(actual) != identity:
            raise MemKBError("PATH_BOUNDARY_VIOLATION", "Draft staging file changed before publication")
        try:
            os.link(temporary, name, src_dir_fd=inbox_fd, dst_dir_fd=inbox_fd, follow_symlinks=False)
        except FileExistsError:
            # Revalidate a racing winner before treating its path as an ordinary collision.
            _target_exists(paths, vault_fd, inbox_fd, name)
            return False
        os.fsync(inbox_fd)
        return True
    finally:
        try:
            _remove_temporary(inbox_fd, temporary, identity)
        finally:
            os.close(descriptor)


def _record_written(paths, request_id, note_id, rel_path, warnings=None):
    receipt = {
        "saved": True, "note_id": note_id, "rel_path": rel_path, "indexed": False,
        "warning": "Knowledge index synchronization has not been confirmed",
    }
    if warnings:
        receipt["warnings"] = list(warnings)
    _save_receipt(paths, request_id, receipt)
    try:
        snapshot = kb_store.sync_index(paths=paths)
        if any(entry.note.doc_id == note_id for entry in snapshot.notes):
            receipt["indexed"] = True
            del receipt["warning"]
        else:
            receipt["warning"] = "Saved note was absent during index synchronization"
    except MemKBError as error:
        receipt["warning"] = f"Knowledge index synchronization failed ({error.code})"
    _save_receipt(paths, request_id, receipt)
    return receipt


def _recovery_path(paths, snapshot, note_id):
    matches = [entry.note for entry in snapshot.notes if entry.note.doc_id == note_id]
    if len(matches) > 1:
        raise MemKBError(
            "DUPLICATE_NOTE_ID", f"Multiple notes use ID {note_id!r}",
            paths=sorted(note.rel_path for note in matches),
        )
    if any(note_id in entry.unverified_ids for entry in snapshot.notes):
        raise MemKBError("VAULT_UNAVAILABLE", "Existing draft metadata could not be verified")
    if not matches:
        return None
    match, = matches
    note = kb_store.read_note(paths, match.rel_path).note
    if (
        note.doc_id != note_id or note.rel_path != match.rel_path
        or note.parse_error or note.missing_fields or note.invalid_fields
        or note.raw_type not in FORMAL_DIRECTORIES.values()
        or note.effective_status in ("ignored", "invalid")
        or not note.body_text.strip() or "\0" in note.body_text
    ):
        raise MemKBError("VAULT_UNAVAILABLE", "Existing draft is incomplete, so its save cannot be confirmed")
    return note.rel_path


def _write_or_recover(paths, state_fd, request_id, payload_hash, payload, row):
    snapshot = None
    staging = None
    if row is not None:
        snapshot = kb_store.scan_vault(paths, stable=True)
        _workspace(paths, state_fd=state_fd)
        rel_path = _recovery_path(paths, snapshot, row["note_id"])
        stored = json.loads(row["response_json"])
        staging = stored.get("staging")
        if rel_path is not None:
            if staging is not None:
                with _open_inbox(paths, missing_ok=True) as (vault_fd, inbox_fd):
                    if inbox_fd is not None:
                        _clean_pending_staging(paths, vault_fd, inbox_fd, staging)
            return _record_written(
                paths, request_id, row["note_id"], rel_path, warnings=stored.get("warnings")
            )

    _validate_body_against_vault_template(paths, payload, pending_unwritten=row is not None)
    draft_warnings = _validate_kit_assets_for_draft(paths, payload)

    with _open_inbox(paths) as (vault_fd, inbox_fd):
        timestamp = row["created_at"] if row else _now()
        names = _candidate_names(timestamp[:10], payload["title"])
        name = Path(row["initial_rel_path"]).name if row else next(names)
        target_exists = _target_exists(paths, vault_fd, inbox_fd, name)
        if snapshot is None:
            snapshot = kb_store.scan_vault(paths, stable=True)
            _workspace(paths, state_fd=state_fd)
        _require_index(paths)
        while target_exists:
            name = next(names)
            target_exists = _target_exists(paths, vault_fd, inbox_fd, name)
        rel_path = f"{INBOX}/{name}"
        if row is None:
            row = _reserve(paths, request_id, payload_hash, timestamp, rel_path, snapshot)
        else:
            if staging is not None:
                _clean_pending_staging(paths, vault_fd, inbox_fd, staging)
            if rel_path != row["initial_rel_path"]:
                _set_path(paths, request_id, rel_path)

        note_id = row["note_id"]
        contents = _markdown(note_id, timestamp[:10], payload)
        try:
            while not _publish(
                paths, state_fd, vault_fd, inbox_fd, name, request_id, contents, warnings=draft_warnings
            ):
                name = next(names)
                while _target_exists(paths, vault_fd, inbox_fd, name):
                    name = next(names)
                rel_path = f"{INBOX}/{name}"
                _set_path(paths, request_id, rel_path)
        except OSError as error:
            raise MemKBError("VAULT_UNAVAILABLE", "Could not publish draft in the Vault inbox") from error
    return _record_written(paths, request_id, note_id, rel_path, warnings=draft_warnings)


def kb_write_draft(
    *, request_id: str, title: str, doc_type: str, summary: str, body_md: str,
    tags: list, sources: Optional[list] = None, source_note: Optional[str] = None,
    supersedes: Optional[str] = None, template_files: Optional[list] = None,
    file_format: Optional[str] = None, template_version: Optional[str] = None,
    paths: Optional[RuntimePaths] = None,
) -> dict:
    """Save, recover or replay a draft request in the configured Vault."""
    payload = {
        "title": title, "doc_type": doc_type, "summary": summary, "body_md": body_md,
        "tags": tags, "sources": [] if sources is None else sources,
        "source_note": source_note, "supersedes": supersedes,
        "template_files": template_files, "file_format": file_format,
        "template_version": template_version,
    }
    _validate_shape(request_id, payload)
    hash_payload = {
        key: payload[key]
        for key in ("title", "doc_type", "summary", "body_md", "tags", "sources", "source_note", "supersedes")
    }
    if doc_type == "kit":
        hash_payload["template_files"] = template_files
        hash_payload["file_format"] = file_format
        hash_payload["template_version"] = template_version
    canonical = json.dumps(hash_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    payload_hash = sha256(canonical.encode("utf-8")).hexdigest()

    paths = _workspace(paths)
    try:
        if not _check_database(paths):
            _validate_sources(payload)
            _validate_body_against_vault_template(paths, payload)
            _validate_kit_assets_for_draft(paths, payload)
        # Draft lock first, then index lock only during sync. No state directory
        # lock or SQLite write transaction spans a scan or Vault file write.
        with draft_lock(paths) as state_fd:
            row = _request(paths, request_id)
            if row is not None:
                if row["payload_hash"] != payload_hash:
                    raise MemKBError("IDEMPOTENCY_CONFLICT", "Request ID was already used with other draft data")
                if row["write_state"] == "WRITTEN":
                    return json.loads(row["response_json"])
                if row["write_state"] != "PENDING_WRITE" or not _NOTE_ID.fullmatch(row["note_id"]):
                    raise MemKBError("KB_DEGRADED", "The draft request cannot be recovered")
            _validate_sources(payload)
            return _write_or_recover(paths, state_fd, request_id, payload_hash, payload, row)
    except (sqlite3.Error, OSError, ValueError, subprocess.SubprocessError) as error:
        raise MemKBError("KB_DEGRADED", "Draft request state is unavailable") from error
