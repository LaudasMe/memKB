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

from . import db, kb_resources, kb_store
from .kb_parser import (
    CASE_DIRECTORY,
    FORMAL_DIRECTORIES,
    INVOCATION_MODES,
    knowledge_directories,
    INBOX,
    validate_body_against_template,
    validate_kit_asset_rel_path,
    validate_tool_entrypoint_rel_path,
)
from .runtime import (
    MemKBError,
    RuntimePaths,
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
_STAGING_NAME = re.compile(r"\.memkb-draft-[0-9a-f]{32}\.tmp")
_UNCONFIRMED_PUBLICATION = "Existing draft publication cannot be confirmed; refusing duplicate draft"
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
        raise MemKBError("INVALID_ARGUMENT", "Unsupported knowledge type")
    if payload["invocation_mode"] is not None and payload["invocation_mode"] not in INVOCATION_MODES:
        raise MemKBError("INVALID_ARGUMENT", "Unsupported invocation_mode")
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

    tool_entrypoint = payload["tool_entrypoint"]
    if tool_entrypoint is not None:
        if payload["doc_type"] != "playbook":
            raise MemKBError("INVALID_ARGUMENT", "tool_entrypoint is only allowed when doc_type is playbook")
        error = validate_tool_entrypoint_rel_path(tool_entrypoint)
        if error is not None:
            code, message = error
            raise MemKBError(code, message)
        try:
            tool_entrypoint.encode("utf-8")
        except UnicodeEncodeError:
            raise MemKBError("INVALID_ARGUMENT", "tool_entrypoint must be valid Unicode") from None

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




def _validate_body_against_vault_template(paths: RuntimePaths, payload: dict, *, pending_unwritten: bool = False):
    template_rel_path, expected = kb_resources.load_template_sections(paths, payload["doc_type"])
    check = validate_body_against_template(payload["body_md"], expected)
    if not check["ok"]:
        details = {
            "missing_sections": check["missing_sections"],
            "empty_sections": check["empty_sections"],
            "duplicate_sections": check["duplicate_sections"],
            "expected_sections": check["expected_sections"],
            "template_rel_path": template_rel_path,
            "retry_with_new_request_id": pending_unwritten,
        }
        message = f"Draft body does not match required H2 sections from {template_rel_path}"
        if pending_unwritten:
            message += "; use a new request_id after fixing the draft"
        raise MemKBError("INVALID_ARGUMENT", message, **details)


def _validate_kit_assets_for_draft(paths: RuntimePaths, payload: dict) -> list:
    if payload["doc_type"] != "kit":
        return []
    inspection = kb_resources.inspect_kit_assets(paths, tuple(payload["template_files"]), list_entries=False)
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


def _validate_tool_entrypoint_for_draft(paths: RuntimePaths, payload: dict) -> list:
    tool_entrypoint = payload.get("tool_entrypoint")
    if payload["doc_type"] != "playbook" or tool_entrypoint is None:
        return []
    inspection = kb_resources.inspect_tool_entrypoint(paths, tool_entrypoint)
    status = inspection["tool_status"]
    reason = inspection["reason"]
    if status == "blocked" or reason == "boundary_violation":
        raise MemKBError("PATH_BOUNDARY_VIOLATION", "tool_entrypoint violates the tools_root boundary")
    if reason == "root_boundary_violation":
        raise MemKBError("PATH_BOUNDARY_VIOLATION", "Configured tools_root violates the workspace boundary")
    if status == "invalid" or reason == "invalid":
        raise MemKBError("INVALID_ARGUMENT", "tool_entrypoint is invalid")
    if reason == "not_regular_file":
        raise MemKBError("INVALID_ARGUMENT", "tool_entrypoint must point to a regular file")
    if status == "found":
        return []
    return list(inspection["warnings"])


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
    files = db.database_files(paths.state_root, DRAFT_DATABASE, require_private=True)
    if files[""] is None and any(info is not None for info in files.values()):
        raise MemKBError("KB_DEGRADED", "Restore the missing draft database with its companion files")
    return files[""] is not None


def _missing_directory_error(missing):
    return MemKBError(
        "VAULT_UNAVAILABLE",
        "Restore original files in missing directories before retrying the same request ID "
        "and all original arguments: " + ", ".join(missing),
        missing_directories=list(missing),
    )


def _stored_response(row):
    """Validate persisted publication evidence before using it to decide a retry."""
    try:
        data = json.loads(row["response_json"])
        path = row["initial_rel_path"]
        if (
            not isinstance(data, dict) or not _NOTE_ID.fullmatch(row["note_id"])
            or not re.fullmatch(r"[0-9a-f]{64}", row["payload_hash"])
            or not re.fullmatch(rf"{INBOX}/[^/]+[.]md", path)
            or not row["request_id"].strip()
            or not isinstance(row["created_at"], str) or not re.match(r"^\d{4}-\d{2}-\d{2}T", row["created_at"])
        ):
            raise ValueError
        if row["write_state"] == "WRITTEN":
            if (data.get("saved") is not True or data.get("note_id") != row["note_id"]
                    or not isinstance(data.get("indexed"), bool) or not isinstance(data.get("rel_path"), str)
                    or not data["rel_path"] or data["indexed"] != row["indexed"]):
                raise ValueError
        elif row["write_state"] != "PENDING_WRITE" or row["indexed"] != 0:
            raise ValueError
        elif data:
            staging = data["staging"]
            identity = staging["identity"]
            if (not _STAGING_NAME.fullmatch(staging["name"]) or not isinstance(identity, list)
                    or len(identity) != 3 or any(type(v) is not int for v in identity[:2])
                    or not isinstance(data.get("warnings", []), list)):
                raise ValueError
        return data
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError) as error:
        raise MemKBError("KB_DEGRADED", "Invalid draft request record") from error


