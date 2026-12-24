"""Preference and candidate persistence, idempotency and USER.md rendering."""

import base64
import hashlib
import json
import re
import sqlite3
import stat
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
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
_CANDIDATE_STATUSES = ("PENDING", "ACCEPTED", "REJECTED", "SUPERSEDED", "MERGED_INTO_EXISTING")
_CANDIDATE_ID = re.compile(r"cand_[0-9a-f]{12}")
_CURSOR_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z")
_SENSITIVE_EVIDENCE = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"
    r"|(?<![\w/])(?:file://)?(?:/(?:Users|home)/[^/\s]+|/root/|~/[^/\s]+)"
    r"|\b[A-Z]:[\\/]Users[\\/][^\\/\s]+"
    r"|\b(?:gh[pousr]_|github_pat_|xox[baprs]-|sk-(?:proj|svcacct|admin)-)[A-Za-z0-9_-]+"
    r'|\b[a-z][a-z0-9+.-]*://[^\s/:@]+:[^\s/@]+@',
    re.IGNORECASE,
)
_EVIDENCE_CREDENTIAL = re.compile(
    r"""(?<![\w])(?:password|passwd|passphrase|api[-_ ]?key|(?:access|refresh|auth)[-_ ]?token"""
    r"""|client[-_ ]?secret|secret[-_ ]?key|secret|authorization)["']?\s*[:=][ \t]*"""
    r"""(?:(?:Bearer|Basic)[ \t]+)?"""
    r"""("[^"\r\n]+"|'[^'\r\n]+'|[^\s"',;，；]+)""",
    re.IGNORECASE,
)
_REDACTED_VALUE = re.compile(r"(?:\[redacted\]|<redacted>|redacted|\*+|\$\{\w+\}|\$\w+)", re.IGNORECASE)
_PENDING_CANDIDATES_SQL = """
    SELECT COUNT(*) AS total_pending, MIN(created_at) AS oldest_pending
    FROM preference_candidates WHERE scope = ? AND status = 'PENDING'
"""
# Share the revoked match predicate between candidate hints and write-time checks.
_MATCHING_HISTORY_SQL = """
    h.pref_id = p.pref_id AND h.scope = c.scope
    AND h.normalized_statement = c.normalized_statement
"""
_REVOKED_MATCH_SQL = f"""
    p.scope = c.scope AND p.status = 'REVOKED' AND (
        p.pref_id = c.related_pref_id OR p.normalized_statement = c.normalized_statement
        OR EXISTS (
            SELECT 1 FROM preference_statement_history AS h
            WHERE {_MATCHING_HISTORY_SQL}
        )
    )
"""
_REVOKED_STATEMENTS_SQL = f"""
    WITH c(scope, normalized_statement, related_pref_id) AS (VALUES (?, ?, NULL)),
    matched AS (
        SELECT p.* FROM shared_preferences AS p, c WHERE {_REVOKED_MATCH_SQL}
    )
    SELECT p.pref_id, p.version, p.revoked_at, p.statement AS matched_statement
    FROM matched AS p, c WHERE p.normalized_statement = c.normalized_statement
    UNION
    SELECT p.pref_id, p.version, p.revoked_at, h.statement
    FROM matched AS p, c, preference_statement_history AS h WHERE {_MATCHING_HISTORY_SQL}
    ORDER BY pref_id, matched_statement
"""
_CANDIDATE_HINT_FIELDS = f"""
    (SELECT pref_id FROM shared_preferences AS p
     WHERE p.scope = c.scope AND p.normalized_statement = c.normalized_statement
       AND p.status = 'ACTIVE') AS active_pref_id,
    (SELECT pref_id FROM (
         SELECT p.pref_id, p.pref_id IS NOT c.related_pref_id AS inferred_match
         FROM shared_preferences AS p WHERE {_REVOKED_MATCH_SQL}
     ) ORDER BY inferred_match, pref_id LIMIT 1) AS revoked_pref_id,
    (SELECT candidate_id FROM preference_candidates AS r
     WHERE r.dedupe_key = c.dedupe_key AND r.scope = c.scope
       AND r.normalized_statement = c.normalized_statement AND r.status = 'REJECTED'
       AND r.candidate_id <> c.candidate_id
     ORDER BY r.updated_at DESC, r.candidate_id DESC LIMIT 1) AS rejected_candidate_id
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
_PURGE_REQUESTS = "purged_preference_requests"
_PURGE_PROGRESS = "preference_purge_progress"
_PURGE_TABLES = {_PURGE_REQUESTS, _PURGE_PROGRESS}
_PURGE_SCHEMA = (
    f"""CREATE TABLE IF NOT EXISTS {_PURGE_REQUESTS} (
        request_digest TEXT NOT NULL PRIMARY KEY
    )""",
    f"""CREATE TABLE IF NOT EXISTS {_PURGE_PROGRESS} (
        target_digest TEXT NOT NULL PRIMARY KEY,
        next_step TEXT NOT NULL CHECK (next_step IN ('view', 'vacuum', 'wal')),
        history INTEGER NOT NULL,
        candidates INTEGER NOT NULL,
        receipts INTEGER NOT NULL
    )""",
)


def _purge_digest(kind, value):
    return hashlib.sha256(f"memkb:purge:{kind}\0{value}".encode("utf-8")).hexdigest()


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


def _check_text(name, value, *, allow_empty=False):
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        requirement = "a string" if allow_empty else "a nonempty string"
        raise MemKBError("INVALID_ARGUMENT", f"{name} must be {requirement}")
    try:
        value.encode("utf-8")
    except UnicodeError as error:
        raise MemKBError("INVALID_ARGUMENT", f"{name} must be valid Unicode") from error


def _check_version(name, value):
    if type(value) is not int or value < 1:
        raise MemKBError("INVALID_ARGUMENT", f"{name} must be a positive integer")


def _check_client(name, value):
    if value not in ("codex", "agy", "dsh", "cli"):
        raise MemKBError("INVALID_ARGUMENT", f"Invalid {name}")


def _normalized_statement(name, statement):
    normalized = normalize_statement(statement)
    if not normalized:
        raise MemKBError("INVALID_ARGUMENT", f"{name} must have a nonempty normalized form")
    return normalized


def initialize_schema(connection, *, view_seed=0):
    """Create the schema inside the caller's explicit write transaction."""
    for statement in (*_SCHEMA, *_PURGE_SCHEMA):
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


