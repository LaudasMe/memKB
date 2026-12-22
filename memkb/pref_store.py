"""Preference and candidate persistence, idempotency and USER.md rendering."""

import hashlib
import json
import re
import sqlite3
import stat
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from string import ascii_lowercase, ascii_uppercase
from unicodedata import normalize
from uuid import uuid4

from . import db
from .runtime import (
    MemKBError,
    atomic_replace_text,
    existing_path_mode,
    resolve_child_path,
    resolve_runtime_paths,
)

DATABASE = "preferences.sqlite"
VIEW_NAME = "USER.md"
VIEW_PATH = f"views/{VIEW_NAME}"
_SEQUENCE_HEADER = re.compile(rb"<!-- memkb commit sequence: ([0-9]{1,19}) -->\n")
_LOWERCASE_ENGLISH = str.maketrans(ascii_uppercase, ascii_lowercase)
_PREFERENCE_FIELDS = (
    "pref_id, statement, origin_type, source_quote, confirmation_note, version, updated_at"
)
_ACTIVE_PREFERENCES_SQL = f"""
    SELECT {_PREFERENCE_FIELDS} FROM shared_preferences
    WHERE scope = 'GLOBAL' AND status = 'ACTIVE'
    ORDER BY normalized_statement, pref_id
"""
_VIEW_META_SQL = """
    SELECT last_commit_seq, last_rendered_seq, last_error FROM view_sync_meta WHERE view_name = ?
"""

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS shared_preferences (
        pref_id TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        statement TEXT NOT NULL,
        normalized_statement TEXT NOT NULL,
        origin_type TEXT NOT NULL DEFAULT 'DIRECT'
            CHECK (origin_type IN ('DIRECT', 'CANDIDATE_CONFIRMED')),
        source_quote TEXT,
        confirmation_note TEXT,
        source_client TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('ACTIVE', 'REVOKED')),
        version INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        revoked_at TEXT
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_active_pref_unique
        ON shared_preferences(scope, normalized_statement) WHERE status = 'ACTIVE'""",
    """CREATE TABLE IF NOT EXISTS preference_statement_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        pref_id TEXT NOT NULL REFERENCES shared_preferences(pref_id),
        scope TEXT NOT NULL,
        statement TEXT NOT NULL,
        normalized_statement TEXT NOT NULL,
        pref_version INTEGER NOT NULL,
        recorded_at TEXT NOT NULL
    )""",
    """CREATE INDEX IF NOT EXISTS idx_pref_hist_norm
        ON preference_statement_history(scope, normalized_statement)""",
    """CREATE TABLE IF NOT EXISTS preference_candidates (
        candidate_id TEXT PRIMARY KEY,
        dedupe_key TEXT NOT NULL,
        scope TEXT NOT NULL,
        proposed_statement TEXT NOT NULL,
        normalized_statement TEXT NOT NULL,
        evidence_summary TEXT NOT NULL,
        source_client TEXT NOT NULL,
        source_session_ref TEXT NOT NULL DEFAULT '',
        occurrence_count INTEGER NOT NULL DEFAULT 1,
        status TEXT NOT NULL CHECK (
            status IN ('PENDING', 'ACCEPTED', 'REJECTED', 'SUPERSEDED', 'MERGED_INTO_EXISTING')
        ),
        version INTEGER NOT NULL DEFAULT 1,
        resolved_by_client TEXT,
        resolved_at TEXT,
        resolution_note TEXT,
        related_pref_id TEXT,
        resulting_pref_id TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    """CREATE INDEX IF NOT EXISTS idx_cand_status_scope
        ON preference_candidates(status, scope, updated_at DESC)""",
    """CREATE INDEX IF NOT EXISTS idx_cand_dedupe ON preference_candidates(dedupe_key, status)""",
    """CREATE TABLE IF NOT EXISTS idempotency_keys (
        request_id TEXT PRIMARY KEY,
        operation TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        outcome_status TEXT NOT NULL CHECK (outcome_status IN ('APPLIED', 'CONFLICT', 'REJECTED')),
        response_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS view_sync_meta (
        view_name TEXT PRIMARY KEY,
        last_commit_seq INTEGER NOT NULL DEFAULT 0,
        last_rendered_seq INTEGER NOT NULL DEFAULT 0,
        last_error TEXT,
        updated_at TEXT NOT NULL
    )""",
)


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def normalize_statement(text: str) -> str:
    collapsed = " ".join(normalize("NFKC", text).split())
    return collapsed.translate(_LOWERCASE_ENGLISH).rstrip("。.!！;；")