def check_missing_directories(paths, missing_directories, *, state_lock=None):
    """Guard repairs using the same registration that precedes publication."""
    if not missing_directories:
        return
    try:
        if not _check_database(paths):
            return
        result = db.read_snapshot(
            paths.state_root, DRAFT_DATABASE,
            (("PRAGMA quick_check", ()), ("SELECT * FROM draft_idempotency WHERE write_state != 'WRITTEN'", ())),
            state_lock=state_lock, require_private=True,
        )
        if result is None:
            raise MemKBError("KB_DEGRADED", "Draft database disappeared during repair preflight")
        integrity, rows = result
        if integrity != [{"quick_check": "ok"}]:
            raise sqlite3.DatabaseError("Draft integrity check failed")
        for row in rows:
            # Before _save_staging there can be no published link. After it,
            # even a single remaining link can be an editor-replaced original.
            if _stored_response(row):
                raise _missing_directory_error(missing_directories)
    except (sqlite3.Error, OSError, ValueError, subprocess.SubprocessError) as error:
        raise MemKBError("KB_DEGRADED", "Cannot check pending drafts before directory repair") from error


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
    for field in ("source_note", "supersedes", "invocation_mode"):
        if payload[field] is not None:
            fields[field] = payload[field]
    if payload["doc_type"] == "kit":
        fields["template_files"] = payload["template_files"]
        for field in ("file_format", "template_version"):
            if payload[field] is not None:
                fields[field] = payload[field]
    if payload["doc_type"] == "playbook" and payload["tool_entrypoint"] is not None:
        fields["tool_entrypoint"] = payload["tool_entrypoint"]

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
    if not _STAGING_NAME.fullmatch(name):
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


def _tool_configuration_changed(paths, latest_paths, payload):
    return payload["tool_entrypoint"] is not None and (
        paths.tools_root, paths.tools_root_error
    ) != (latest_paths.tools_root, latest_paths.tools_root_error)


def _publish(paths, state_fd, vault_fd, inbox_fd, name, request_id, contents, payload, warnings, *, reserved_here):
    if _target_exists(paths, vault_fd, inbox_fd, name):
        return False, paths, warnings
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
    staging = {"name": temporary, "identity": identity}
    try:
        # Reserve the actual inode before any bytes are written. On restart an
        # entry at the planned name may belong to a different file entirely.
        _save_staging(paths, request_id, staging, warnings=warnings)
        with os.fdopen(descriptor, "w", encoding="utf-8", closefd=False) as stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        latest_paths = _workspace(paths, state_fd=state_fd)
        if _tool_configuration_changed(paths, latest_paths, payload):
            try:
                latest_warnings = _validate_tool_entrypoint_for_draft(latest_paths, payload)
            except MemKBError as error:
                if reserved_here and error.code in ("PATH_BOUNDARY_VIOLATION", "INVALID_ARGUMENT"):
                    # This call reserved the row and has not linked a draft.
                    _check_database(latest_paths)
                    with db.write_connection(latest_paths.state_root, DRAFT_DATABASE, create=False) as connection:
                        with db.write_transaction(connection):
                            connection.execute(
                                "DELETE FROM draft_idempotency WHERE request_id = ? AND write_state = 'PENDING_WRITE'",
                                (request_id,),
                            )
                raise
            if latest_warnings != warnings:
                _save_staging(latest_paths, request_id, staging, warnings=latest_warnings)
                warnings = latest_warnings
        paths = latest_paths
        if _target_exists(paths, vault_fd, inbox_fd, name):
            return False, paths, warnings
        actual = os.stat(temporary, dir_fd=inbox_fd, follow_symlinks=False)
        if actual.st_nlink != 1 or _staging_identity(actual) != identity:
            raise MemKBError("PATH_BOUNDARY_VIOLATION", "Draft staging file changed before publication")
        try:
            os.link(temporary, name, src_dir_fd=inbox_fd, dst_dir_fd=inbox_fd, follow_symlinks=False)
        except FileExistsError:
            # Revalidate a racing winner before treating its path as an ordinary collision.
            _target_exists(paths, vault_fd, inbox_fd, name)
            return False, paths, warnings
        os.fsync(inbox_fd)
        return True, paths, warnings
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
        raise MemKBError("VAULT_UNAVAILABLE", _UNCONFIRMED_PUBLICATION)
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