def check_preferences():
    """Create a missing store and verify the existing preference schema and write access."""
    paths = resolve_runtime_paths()
    with db.state_access(paths.state_root, create=True) as descriptor:
        exists = existing_path_mode(paths.state_root, DATABASE) is not None
        with db.write_connection(paths.state_root, DATABASE, create=not exists, state_lock=descriptor) as connection:
            with db.write_transaction(connection):
                if not exists:
                    initialize_schema(connection, view_seed=_view_seed(paths))
                validate_database(connection)


def validate_database(connection):
    """Check the preference schema and integrity of an open SQLite snapshot."""
    # Generate the startup check from the same schema as a new workspace.
    objects_sql = "SELECT type, name, tbl_name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
    columns_sql = """
        SELECT m.name, p.name, p.type, p."notnull", p.pk
        FROM sqlite_master AS m JOIN pragma_table_info(m.name) AS p
        WHERE m.type = 'table' AND m.name NOT LIKE 'sqlite_%'
    """
    with closing(sqlite3.connect(":memory:")) as expected:
        initialize_schema(expected)
        required_objects = set(expected.execute(objects_sql))
        required_columns = set(expected.execute(columns_sql))
    existing_objects = set(map(tuple, connection.execute(objects_sql)))
    if not any(name in _PURGE_TABLES for _, name, _ in existing_objects):
        # Story 5.1 backups and live stores predate the optional purge tables.
        required_objects = {row for row in required_objects if row[2] not in _PURGE_TABLES}
        required_columns = {row for row in required_columns if row[0] not in _PURGE_TABLES}
    required_tables = {name for kind, name, _ in required_objects if kind == "table"}
    if [row[0] for row in connection.execute("PRAGMA quick_check")] != ["ok"]:
        raise sqlite3.DatabaseError("Preference database failed its integrity check")
    if (
        not required_objects.issubset(existing_objects)
        or not required_columns.issubset(map(tuple, connection.execute(columns_sql)))
        or connection.execute(_VIEW_META_SQL, (VIEW_NAME,)).fetchone() is None
    ):
        raise sqlite3.DatabaseError("Preference database has an incomplete schema")
    for row in connection.execute("SELECT tbl_name FROM sqlite_master WHERE type = 'trigger'"):
        if row[0].lower() in required_tables:
            raise sqlite3.DatabaseError("Preference database contains an unexpected trigger")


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


def validate_pref_id(pref_id):
    """Validate a preference identifier using the standard nonempty Unicode check."""
    _check_text("pref_id", pref_id)


_SNAPSHOT_TABLES = (
    "shared_preferences",
    "preference_statement_history",
    "preference_candidates",
    "idempotency_keys",
    "view_sync_meta",
)
_DIAGNOSIS_TABLES = frozenset(_SNAPSHOT_TABLES)


def diagnose_database(paths, state_lock) -> dict:
    """Strictly read-only health check for preferences.sqlite (never creates files)."""
    queries = [
        ("PRAGMA quick_check", ()),
        ("PRAGMA foreign_key_check", ()),
        ("SELECT name FROM sqlite_master WHERE type = 'table'", ()),
    ]
    rows = db.read_snapshot(paths.state_root, DATABASE, queries, state_lock=state_lock) if state_lock is not None else None
    if rows is None:
        return {"status": "missing", "reason": "created on first use"}
    integrity, foreign_keys, existing_tables = rows
    if (
        integrity != [{"quick_check": "ok"}] or foreign_keys
        or not _DIAGNOSIS_TABLES.issubset(row["name"] for row in existing_tables)
    ):
        raise sqlite3.DatabaseError(f"Database integrity or schema check failed: {DATABASE}")
    return {"status": "ready"}


def _check_value_types(connection):
    for table in (*_SNAPSHOT_TABLES, *sorted(_PURGE_TABLES)):
        checks = []
        for column, kind in connection.execute(
            "SELECT name, lower(type) FROM pragma_table_info(?) WHERE upper(type) IN ('INTEGER', 'TEXT')", (table,)
        ):
            quoted = '"' + column.replace('"', '""') + '"'
            checks.append(f"typeof({quoted}) NOT IN ('null', '{kind}')")
        if checks and connection.execute(f"SELECT 1 FROM {table} WHERE {' OR '.join(checks)} LIMIT 1").fetchone():
            raise db.InvalidSnapshot(f"Invalid value type in preference table {table}")
    for (receipt,) in connection.execute("SELECT response_json FROM idempotency_keys"):
        if not isinstance(json.loads(receipt), dict):
            raise ValueError("Invalid preference request receipt")


def validate_snapshot(connection: sqlite3.Connection) -> int:
    """Strictly validate an immutable preference snapshot and return max(commit, rendered) seq."""
    try:
        validate_database(connection)
    except sqlite3.DatabaseError as error:
        if type(error) is not sqlite3.DatabaseError:
            raise
        raise db.InvalidSnapshot(str(error)) from error
    connection.row_factory = sqlite3.Row
    view = connection.execute(
        "SELECT last_commit_seq, last_rendered_seq FROM view_sync_meta WHERE view_name = ?",
        (VIEW_NAME,),
    ).fetchone()
    if any(type(sequence) is not int or sequence < 0 for sequence in view):
        raise db.InvalidSnapshot("Invalid preference view sequence")
    try:
        _check_value_types(connection)
        view_snapshot(connection)
        for row in connection.execute(
            "SELECT created_at FROM preference_candidates WHERE status = 'PENDING'"
        ):
            _parse_timestamp(row[0])
    except (AttributeError, TypeError, ValueError, RecursionError) as error:
        raise db.InvalidSnapshot("Preference snapshot cannot produce a valid view or request receipt") from error
    return max(view)


def read_surviving_view_sequence(snapshot):
    """Best-effort read of the highest valid view sequence from a possibly damaged snapshot."""
    try:
        with closing(sqlite3.connect(f"{snapshot.as_uri()}?mode=ro&immutable=1", uri=True)) as connection:
            connection.execute("PRAGMA trusted_schema=OFF")
            row = connection.execute(_VIEW_META_SQL, (VIEW_NAME,)).fetchone()
    except sqlite3.DatabaseError:
        return None
    if row is not None and all(type(value) is int and value >= 0 for value in row[:2]):
        return max(row[:2])
    return None


def prepare_restored_view(paths, sequence, descriptor):
    """Advance view_sync_meta to sequence and capture the snapshot to publish after restore."""
    with db.write_connection(
        paths.state_root, DATABASE, create=False, state_lock=descriptor, allow_restore=True,
    ) as connection:
        with db.write_transaction(connection):
            connection.execute(
                "UPDATE view_sync_meta SET last_commit_seq = ?, last_rendered_seq = 0, last_error = NULL "
                "WHERE view_name = ?",
                (sequence, VIEW_NAME),
            )
            return view_snapshot(connection)