def _check_scope(scope):
    if not isinstance(scope, str):
        raise MemKBError("INVALID_ARGUMENT", "scope must be a string")
    if scope != "GLOBAL":
        raise MemKBError("UNSUPPORTED_SCOPE", "Only GLOBAL scope is supported")


def _check_text(name, value):
    if not isinstance(value, str) or not value.strip():
        raise MemKBError("INVALID_ARGUMENT", f"{name} must be a nonempty string")
    try:
        value.encode("utf-8")
    except UnicodeError as error:
        raise MemKBError("INVALID_ARGUMENT", f"{name} must be valid Unicode") from error


def initialize_schema(connection, *, view_seed=0):
    """Create the schema inside the caller's explicit write transaction."""
    for statement in _SCHEMA:
        connection.execute(statement)
    connection.execute(
        """INSERT OR IGNORE INTO view_sync_meta(view_name, last_commit_seq, updated_at)
           VALUES (?, ?, ?)""",
        (VIEW_NAME, view_seed, _now()),
    )


def initialize_preferences():
    """Explicitly create and validate the preference database."""
    paths = resolve_runtime_paths()
    with db.write_connection(paths.state_root, DATABASE) as connection:
        seed = _view_seed(paths)
        with db.write_transaction(connection):
            initialize_schema(connection, view_seed=seed)


def _active_preferences(connection):
    return [dict(row) for row in connection.execute(_ACTIVE_PREFERENCES_SQL)]


def _view_meta(rows):
    if not rows:
        raise sqlite3.DatabaseError("Missing preference view metadata")
    return dict(rows[0])


def _render_markdown(preferences):
    lines = ["# 全局偏好", ""]
    for preference in preferences:
        body = "\n  ".join(preference["statement"].splitlines())
        lines.append(f"- {body}")
    return "\n".join(lines) + "\n"


def _view_sequence(paths):
    mode = existing_path_mode(paths.state_root, VIEW_PATH)
    if mode is None:
        return None
    target = paths.state_root / VIEW_PATH
    if not stat.S_ISREG(mode) or target.is_symlink():
        raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a real view file: {target}")
    with target.open("rb") as stream:
        match = _SEQUENCE_HEADER.fullmatch(stream.readline(96))
    return int(match[1]) if match else None


def _view_seed(paths):
    with suppress(OSError, MemKBError):
        return _view_sequence(paths) or 0
    return 0


def pref_read(*, scope="GLOBAL", render_markdown=False):
    """Return the active global preferences from a read-only snapshot."""
    _check_scope(scope)
    if type(render_markdown) is not bool:
        raise MemKBError("INVALID_ARGUMENT", "render_markdown must be a boolean")
    paths = resolve_runtime_paths()
    snapshot = db.read_snapshot(
        paths.state_root, DATABASE, ((_ACTIVE_PREFERENCES_SQL, ()), (_VIEW_META_SQL, (VIEW_NAME,)))
    )
    if snapshot is None:
        preferences = []
        meta = {"last_commit_seq": 0, "last_rendered_seq": 0, "last_error": None}
    else:
        preferences, rows = snapshot
        meta = _view_meta(rows)
    try:
        disk_sequence = _view_sequence(paths)
        if disk_sequence is None:
            up_to_date = meta["last_commit_seq"] == 0 and not (paths.state_root / VIEW_PATH).exists()
        else:
            up_to_date = (
                snapshot is not None
                and disk_sequence > 0
                and disk_sequence == meta["last_commit_seq"] == meta["last_rendered_seq"]
            )
    except (OSError, MemKBError):
        up_to_date = False
    result = {
        "preferences": preferences,
        "view_sync_status": {**meta, "up_to_date": up_to_date},
    }
    if render_markdown:
        result["markdown"] = _render_markdown(preferences)
    return result