def _has_publication_evidence(paths, row, snapshot, staging):
    """Check whether the original publication may already exist."""
    name = staging.get("name") if isinstance(staging, dict) else None
    identity = staging.get("identity") if isinstance(staging, dict) else None
    if not isinstance(name, str) or not _STAGING_NAME.fullmatch(name):
        raise MemKBError("PATH_BOUNDARY_VIOLATION", "Invalid draft staging path")
    if not isinstance(identity, list) or len(identity) != 3:
        raise MemKBError("KB_DEGRADED", "Invalid draft staging identity")
    device, inode, _ = identity
    if any((entry.device, entry.inode) == (device, inode) for entry in snapshot.notes):
        return True

    with _open_inbox(paths, missing_ok=True) as (vault_fd, inbox_fd):
        if inbox_fd is None:
            return False
        verify_directory_lock(paths.vault_root, vault_fd)
        verify_directory_lock(paths.vault_root / INBOX, inbox_fd)
        try:
            info = os.stat(name, dir_fd=inbox_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if stat.S_ISREG(info.st_mode) and _staging_identity(info) == identity and info.st_nlink > 1:
                return True

        planned = row["initial_rel_path"]
        try:
            info = os.stat(Path(planned).name, dir_fd=inbox_fd, follow_symlinks=False)
        except FileNotFoundError:
            return False
        if stat.S_ISREG(info.st_mode) and _staging_identity(info) == identity:
            return True
        # An editor can replace the original inode and lose its ID. Only a
        # complete, different note matching the current file proves a collision.
        for entry in snapshot.notes:
            note = entry.note
            if note.rel_path != planned:
                continue
            if (
                (entry.device, entry.inode, entry.mtime_ns, entry.ctime_ns, entry.size)
                != (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)
                or note.doc_id in (None, row["note_id"])
                or note.parse_error or note.missing_fields or note.invalid_fields
                or note.raw_type not in FORMAL_DIRECTORIES.values()
                or note.effective_status in ("ignored", "invalid")
                or not note.body_text.strip() or "\0" in note.body_text
            ):
                return True
            return False
        return True


def _write_or_recover(paths, state_fd, request_id, payload_hash, payload, row, stored):
    reserved_here = row is None
    snapshot = None
    staging = None
    if row is not None:
        snapshot = kb_store.scan_vault(paths, stable=True)
        paths = _workspace(paths, state_fd=state_fd)
        if snapshot.missing_directories:
            raise _missing_directory_error(snapshot.missing_directories)
        rel_path = _recovery_path(paths, snapshot, row["note_id"])
        staging = stored.get("staging")
        if rel_path is not None:
            if staging is not None:
                with _open_inbox(paths, missing_ok=True) as (vault_fd, inbox_fd):
                    if inbox_fd is not None:
                        _clean_pending_staging(paths, vault_fd, inbox_fd, staging)
            return _record_written(
                paths, request_id, row["note_id"], rel_path, warnings=stored.get("warnings")
            )
        if staging is not None and _has_publication_evidence(paths, row, snapshot, staging):
            raise MemKBError("VAULT_UNAVAILABLE", _UNCONFIRMED_PUBLICATION)

    _validate_body_against_vault_template(paths, payload, pending_unwritten=row is not None)
    draft_warnings = _validate_kit_assets_for_draft(paths, payload)
    paths = _workspace(paths, state_fd=state_fd)
    draft_warnings.extend(_validate_tool_entrypoint_for_draft(paths, payload))

    with _open_inbox(paths) as (vault_fd, inbox_fd):
        timestamp = row["created_at"] if row else _now()
        names = _candidate_names(timestamp[:10], payload["title"])
        name = Path(row["initial_rel_path"]).name if row else next(names)
        target_exists = _target_exists(paths, vault_fd, inbox_fd, name)
        if snapshot is None:
            snapshot = kb_store.scan_vault(paths, stable=True)
            latest_paths = _workspace(paths, state_fd=state_fd)
            if _tool_configuration_changed(paths, latest_paths, payload):
                draft_warnings = _validate_tool_entrypoint_for_draft(latest_paths, payload)
            paths = latest_paths
        _require_index(paths)
        while target_exists:
            name = next(names)
            target_exists = _target_exists(paths, vault_fd, inbox_fd, name)
        rel_path = f"{INBOX}/{name}"
        if reserved_here:
            row = _reserve(paths, request_id, payload_hash, timestamp, rel_path, snapshot)
        else:
            if staging is not None:
                _clean_pending_staging(paths, vault_fd, inbox_fd, staging)
            if rel_path != row["initial_rel_path"]:
                _set_path(paths, request_id, rel_path)

        note_id = row["note_id"]
        contents = _markdown(note_id, timestamp[:10], payload)
        try:
            while True:
                published, paths, draft_warnings = _publish(
                    paths, state_fd, vault_fd, inbox_fd, name, request_id, contents, payload, draft_warnings,
                    reserved_here=reserved_here,
                )
                if published:
                    break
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
    tool_entrypoint: Optional[str] = None, invocation_mode: Optional[str] = None,
    paths: Optional[RuntimePaths] = None,
) -> dict:
    """Save, recover or replay a draft request in the configured Vault."""
    payload = {
        "title": title, "doc_type": doc_type, "summary": summary, "body_md": body_md,
        "tags": tags, "sources": [] if sources is None else sources,
        "source_note": source_note, "supersedes": supersedes,
        "template_files": template_files, "file_format": file_format,
        "template_version": template_version, "tool_entrypoint": tool_entrypoint,
        "invocation_mode": invocation_mode,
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
    if doc_type == "playbook" and tool_entrypoint is not None:
        hash_payload["tool_entrypoint"] = tool_entrypoint
    if invocation_mode is not None:
        hash_payload["invocation_mode"] = invocation_mode
    canonical = json.dumps(hash_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    payload_hash = sha256(canonical.encode("utf-8")).hexdigest()

    paths = _workspace(paths)
    if doc_type == FORMAL_DIRECTORIES[CASE_DIRECTORY] and CASE_DIRECTORY not in knowledge_directories(paths.config):
        raise MemKBError("VAULT_UNAVAILABLE", "Upgrade Vault templates before saving cases")
    try:
        # A shared state lock excludes the first reservation while preflighting
        # an empty workspace. Invalid first requests leave no lock file behind.
        with db.state_access(paths.state_root, shared=True) as descriptor:
            _workspace(paths, state_fd=descriptor)
            if not _check_database(paths):
                _validate_sources(payload)
                _validate_body_against_vault_template(paths, payload)
                _validate_kit_assets_for_draft(paths, payload)
                _validate_tool_entrypoint_for_draft(paths, payload)
        # Draft lock first, then index lock only during sync. No state directory
        # lock or SQLite write transaction spans a scan or Vault file write.
        with draft_lock(paths) as state_fd:
            paths = _workspace(paths, state_fd=state_fd)
            row = _request(paths, request_id)
            response = _stored_response(row) if row is not None else None
            if row is not None:
                if row["payload_hash"] != payload_hash:
                    raise MemKBError("IDEMPOTENCY_CONFLICT", "Request ID was already used with other draft data")
                if row["write_state"] == "WRITTEN":
                    return response
                if row["write_state"] != "PENDING_WRITE" or not _NOTE_ID.fullmatch(row["note_id"]):
                    raise MemKBError("KB_DEGRADED", "The draft request cannot be recovered")
            _validate_sources(payload)
            return _write_or_recover(paths, state_fd, request_id, payload_hash, payload, row, response)
    except (sqlite3.Error, OSError, ValueError, subprocess.SubprocessError) as error:
        raise MemKBError("KB_DEGRADED", "Draft request state is unavailable") from error