def read_view_sequence(paths):
    """Read the commit sequence marker from views/USER.md if present."""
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
        return read_view_sequence(paths) or 0
    return 0


def _parse_timestamp(timestamp):
    if not isinstance(timestamp, str):
        raise ValueError("Expected a timestamp string")
    parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        raise ValueError("Timestamp must include a timezone")
    return parsed


def pref_read(*, scope="GLOBAL", render_markdown=False, include_revoked_matches_for=None):
    """Return the active global preferences from a read-only snapshot."""
    paths = resolve_runtime_paths()
    with db.state_access(paths.state_root, shared=True) as descriptor:
        return read_preferences(paths, descriptor, scope=scope, render_markdown=render_markdown,
                                include_revoked_matches_for=include_revoked_matches_for)


def read_preferences(paths, state_lock, *, scope="GLOBAL", render_markdown=False,
                     include_revoked_matches_for=None):
    _check_scope(scope)
    if type(render_markdown) is not bool:
        raise MemKBError("INVALID_ARGUMENT", "render_markdown must be a boolean")
    queries = [
        (_ACTIVE_PREFERENCES_SQL, ()),
        (_VIEW_META_SQL, (VIEW_NAME,)),
        (_PENDING_CANDIDATES_SQL, (scope,)),
    ]
    if include_revoked_matches_for is not None:
        if not isinstance(include_revoked_matches_for, list):
            raise MemKBError("INVALID_ARGUMENT", "include_revoked_matches_for must be an array")
        normalized_statements = {}
        for statement in include_revoked_matches_for:
            _check_text("include_revoked_matches_for item", statement)
            normalized_statements[_normalized_statement("include_revoked_matches_for item", statement)] = None
        queries.extend((_REVOKED_STATEMENTS_SQL, (scope, statement)) for statement in normalized_statements)
    snapshot = (
        db.read_snapshot(paths.state_root, DATABASE, queries, state_lock=state_lock)
        if state_lock is not None else None
    )
    revoked_matches = []
    if snapshot is None:
        preferences = []
        meta = {"last_commit_seq": 0, "last_rendered_seq": 0, "last_error": None}
        pending = {"total_pending": 0, "oldest_pending": None}
    else:
        preferences, rows, [pending], *revoked_pages = snapshot
        meta = _view_meta(rows)
        revoked_matches = [match for page in revoked_pages for match in page]
    try:
        disk_sequence = read_view_sequence(paths) if state_lock is not None else None
        if disk_sequence is None:
            up_to_date = meta["last_commit_seq"] == 0 and (
                state_lock is None or not (paths.state_root / VIEW_PATH).exists()
            )
        else:
            up_to_date = (
                snapshot is not None
                and disk_sequence > 0
                and disk_sequence == meta["last_commit_seq"] == meta["last_rendered_seq"]
            )
    except (OSError, MemKBError):
        up_to_date = False
    total_pending = pending["total_pending"]
    oldest_pending = pending["oldest_pending"]
    try:
        oldest_age = None if oldest_pending is None else _parse_timestamp(_now()) - _parse_timestamp(oldest_pending)
    except ValueError as error:
        raise sqlite3.DatabaseError("Invalid creation timestamp in a pending preference candidate") from error
    organizer_hint = None
    if total_pending >= 3 or (oldest_age is not None and oldest_age > timedelta(days=7)):
        organizer_hint = f"有 {total_pending} 条待审偏好候选，可以按需整理。"
    result = {
        "preferences": preferences,
        "pending_candidate_count": total_pending,
        "organizer_hint": organizer_hint,
        "view_sync_status": {**meta, "up_to_date": up_to_date},
    }
    if render_markdown:
        result["markdown"] = _render_markdown(preferences)
    if include_revoked_matches_for is not None:
        result["revoked_matches"] = revoked_matches
    return result


def _canonical_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _idempotent_result(connection, request_id, operation, payload, apply):
    """Persist a business outcome. The callback validates before its first mutation."""
    if connection.execute(
        f"SELECT 1 FROM {_PURGE_REQUESTS} WHERE request_digest = ?",
        (_purge_digest("request", request_id),),
    ).fetchone() is not None:
        raise MemKBError("REQUEST_PURGED", "This request was invalidated by a preference purge")
    payload_hash = hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()
    previous = connection.execute(
        "SELECT operation, payload_hash, outcome_status, response_json FROM idempotency_keys "
        "WHERE request_id = ?",
        (request_id,),
    ).fetchone()
    if previous is not None:
        if previous["operation"] != operation or previous["payload_hash"] != payload_hash:
            raise MemKBError("IDEMPOTENCY_CONFLICT", "This request_id has a different prior request")
        return previous["outcome_status"], json.loads(previous["response_json"]), True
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
    return outcome, response, False


def _active_match(connection, scope, normalized):
    return connection.execute(
        """SELECT pref_id FROM shared_preferences
           WHERE scope = ? AND normalized_statement = ? AND status = 'ACTIVE'""",
        (scope, normalized),
    ).fetchone()


def _check_revoked_match(connection, scope, normalized, related_pref_id, payload, *, may_restore=True):
    revoked = connection.execute(
        f"""WITH c(scope, normalized_statement, related_pref_id) AS (VALUES (?, ?, ?))
            SELECT p.* FROM shared_preferences AS p, c
            WHERE {_REVOKED_MATCH_SQL}
            ORDER BY p.pref_id IS NOT c.related_pref_id, p.pref_id""",
        (scope, normalized, related_pref_id),
    ).fetchall()
    confirmed_id = payload.get("confirm_revoked_pref_id")
    if not revoked:
        if confirmed_id is not None:
            raise MemKBError(
                "REVOKED_MATCH_REQUIRES_CONFIRMATION", "The confirmed preference no longer matches a revoked record",
                pref_id=confirmed_id, revoked_matches=[],
            )
        return None

    primary = revoked[0]
    explicit_match = primary["pref_id"] == related_pref_id
    selected = next((row for row in revoked if row["pref_id"] == confirmed_id), None)
    if not may_restore or selected is None or (explicit_match and confirmed_id != related_pref_id):
        raise MemKBError(
            "REVOKED_MATCH_REQUIRES_CONFIRMATION", "The statement or association matches a revoked preference",
            pref_id=primary["pref_id"], current_version=primary["version"],
            revoked_matches=[
                {key: row[key] for key in ("pref_id", "version", "revoked_at")} for row in revoked
            ],
        )
    _check_preference_version(selected, payload["confirm_revoked_version"])
    return selected