def _canonical_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _idempotent_result(connection, request_id, operation, payload, apply):
    """Persist a business outcome. The callback validates before its first mutation."""
    payload_hash = hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()
    previous = connection.execute(
        "SELECT operation, payload_hash, outcome_status, response_json FROM idempotency_keys "
        "WHERE request_id = ?",
        (request_id,),
    ).fetchone()
    if previous is not None:
        if previous["operation"] != operation or previous["payload_hash"] != payload_hash:
            raise MemKBError("IDEMPOTENCY_CONFLICT", "This request_id has a different prior request")
        return previous["outcome_status"], json.loads(previous["response_json"])
    try:
        response = apply()
        outcome = "APPLIED"
    except MemKBError as error:
        response = {"code": error.code, "message": str(error), "details": error.details}
        outcome = "REJECTED" if error.code == "INVALID_ARGUMENT" else "CONFLICT"
    connection.execute(
        """INSERT INTO idempotency_keys (
            request_id, operation, payload_hash, outcome_status, response_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?)""",
        (request_id, operation, payload_hash, outcome, _canonical_json(response), _now()),
    )
    return outcome, response


def _apply_direct(connection, payload):
    normalized = normalize_statement(payload["statement"])
    if not normalized:
        raise MemKBError("INVALID_ARGUMENT", "statement must have a nonempty normalized form")
    pref_id = payload["pref_id"]
    scope = payload["scope"]
    existing = None
    if pref_id is not None:
        existing = connection.execute(
            "SELECT * FROM shared_preferences WHERE pref_id = ? AND scope = ?",
            (pref_id, scope),
        ).fetchone()
        if existing is None:
            raise MemKBError("INVALID_ARGUMENT", f"Unknown preference: {pref_id}", pref_id=pref_id)
        if existing["version"] != payload["expected_version"]:
            raise MemKBError(
                "VERSION_CONFLICT", "The preference version has changed",
                pref_id=pref_id, current_version=existing["version"],
            )
        if existing["status"] != "ACTIVE":
            raise MemKBError(
                "REVOKED_MATCH_REQUIRES_CONFIRMATION", "The preference is revoked",
                pref_id=pref_id, current_version=existing["version"],
            )

    duplicate = connection.execute(
        """SELECT pref_id FROM shared_preferences
           WHERE scope = ? AND normalized_statement = ? AND status = 'ACTIVE'""",
        (scope, normalized),
    ).fetchone()
    if duplicate is not None and duplicate["pref_id"] != pref_id:
        raise MemKBError(
            "DUPLICATE_ACTIVE_PREFERENCE", "An active preference already has this statement",
            pref_id=duplicate["pref_id"],
        )

    now = _now()
    fields = (
        payload["statement"], normalized, payload["source_quote"],
        payload["confirmation_note"], payload["source_client"],
    )
    if existing is None:
        pref_id = f"pref_{uuid4().hex[:12]}"
        connection.execute(
            """INSERT INTO shared_preferences (
                pref_id, scope, statement, normalized_statement, source_quote, confirmation_note,
                source_client, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?)""",
            (pref_id, scope, *fields, now, now),
        )
    else:
        connection.execute(
            """INSERT INTO preference_statement_history (
                pref_id, scope, statement, normalized_statement, pref_version, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?)""",
            (pref_id, scope, existing["statement"], existing["normalized_statement"],
             existing["version"], now),
        )
        connection.execute(
            """UPDATE shared_preferences
               SET statement = ?, normalized_statement = ?, source_quote = ?,
                   confirmation_note = ?, source_client = ?, origin_type = 'DIRECT',
                   version = version + 1, updated_at = ?
               WHERE pref_id = ?""",
            (*fields, now, pref_id),
        )
    connection.execute(
        "UPDATE view_sync_meta SET last_commit_seq = last_commit_seq + 1, updated_at = ? "
        "WHERE view_name = ?",
        (now, VIEW_NAME),
    )
    row = connection.execute(
        f"SELECT {_PREFERENCE_FIELDS} FROM shared_preferences WHERE pref_id = ?", (pref_id,)
    ).fetchone()
    return {"saved": True, **dict(row)}


@dataclass(frozen=True)
class ViewSnapshot:
    sequence: int
    markdown: str