def _revoked_confirmation(pref_id, version):
    confirmation = {}
    if pref_id is not None:
        _check_text("confirm_revoked_pref_id", pref_id)
        confirmation["confirm_revoked_pref_id"] = pref_id
    if version is not None:
        _check_version("confirm_revoked_version", version)
        confirmation["confirm_revoked_version"] = version
    return confirmation


def _check_revoked_confirmation_pair(payload):
    if ("confirm_revoked_pref_id" in payload) != ("confirm_revoked_version" in payload):
        raise MemKBError(
            "INVALID_ARGUMENT", "confirm_revoked_pref_id and confirm_revoked_version must be provided together",
        )


def _preference_by_id(connection, scope, pref_id):
    row = connection.execute(
        "SELECT * FROM shared_preferences WHERE pref_id = ? AND scope = ?", (pref_id, scope),
    ).fetchone()
    if row is None:
        raise MemKBError("INVALID_ARGUMENT", f"Unknown preference: {pref_id}", pref_id=pref_id)
    return row


def _check_preference_version(row, expected_version):
    if row["version"] != expected_version:
        raise MemKBError(
            "VERSION_CONFLICT", "The preference version has changed",
            pref_id=row["pref_id"], current_version=row["version"],
        )


def _pending_candidate(connection, candidate_id, expected_version, scope="GLOBAL"):
    candidate = connection.execute(
        "SELECT * FROM preference_candidates WHERE candidate_id = ?",
        (candidate_id,),
    ).fetchone()
    if candidate is None:
        raise MemKBError("INVALID_ARGUMENT", "Unknown candidate", candidate_id=candidate_id)
    if candidate["scope"] != scope:
        raise MemKBError("UNSUPPORTED_SCOPE", "Candidate and preference scopes must match")
    if candidate["status"] != "PENDING":
        raise MemKBError(
            "CANDIDATE_NOT_PENDING", "The candidate has already been closed",
            candidate_id=candidate_id, status=candidate["status"],
        )
    if candidate["version"] != expected_version:
        raise MemKBError(
            "VERSION_CONFLICT", "The candidate version has changed",
            candidate_id=candidate_id, current_version=candidate["version"],
        )
    return candidate


def _resolve_candidate(connection, candidate, status, client, note, pref_id, now):
    connection.execute(
        """UPDATE preference_candidates
           SET status = ?, version = version + 1, resolved_by_client = ?, resolved_at = ?,
               resolution_note = ?, resulting_pref_id = ?, updated_at = ?
           WHERE candidate_id = ?""",
        (status, client, now, note, pref_id, now, candidate["candidate_id"]),
    )
    return {
        "saved": True, "candidate_id": candidate["candidate_id"], "status": status,
        "version": candidate["version"] + 1, "resulting_pref_id": pref_id,
    }


def _insert_preference(connection, scope, statement, normalized, origin_type, quote, note, client, now):
    pref_id = f"pref_{uuid4().hex[:12]}"
    connection.execute(
        """INSERT INTO shared_preferences (
            pref_id, scope, statement, normalized_statement, origin_type, source_quote,
            confirmation_note, source_client, status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?)""",
        (pref_id, scope, statement, normalized, origin_type, quote, note, client, now, now),
    )
    return pref_id


def _update_preference(connection, existing, statement, normalized, origin_type, quote, note, client, now):
    pref_id = existing["pref_id"]
    connection.execute(
        """INSERT INTO preference_statement_history (
            pref_id, scope, statement, normalized_statement, pref_version, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?)""",
        (pref_id, existing["scope"], existing["statement"], existing["normalized_statement"],
         existing["version"], now),
    )
    connection.execute(
        """UPDATE shared_preferences
           SET statement = ?, normalized_statement = ?, source_quote = ?,
               confirmation_note = ?, source_client = ?, origin_type = ?,
               status = 'ACTIVE', revoked_at = NULL, version = version + 1, updated_at = ?
           WHERE pref_id = ?""",
        (statement, normalized, quote, note, client, origin_type, now, pref_id),
    )
    return pref_id


def _advance_view(connection, now):
    connection.execute(
        "UPDATE view_sync_meta SET last_commit_seq = last_commit_seq + 1, updated_at = ? "
        "WHERE view_name = ?",
        (now, VIEW_NAME),
    )


_RECEIPT_PREF_IDS = {"pref_id", "related_pref_id", "resulting_pref_id", "active_pref_id",
                     "revoked_pref_id", "confirm_revoked_pref_id"}
_RECEIPT_CANDIDATE_IDS = {"candidate_id", "source_candidate_id", "rejected_candidate_id"}
_RECEIPT_STATEMENTS = {"statement", "normalized_statement", "proposed_statement",
                       "final_statement", "matched_statement"}


def _affected_receipt(value, pref_id, candidates, statements, literals, retained_statements):
    if isinstance(value, list):
        return any(_affected_receipt(item, pref_id, candidates, statements, literals, retained_statements)
                   for item in value)
    if not isinstance(value, dict):
        return False
    retained = set()
    attributed_to_other_preference = False
    for key in ("pref_id", "candidate_id", "resulting_pref_id"):
        identifier = value.get(key)
        if isinstance(identifier, str) and identifier in retained_statements:
            retained.update(retained_statements[identifier])
            attributed_to_other_preference |= key != "candidate_id"
    for field, item in value.items():
        if isinstance(item, str):
            if (
                (field in _RECEIPT_PREF_IDS and item == pref_id)
                or (field in _RECEIPT_CANDIDATE_IDS and item in candidates)
                or (field in _RECEIPT_STATEMENTS and normalize_statement(item) in statements - retained)
                or (field == "message" and item == f"Unknown preference: {pref_id}")
                or (not attributed_to_other_preference and item in literals.get(field, ()))
            ):
                return True
        elif _affected_receipt(item, pref_id, candidates, statements, literals, retained_statements):
            return True
    return False


def _delete_preference_records(connection, preference, digest, disk_sequence):
    pref_id, scope = preference["pref_id"], preference["scope"]
    history = connection.execute(
        "SELECT normalized_statement FROM preference_statement_history WHERE pref_id = ?", (pref_id,),
    ).fetchall()
    statements = {preference["normalized_statement"], *(row[0] for row in history)}
    retained_statements = {}
    for row in connection.execute(
        """SELECT pref_id, normalized_statement FROM shared_preferences WHERE scope = ? AND pref_id <> ?
           UNION SELECT pref_id, normalized_statement FROM preference_statement_history WHERE scope = ? AND pref_id <> ?""",
        (scope, pref_id, scope, pref_id),
    ):
        retained = retained_statements.setdefault(row["pref_id"], set())
        if row["normalized_statement"] in statements:
            retained.add(row["normalized_statement"])
    linked_candidates = set()
    retained_candidate_supersessions = {}
    for row in connection.execute(
        """SELECT candidate_id, scope, normalized_statement, related_pref_id, resulting_pref_id, status, resolved_at
           FROM preference_candidates WHERE scope = ? OR related_pref_id = ? OR resulting_pref_id = ?""",
        (scope, pref_id, pref_id),
    ):
        candidate = row["candidate_id"]
        related = (row["related_pref_id"], row["resulting_pref_id"])
        if pref_id in related:
            linked_candidates.add(candidate)
        elif row["scope"] == scope and row["normalized_statement"] in statements:
            if any(row["normalized_statement"] in retained_statements.get(other, ()) for other in related):
                # Keep wording that also belongs to the explicitly associated preference.
                retained_statements[candidate] = {row["normalized_statement"]}
                if row["status"] == "SUPERSEDED":
                    retained_candidate_supersessions[candidate] = row["resolved_at"]
            else:
                linked_candidates.add(candidate)
    # Common quotes and confirmation phrases can belong to more than one preference.
    # Match them as receipt content only when they are specific to the target.
    literals = {}
    for field in ("source_quote", "confirmation_note"):
        value = preference[field]
        if value and connection.execute(
            f"SELECT 1 FROM shared_preferences WHERE pref_id <> ? AND {field} = ? LIMIT 1",
            (pref_id, value),
        ).fetchone() is None:
            literals[field] = {value}

    affected_requests = []
    target_revocations = {preference["revoked_at"]} - {None}
    for request_id, operation, outcome, response_json in connection.execute(
        "SELECT request_id, operation, outcome_status, response_json FROM idempotency_keys"
    ):
        response = json.loads(response_json)
        if (operation == "pref_revoke" and outcome == "APPLIED" and isinstance(response, dict)
                and response.get("pref_id") == pref_id
                and isinstance(response.get("revoked_at"), str)):
            target_revocations.add(response["revoked_at"])
        if (
            request_id == pref_id or request_id in linked_candidates
            or normalize_statement(request_id) in statements
            or _affected_receipt(response, pref_id, linked_candidates, statements, literals, retained_statements)
        ):
            affected_requests.append(request_id)
    connection.executemany(
        f"INSERT OR IGNORE INTO {_PURGE_REQUESTS} (request_digest) VALUES (?)",
        ((_purge_digest("request", key),) for key in affected_requests),
    )
    connection.executemany("DELETE FROM idempotency_keys WHERE request_id = ?",
                           ((key,) for key in affected_requests))
    connection.executemany("DELETE FROM preference_candidates WHERE candidate_id = ?",
                           ((key,) for key in linked_candidates))
    # Revocation can supersede a same-text candidate linked to another preference.
    # Its resolution timestamp identifies the originating revoke transaction.
    connection.executemany(
        "UPDATE preference_candidates SET resolution_note = NULL WHERE candidate_id = ?",
        ((key,) for key, revoked_at in retained_candidate_supersessions.items() if revoked_at in target_revocations),
    )
    connection.execute("DELETE FROM preference_statement_history WHERE pref_id = ?", (pref_id,))
    connection.execute("DELETE FROM shared_preferences WHERE pref_id = ?", (pref_id,))
    connection.execute(
        "UPDATE view_sync_meta SET last_commit_seq = MAX(last_commit_seq, ?) + 1, last_error = NULL, updated_at = ? "
        "WHERE view_name = ?",
        (disk_sequence, _now(), VIEW_NAME),
    )
    connection.execute(
        f"INSERT INTO {_PURGE_PROGRESS} (target_digest, next_step, history, candidates, receipts) "
        "VALUES (?, 'view', ?, ?, ?)",
        (digest, len(history), len(linked_candidates), len(affected_requests)),
    )


def _purge_database_files(root):
    files = db.database_files(root, DATABASE)
    if any(info is not None and info.st_nlink != 1 for info in files.values()):
        raise MemKBError("PATH_BOUNDARY_VIOLATION", "Preference purge requires private SQLite files")
    return files


def begin_preference_purge(paths, state_lock, pref_id):
    """Find an unfinished purge or atomically delete the target and register maintenance."""
    root = paths.state_root
    if state_lock is None or _purge_database_files(root)[""] is None:
        return None
    tables, preferences = db.read_snapshot(root, DATABASE, (
        ("SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?", (_PURGE_PROGRESS,)),
        ("SELECT 1 FROM shared_preferences WHERE pref_id = ?", (pref_id,)),
    ), state_lock=state_lock)
    digest = _purge_digest("target", pref_id)
    progress_query = f"SELECT * FROM {_PURGE_PROGRESS} WHERE target_digest = ?"
    if tables:
        progress, = db.read_snapshot(root, DATABASE, ((progress_query, (digest,)),), state_lock=state_lock)
        if progress:
            return progress[0]
    if not preferences:
        return None
    disk_sequence = _view_seed(paths)
    with db.write_connection(root, DATABASE, create=False, state_lock=state_lock) as connection:
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA secure_delete=ON")
        with db.write_transaction(connection):
            preference = connection.execute(
                "SELECT * FROM shared_preferences WHERE pref_id = ?", (pref_id,),
            ).fetchone()
            if preference is None:
                return None
            initialize_schema(connection)
            _delete_preference_records(connection, preference, digest, disk_sequence)
            return dict(connection.execute(progress_query, (digest,)).fetchone())


def purge_view_snapshot(paths, state_lock):
    with db.write_connection(paths.state_root, DATABASE, create=False, state_lock=state_lock) as connection:
        return view_snapshot(connection)


def purge_step_completed(paths, state_lock, digest, next_step):
    with db.write_connection(paths.state_root, DATABASE, create=False, state_lock=state_lock) as connection:
        connection.execute("PRAGMA synchronous=FULL")
        with db.write_transaction(connection):
            connection.execute(
                f"UPDATE {_PURGE_PROGRESS} SET next_step = ? WHERE target_digest = ?", (next_step, digest),
            )


def vacuum_after_purge(paths, state_lock):
    root = paths.state_root
    _purge_database_files(root)
    with db.write_connection(root, DATABASE, create=False, state_lock=state_lock) as connection:
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA temp_store=MEMORY")
        connection.execute("PRAGMA secure_delete=ON")
        connection.execute("VACUUM")