def view_snapshot(connection):
    """Capture a sequence and body from the caller's stable SQLite snapshot."""
    meta = _view_meta(connection.execute(_VIEW_META_SQL, (VIEW_NAME,)).fetchall())
    return ViewSnapshot(meta["last_commit_seq"],
                        _render_markdown(_active_preferences(connection)))


def _record_view_status(connection, sequence, warning=None):
    with db.write_transaction(connection):
        if warning is None:
            connection.execute(
                """UPDATE view_sync_meta
                   SET last_rendered_seq = ?, updated_at = ?,
                       last_error = CASE WHEN last_commit_seq <= ? THEN NULL ELSE last_error END
                   WHERE view_name = ? AND (
                       last_rendered_seq < ?
                       OR (last_rendered_seq = ? AND last_error IS NOT NULL)
                   )""",
                (sequence, _now(), sequence, VIEW_NAME, sequence, sequence),
            )
        else:
            connection.execute(
                """UPDATE view_sync_meta SET last_error = ?, updated_at = ?
                   WHERE view_name = ? AND last_commit_seq = ? AND last_rendered_seq < ?""",
                (warning, _now(), VIEW_NAME, sequence, sequence),
            )


def refresh_view(paths, snapshot):
    """Publish an already committed snapshot, returning a warning on failure."""
    try:
        with db.write_connection(paths.state_root, DATABASE, create=False) as connection:
            try:
                directory = resolve_child_path(paths.state_root, "views")
                if directory != paths.state_root / "views":
                    raise MemKBError("PATH_BOUNDARY_VIOLATION", "Expected a real views directory")
                directory.mkdir(exist_ok=True)
                disk_sequence = _view_sequence(paths)
                if disk_sequence is None or disk_sequence < snapshot.sequence:
                    header = f"<!-- memkb commit sequence: {snapshot.sequence} -->\n"
                    atomic_replace_text(paths.state_root, VIEW_PATH, header + snapshot.markdown)
                _record_view_status(connection, max(snapshot.sequence, disk_sequence or 0))
            except (OSError, UnicodeError, sqlite3.Error, MemKBError) as error:
                warning = f"Could not refresh {VIEW_PATH}: {error}"
                with suppress(OSError, sqlite3.Error, MemKBError):
                    _record_view_status(connection, snapshot.sequence, warning)
                return warning
    except (OSError, UnicodeError, sqlite3.Error, MemKBError) as error:
        return f"Could not refresh {VIEW_PATH}: {error}"
    return None


def pref_upsert_direct(
    *, request_id, statement, source_quote, source_client, scope="GLOBAL",
    pref_id=None, expected_version=None, confirmation_note=None,
):
    """Save a direct preference or replay the original business receipt."""
    _check_scope(scope)
    for name, value in (("request_id", request_id), ("statement", statement),
                        ("source_quote", source_quote)):
        _check_text(name, value)
    if confirmation_note is not None:
        _check_text("confirmation_note", confirmation_note)
    if source_client not in ("codex", "agy", "dsh", "cli"):
        raise MemKBError("INVALID_ARGUMENT", "Invalid source_client")
    if pref_id is not None:
        _check_text("pref_id", pref_id)
        if type(expected_version) is not int or expected_version < 1:
            raise MemKBError("INVALID_ARGUMENT", "expected_version must be a positive integer")
    elif expected_version is not None:
        raise MemKBError("INVALID_ARGUMENT", "expected_version requires a pref_id")
    payload = {
        "scope": scope, "statement": statement, "source_quote": source_quote,
        "source_client": source_client, "pref_id": pref_id, "expected_version": expected_version,
        "confirmation_note": confirmation_note,
    }
    paths = resolve_runtime_paths()
    with db.write_connection(paths.state_root, DATABASE) as connection:
        seed = _view_seed(paths)
        with db.write_transaction(connection):
            initialize_schema(connection, view_seed=seed)
            outcome, response = _idempotent_result(
                connection, request_id, "pref_upsert_direct", payload,
                lambda: _apply_direct(connection, payload),
            )
            if outcome == "APPLIED":
                snapshot = view_snapshot(connection)
    if outcome != "APPLIED":
        raise MemKBError(response["code"], response["message"], **response["details"])

    warning = refresh_view(paths, snapshot)
    if warning is not None:
        response["view_sync_warning"] = warning
    return response