def finish_preference_purge(paths, state_lock, digest):
    root = paths.state_root
    _purge_database_files(root)
    with db.write_connection(root, DATABASE, create=False, state_lock=state_lock) as connection:
        connection.execute("PRAGMA synchronous=FULL")
        if tuple(connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()) != (0, 0, 0):
            raise sqlite3.OperationalError("SQLite could not truncate the preference WAL")
        # An interruption before this commit leaves the progress row available
        # for retry. After it, any new WAL frames contain only purge metadata.
        with db.write_transaction(connection):
            connection.execute(f"DELETE FROM {_PURGE_PROGRESS} WHERE target_digest = ?", (digest,))
        # A reader can retain the new, non-sensitive frames without undoing the scrub.
        with suppress(sqlite3.OperationalError):
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()


def _apply_direct(connection, payload):
    _check_revoked_confirmation_pair(payload)
    statement = payload["statement"]
    normalized = _normalized_statement("statement", statement)
    pref_id = payload["pref_id"]
    scope = payload["scope"]
    existing = None
    if pref_id is not None:
        existing = _preference_by_id(connection, scope, pref_id)
        _check_preference_version(existing, payload["expected_version"])
        if existing["status"] != "ACTIVE":
            raise MemKBError(
                "REVOKED_MATCH_REQUIRES_CONFIRMATION", "The preference is revoked",
                pref_id=pref_id, current_version=existing["version"],
            )

    candidate = None
    if "source_candidate_id" in payload:
        candidate = _pending_candidate(
            connection, payload["source_candidate_id"], payload["expected_candidate_version"], scope
        )
    duplicate = _active_match(connection, scope, normalized)
    revoked = None
    # Creation checks ACTIVE uniqueness first. An update still checks for a revoked conflict.
    if existing is not None or duplicate is None:
        revoked = _check_revoked_match(
            connection, scope, normalized, candidate["related_pref_id"] if candidate is not None else None,
            payload, may_restore=existing is None,
        )
    if duplicate is not None and duplicate["pref_id"] != pref_id:
        raise MemKBError(
            "DUPLICATE_ACTIVE_PREFERENCE", "An active preference already has this statement",
            pref_id=duplicate["pref_id"],
        )

    now = _now()
    quote = payload["source_quote"] or None
    note = payload["confirmation_note"]
    client = payload["source_client"]
    origin_type = "DIRECT" if quote is not None else "CANDIDATE_CONFIRMED"
    target = existing if existing is not None else revoked
    if target is None:
        pref_id = _insert_preference(
            connection, scope, statement, normalized, origin_type, quote, note, client, now,
        )
    else:
        pref_id = _update_preference(
            connection, target, statement, normalized, origin_type, quote, note, client, now,
        )
    _advance_view(connection, now)
    row = connection.execute(
        f"SELECT {_PREFERENCE_FIELDS} FROM shared_preferences WHERE pref_id = ?", (pref_id,)
    ).fetchone()
    result = {"saved": True, **dict(row)}
    if candidate is not None:
        resolution = _resolve_candidate(
            connection, candidate, "MERGED_INTO_EXISTING", client, note, pref_id, now
        )
        result.update(
            candidate_id=resolution["candidate_id"], candidate_status=resolution["status"],
            candidate_version=resolution["version"],
        )
    return result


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


def refresh_view(paths, snapshot, *, state_lock=None, restoring=False, force=False):
    """Publish an already committed snapshot, returning a warning on failure."""
    try:
        with db.write_connection(
            paths.state_root, DATABASE, create=False, state_lock=state_lock, allow_restore=restoring,
        ) as connection:
            try:
                directory = resolve_child_path(paths.state_root, "views")
                if directory != paths.state_root / "views":
                    raise MemKBError("PATH_BOUNDARY_VIOLATION", "Expected a real views directory")
                directory.mkdir(exist_ok=True)
                disk_sequence = read_view_sequence(paths)
                if (restoring or force) and (disk_sequence or 0) > snapshot.sequence:
                    code = "RESTORE_FAILED" if restoring else "VIEW_SYNC_FAILED"
                    raise MemKBError(code, "The view advanced past the requested sequence")
                if restoring or force or disk_sequence is None or disk_sequence < snapshot.sequence:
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


def _write_request(request_id, operation, payload, apply, *, publishes_view=None, replay_code=None):
    paths = resolve_runtime_paths()
    with db.state_access(paths.state_root, create=True) as descriptor:
        return _locked_write_request(
            paths, descriptor, request_id, operation, payload, apply, publishes_view, replay_code,
        )


def _locked_write_request(paths, descriptor, request_id, operation, payload, apply, publishes_view, replay_code):
    snapshot = None
    with db.write_connection(paths.state_root, DATABASE, state_lock=descriptor) as connection:
        seed = _view_seed(paths)
        with db.write_transaction(connection):
            initialize_schema(connection, view_seed=seed)
            outcome, response, replayed = _idempotent_result(
                connection, request_id, operation, payload, lambda: apply(connection, payload),
            )
            if outcome == "APPLIED" and publishes_view is not None and publishes_view(response):
                snapshot = view_snapshot(connection)
    if outcome != "APPLIED":
        raise MemKBError(response["code"], response["message"], **response["details"])
    if replayed and replay_code is not None:
        response["code"] = replay_code
    if snapshot is not None:
        warning = refresh_view(paths, snapshot, state_lock=descriptor)
        if warning is not None:
            response["view_sync_warning"] = warning
    return response


def pref_upsert_direct(
    *, request_id, statement, source_client, source_quote=None, scope="GLOBAL",
    pref_id=None, expected_version=None, confirmation_note=None,
    source_candidate_id=None, expected_candidate_version=None,
    confirm_revoked_pref_id=None, confirm_revoked_version=None,
):
    """Save a direct preference, optionally resolving a candidate in the same transaction."""
    _check_scope(scope)
    _check_text("request_id", request_id)
    _check_text("statement", statement)
    _check_client("source_client", source_client)
    if confirmation_note is not None:
        _check_text("confirmation_note", confirmation_note)
    if pref_id is not None:
        _check_text("pref_id", pref_id)
        _check_version("expected_version", expected_version)
    elif expected_version is not None:
        raise MemKBError("INVALID_ARGUMENT", "expected_version requires a pref_id")
    if source_candidate_id is not None:
        _check_text("source_candidate_id", source_candidate_id)
        _check_version("expected_candidate_version", expected_candidate_version)
        if pref_id is None:
            raise MemKBError("INVALID_ARGUMENT", "source_candidate_id requires a pref_id")
    elif expected_candidate_version is not None:
        raise MemKBError("INVALID_ARGUMENT", "expected_candidate_version requires a source_candidate_id")
    if source_candidate_id is not None and source_quote in (None, ""):
        _check_text("confirmation_note", confirmation_note)
    else:
        _check_text("source_quote", source_quote)
    payload = {
        "scope": scope, "statement": statement, "source_quote": source_quote,
        "source_client": source_client, "pref_id": pref_id, "expected_version": expected_version,
        "confirmation_note": confirmation_note,
        **_revoked_confirmation(confirm_revoked_pref_id, confirm_revoked_version),
    }
    # Keep the historical payload hash for requests made before candidate linking.
    if source_candidate_id is not None:
        payload.update(
            source_candidate_id=source_candidate_id,
            expected_candidate_version=expected_candidate_version,
        )
    return _write_request(
        request_id, "pref_upsert_direct", payload, _apply_direct, publishes_view=lambda _: True,
    )


def _apply_revoke(connection, payload):
    pref_id = payload["pref_id"]
    preference = _preference_by_id(connection, "GLOBAL", pref_id)
    _check_preference_version(preference, payload["expected_version"])
    if preference["status"] != "ACTIVE":
        raise MemKBError(
            "PREFERENCE_NOT_ACTIVE", "The preference has already been revoked",
            pref_id=pref_id, current_version=preference["version"], status=preference["status"],
        )
    now = _now()
    connection.execute(
        """UPDATE shared_preferences SET status = 'REVOKED', version = version + 1,
           revoked_at = ?, updated_at = ? WHERE pref_id = ?""",
        (now, now, pref_id),
    )
    superseded = connection.execute(
        f"""UPDATE preference_candidates AS c
            SET status = 'SUPERSEDED', version = version + 1, resolved_by_client = ?,
                resolved_at = ?, resolution_note = ?, updated_at = ?
            WHERE c.scope = ? AND c.status = 'PENDING' AND EXISTS (
                SELECT 1 FROM shared_preferences AS p WHERE p.pref_id = ? AND {_REVOKED_MATCH_SQL}
            )""",
        (payload["source_client"], now, payload["reason"], now, preference["scope"], pref_id),
    ).rowcount
    _advance_view(connection, now)
    return {
        "saved": True, "pref_id": pref_id, "status": "REVOKED", "revoked_at": now,
        "version": preference["version"] + 1, "superseded_candidate_count": superseded,
    }


def pref_revoke(*, request_id, pref_id, expected_version, source_client, reason=None):
    """Revoke a GLOBAL preference and close matching pending candidates atomically."""
    _check_text("request_id", request_id)
    _check_text("pref_id", pref_id)
    _check_version("expected_version", expected_version)
    _check_client("source_client", source_client)
    if reason is not None:
        _check_text("reason", reason)
    payload = {
        "pref_id": pref_id, "expected_version": expected_version, "source_client": source_client,
        "reason": reason,
    }
    return _write_request(
        request_id, "pref_revoke", payload, _apply_revoke,
        publishes_view=lambda _: True, replay_code="ALREADY_APPLIED",
    )


def _candidate_with_hints(row):
    item = dict(row)
    item["conflict_hints"] = {
        field: item.pop(field) for field in ("active_pref_id", "revoked_pref_id", "rejected_candidate_id")
    }
    return item


def _check_candidate_evidence(summary):
    if _SENSITIVE_EVIDENCE.search(summary) or any(
        not _REDACTED_VALUE.fullmatch(match[1].strip("\"'").rstrip(".。!?！？"))
        for match in _EVIDENCE_CREDENTIAL.finditer(summary)
    ):
        raise MemKBError("INVALID_ARGUMENT", "evidence_summary must exclude credentials, private keys and home paths")


def _apply_candidate_append(connection, payload):
    scope = payload["scope"]
    proposed = payload["proposed_statement"]
    normalized = _normalized_statement("proposed_statement", proposed)
    dedupe_key = hashlib.sha256(f"{scope}\0{normalized}".encode("utf-8")).hexdigest()
    related = payload["related_pref_id"]
    summary = payload["evidence_summary"]
    _check_candidate_evidence(summary)
    if related is not None and connection.execute(
        """SELECT 1 FROM shared_preferences
           WHERE pref_id = ? AND scope = ? AND status IN ('ACTIVE', 'REVOKED')""",
        (related, scope),
    ).fetchone() is None:
        raise MemKBError("INVALID_ARGUMENT", "related_pref_id must refer to a preference in the same scope")
    now = _now()
    existing = connection.execute(
        """SELECT candidate_id, evidence_summary FROM preference_candidates
           WHERE scope = ? AND dedupe_key = ? AND normalized_statement = ? AND status = 'PENDING'
             AND (related_pref_id IS NULL OR ? IS NULL OR related_pref_id = ?)
           ORDER BY related_pref_id IS NULL, updated_at DESC, candidate_id DESC LIMIT 1""",
        (scope, dedupe_key, normalized, related, related),
    ).fetchone()
    if existing is None:
        candidate_id = f"cand_{uuid4().hex[:12]}"
        connection.execute(
            """INSERT INTO preference_candidates (
                candidate_id, dedupe_key, scope, proposed_statement, normalized_statement,
                evidence_summary, source_client, source_session_ref, related_pref_id,
                status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)""",
            (candidate_id, dedupe_key, scope, proposed, normalized, summary,
             payload["source_client"], payload["source_session_ref"], related, now, now),
        )
    else:
        candidate_id = existing["candidate_id"]
        previous_summary = existing["evidence_summary"]
        if f"\n\n{summary}\n\n" in f"\n\n{previous_summary}\n\n":
            summary = previous_summary
        else:
            summary = f"{previous_summary}\n\n{summary}"
        connection.execute(
            """UPDATE preference_candidates
               SET evidence_summary = ?, related_pref_id = COALESCE(related_pref_id, ?),
                   occurrence_count = occurrence_count + 1, version = version + 1, updated_at = ?
               WHERE candidate_id = ?""",
            (summary, related, now, candidate_id),
        )
    result = connection.execute(
        f"""SELECT candidate_id, version, occurrence_count, related_pref_id, {_CANDIDATE_HINT_FIELDS}
            FROM preference_candidates AS c WHERE candidate_id = ?""",
        (candidate_id,),
    ).fetchone()
    return {"saved": True, **_candidate_with_hints(result)}


def candidate_append(
    *, request_id, proposed_statement, evidence_summary, source_client,
    scope="GLOBAL", source_session_ref="", related_pref_id=None,
):
    """Append a candidate using only the caller's necessary, redacted evidence summary."""
    _check_scope(scope)
    _check_client("source_client", source_client)
    for name, value in (("request_id", request_id), ("proposed_statement", proposed_statement),
                        ("evidence_summary", evidence_summary)):
        _check_text(name, value)
    if source_session_ref != "":
        _check_text("source_session_ref", source_session_ref)
    if related_pref_id is not None:
        _check_text("related_pref_id", related_pref_id)
    payload = {
        "scope": scope, "proposed_statement": proposed_statement, "evidence_summary": evidence_summary,
        "source_client": source_client, "source_session_ref": source_session_ref,
        "related_pref_id": related_pref_id,
    }
    return _write_request(request_id, "candidate_append", payload, _apply_candidate_append)


def _cursor_position(cursor, status):
    if cursor is None:
        return None
    try:
        if not isinstance(cursor, str) or len(cursor) > 512:
            raise ValueError
        data = base64.b64decode(cursor, altchars=b"-_", validate=True)
        if base64.urlsafe_b64encode(data).decode("ascii") != cursor:
            raise ValueError
        position = json.loads(data)
        if not isinstance(position, list) or len(position) != 3 or position[0] != status:
            raise ValueError
        _, updated_at, candidate_id = position
        if not isinstance(updated_at, str) or not _CURSOR_TIME.fullmatch(updated_at):
            raise ValueError
        _parse_timestamp(updated_at)
        if not isinstance(candidate_id, str) or not _CANDIDATE_ID.fullmatch(candidate_id):
            raise ValueError
    except (ValueError, RecursionError) as error:
        raise MemKBError("INVALID_ARGUMENT", "Invalid candidate cursor for this status") from error
    return updated_at, candidate_id


def candidate_list(*, status="PENDING", scope="GLOBAL", limit=20, cursor=None):
    """List one page and compute its hints and pending count in one read-only snapshot."""
    _check_scope(scope)
    if status not in _CANDIDATE_STATUSES:
        raise MemKBError("INVALID_ARGUMENT", "Invalid candidate status")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise MemKBError("INVALID_ARGUMENT", "limit must be an integer between 1 and 100")
    position = _cursor_position(cursor, status)
    condition = ""
    parameters = (scope, status)
    if position is not None:
        condition = "AND (c.updated_at, c.candidate_id) < (?, ?)"
        parameters += position
    page_sql = f"""
        SELECT candidate_id, proposed_statement, evidence_summary, source_client, occurrence_count,
               related_pref_id, status, version, updated_at, {_CANDIDATE_HINT_FIELDS}
        FROM preference_candidates AS c WHERE c.scope = ? AND c.status = ? {condition}
        ORDER BY c.updated_at DESC, c.candidate_id DESC LIMIT ?
    """
    paths = resolve_runtime_paths()
    snapshot = db.read_snapshot(
        paths.state_root, DATABASE, (
            (page_sql, (*parameters, limit + 1)), (_PENDING_CANDIDATES_SQL, (scope,)),
        ),
    )
    if snapshot is None:
        return {"items": [], "next_cursor": None, "total_pending": 0}
    rows, [pending] = snapshot
    items = [_candidate_with_hints(row) for row in rows[:limit]]
    next_cursor = None
    if len(rows) > limit:
        last = items[-1]
        anchor = _canonical_json([status, last["updated_at"], last["candidate_id"]])
        next_cursor = base64.urlsafe_b64encode(anchor.encode("utf-8")).decode("ascii")
    return {"items": items, "next_cursor": next_cursor, "total_pending": pending["total_pending"]}


def _apply_candidate_adjudicate(connection, payload):
    _check_revoked_confirmation_pair(payload)
    note = payload["user_confirmation_note"]
    final_statement = payload["final_statement"]
    decision = payload["decision"]
    if decision == "ACCEPT" or note is not None:
        _check_text("user_confirmation_note", note)
    if final_statement is not None:
        if decision != "ACCEPT":
            raise MemKBError("INVALID_ARGUMENT", "final_statement requires an ACCEPT decision")
        _check_text("final_statement", final_statement)
    if decision == "REJECT" and "confirm_revoked_pref_id" in payload:
        raise MemKBError("INVALID_ARGUMENT", "Revoked preference confirmation requires an ACCEPT decision")
    candidate = _pending_candidate(connection, payload["candidate_id"], payload["expected_version"])
    client = payload["resolved_by_client"]
    now = _now()
    if decision == "REJECT":
        return _resolve_candidate(connection, candidate, "REJECTED", client, note, None, now)

    scope = candidate["scope"]
    statement = final_statement if final_statement is not None else candidate["proposed_statement"]
    normalized = _normalized_statement("final_statement", statement)
    revoked = _check_revoked_match(connection, scope, normalized, candidate["related_pref_id"], payload)
    duplicate = _active_match(connection, scope, normalized)
    if duplicate is not None:
        if revoked is not None:
            raise MemKBError(
                "DUPLICATE_ACTIVE_PREFERENCE", "An active preference already has this statement",
                pref_id=duplicate["pref_id"],
            )
        return _resolve_candidate(
            connection, candidate, "MERGED_INTO_EXISTING", client, note, duplicate["pref_id"], now
        )

    if revoked is None:
        pref_id = _insert_preference(
            connection, scope, statement, normalized, "CANDIDATE_CONFIRMED", None, note, client, now,
        )
    else:
        pref_id = _update_preference(
            connection, revoked, statement, normalized, "CANDIDATE_CONFIRMED", None, note, client, now,
        )
    _advance_view(connection, now)
    return _resolve_candidate(connection, candidate, "ACCEPTED", client, note, pref_id, now)


def candidate_adjudicate(
    *, request_id, candidate_id, expected_version, decision, resolved_by_client,
    final_statement=None, user_confirmation_note=None,
    confirm_revoked_pref_id=None, confirm_revoked_version=None,
):
    """Resolve one candidate using its current state and the user's explicit confirmation."""
    _check_text("request_id", request_id)
    _check_text("candidate_id", candidate_id)
    _check_version("expected_version", expected_version)
    _check_client("resolved_by_client", resolved_by_client)
    if decision not in ("ACCEPT", "REJECT"):
        raise MemKBError("INVALID_ARGUMENT", "decision must be ACCEPT or REJECT")
    if user_confirmation_note is not None:
        _check_text("user_confirmation_note", user_confirmation_note, allow_empty=True)
    if final_statement is not None:
        _check_text("final_statement", final_statement, allow_empty=True)
    payload = {
        "candidate_id": candidate_id, "expected_version": expected_version, "decision": decision,
        "resolved_by_client": resolved_by_client, "final_statement": final_statement,
        "user_confirmation_note": user_confirmation_note,
        **_revoked_confirmation(confirm_revoked_pref_id, confirm_revoked_version),
    }
    return _write_request(
        request_id, "candidate_adjudicate", payload, _apply_candidate_adjudicate,
        publishes_view=lambda result: result["status"] == "ACCEPTED",
    )
