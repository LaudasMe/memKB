"""Best-effort accounting for successful knowledge reads in an independent database."""

import os
import re
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Optional

from . import db
from .kb_parser import Note, VISIBLE_STATUSES
from .runtime import MemKBError, RuntimePaths, lock_directory, resolve_runtime_paths

STATS_DATABASE = "usage_stats.sqlite"
CLIENTS = ("codex", "agy", "dsh", "cli", "unknown")
READABLE_STATUSES = ("warming_up", "ready")
OBSERVATION_DAYS = 90

_SCHEMA_VERSION = 1
_SCHEMA = (
    """CREATE TABLE stats_meta (
        singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
        schema_version INTEGER NOT NULL,
        vault_id TEXT NOT NULL,
        tracking_since TEXT NOT NULL
    )""",
    """CREATE TABLE note_observations (
        note_key TEXT PRIMARY KEY NOT NULL,
        key_type TEXT NOT NULL CHECK(key_type IN ('id', 'path')),
        first_observed_formal_at TEXT,
        last_read_at TEXT,
        last_read_path TEXT
    )""",
    """CREATE TABLE daily_reads (
        note_key TEXT NOT NULL,
        day TEXT NOT NULL,
        client TEXT NOT NULL CHECK(client IN ('codex', 'agy', 'dsh', 'cli', 'unknown')),
        read_status TEXT NOT NULL CHECK(read_status IN ('formal', 'draft', 'deprecated')),
        read_count INTEGER NOT NULL CHECK(read_count > 0),
        PRIMARY KEY (note_key, day, client, read_status)
    )""",
    "CREATE INDEX idx_daily_reads_status_day ON daily_reads(read_status, day)",
)
_SCHEMA_TOKEN = re.compile(r"'(?:[^']|'')*'|\w+|[^\s]")


def _schema_signature(statement):
    # Ignore SQL token casing and spacing while preserving string literals.
    return tuple(
        token if token.startswith("'") else token.lower()
        for token in _SCHEMA_TOKEN.findall(statement or "")
    )


_SCHEMA_SIGNATURES = {_schema_signature(statement) for statement in _SCHEMA}
_DB_CHECKS = (
    "PRAGMA quick_check",
    "SELECT sql FROM sqlite_master WHERE name NOT GLOB 'sqlite_*'",
    "SELECT singleton, schema_version, vault_id, tracking_since FROM stats_meta",
    """SELECT observations.note_key, key_type, first_observed_formal_at,
              last_read_at, last_read_path, last_formal_day
       FROM note_observations AS observations
       LEFT JOIN (
           SELECT note_key, MAX(day) AS last_formal_day
           FROM daily_reads WHERE read_status = 'formal' GROUP BY note_key
       ) AS latest ON latest.note_key = observations.note_key""",
    """SELECT 1 FROM daily_reads AS reads
        WHERE typeof(read_count) != 'integer' OR read_count <= 0
        OR client IS NULL OR client NOT IN ('codex', 'agy', 'dsh', 'cli', 'unknown')
        OR read_status IS NULL OR read_status NOT IN ('formal', 'draft', 'deprecated')
        OR NOT EXISTS (SELECT 1 FROM note_observations WHERE note_key = reads.note_key)
        LIMIT 1""",
    "SELECT DISTINCT day FROM daily_reads",
)
_FORMAL_READS = "SELECT note_key, day, client, read_count FROM daily_reads WHERE read_status = 'formal'"


@dataclass(frozen=True)
class StatsSnapshot:
    status: str
    tracking_since: Optional[datetime] = None
    observations: dict = field(default_factory=dict)
    daily_reads: tuple = ()
    message: str = ""


def classify_eligibility(note: Note) -> Optional[str]:
    """Classify a scanned note for accounting and for the current report scope."""
    if note.parse_error is not None or note.has_duplicate_id or note.invalid_fields:
        return None
    if note.effective_status in ("draft", "deprecated"):
        return note.effective_status
    if note.default_visible and note.effective_status in VISIBLE_STATUSES:
        return "formal"
    return None


def note_key(note: Note) -> str:
    return f"id:{note.doc_id}" if note.doc_id else f"path:{note.rel_path}"


def utc_isoformat(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_utc(value):
    if not isinstance(value, str):
        raise ValueError("Expected a UTC timestamp")
    parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    if parsed.utcoffset() != timezone.utc.utcoffset(parsed):
        raise ValueError("Expected a UTC timestamp")
    return parsed


def _valid_rel_path(value):
    if not isinstance(value, str) or not value:
        return False
    path = PurePosixPath(value)
    return (
        bool(path.parts) and not path.is_absolute() and ".." not in path.parts
        and path.as_posix() == value
    )


def _observations(rows, tracking_since):
    observations = {}
    for row in rows:
        key, key_type = row["note_key"], row["key_type"]
        if (
            key_type not in ("id", "path") or not isinstance(key, str)
            or not key.startswith(f"{key_type}:") or not key.partition(":")[2]
            or (key_type == "path" and not _valid_rel_path(key.partition(":")[2]))
        ):
            raise ValueError("Invalid note observation identity")
        for field_name in ("first_observed_formal_at", "last_read_at"):
            if row[field_name] is not None:
                row[field_name] = _parse_utc(row[field_name])
                if row[field_name] < tracking_since:
                    raise ValueError("A note timestamp precedes statistics initialization")
        last_read = row["last_read_at"]
        last_path = row["last_read_path"]
        if (last_read is None and last_path is not None) or (last_read is not None and not _valid_rel_path(last_path)):
            raise ValueError("Invalid last read path")
        last_day = last_read.date().isoformat() if last_read is not None else None
        if last_day != row.pop("last_formal_day"):
            raise ValueError("Last formal read time does not match the recorded UTC read days")
        observations[key] = row
    return observations


def _files(root):
    return db.database_files(root, STATS_DATABASE, require_private=True)


def _read_locked(paths, as_of_utc, descriptor, *, include_reads):
    files = _files(paths.state_root)
    if files[""] is None:
        if any(info is not None for info in files.values()):
            return StatsSnapshot("corrupt", message="Usage statistics database has orphaned companion files")
        return StatsSnapshot("not_started")
    if files[""].st_size == 0:
        return StatsSnapshot("corrupt", message="Usage statistics database is empty")

    statements = _DB_CHECKS + ((_FORMAL_READS,) if include_reads else ())
    rows = db.read_snapshot(
        paths.state_root, STATS_DATABASE, tuple((sql, ()) for sql in statements),
        state_lock=descriptor, busy_timeout_ms=0, worker_timeout=1, require_private=True,
    )
    if rows is None:
        return StatsSnapshot("unavailable", message="Usage statistics database changed during inspection")

    checks, objects, metadata, observations, invalid_reads, days = rows[:len(_DB_CHECKS)]
    valid_schema = (
        len(objects) == len(_SCHEMA)
        and {_schema_signature(row["sql"]) for row in objects} == _SCHEMA_SIGNATURES
    )
    if checks != [{"quick_check": "ok"}] or not valid_schema or invalid_reads:
        return StatsSnapshot("corrupt", message="Usage statistics integrity or schema check failed")
    if len(metadata) != 1 or metadata[0]["singleton"] != 1 or metadata[0]["schema_version"] != _SCHEMA_VERSION:
        return StatsSnapshot("corrupt", message="Usage statistics metadata or schema version is invalid")

    meta = metadata[0]
    if paths.config is None or meta["vault_id"] != paths.config.vault_id:
        return StatsSnapshot("vault_mismatch", message="Usage statistics belong to another Vault")
    try:
        tracking_since = _parse_utc(meta["tracking_since"])
    except ValueError:
        return StatsSnapshot("clock_invalid", message="Usage statistics start time is invalid")
    if tracking_since > as_of_utc:
        return StatsSnapshot("clock_invalid", tracking_since, message="Usage statistics start time is in the future")

    try:
        observed = _observations(observations, tracking_since)
        read_days = [date.fromisoformat(row["day"]) for row in days]
        if any(day.isoformat() != row["day"] or day < tracking_since.date() for day, row in zip(read_days, days)):
            raise ValueError("Invalid UTC read day")
    except (TypeError, ValueError) as error:
        return StatsSnapshot("corrupt", message=str(error))
    if any(day > as_of_utc.date() for day in read_days) or any(
        row[name] is not None and row[name] > as_of_utc
        for row in observed.values()
        for name in ("first_observed_formal_at", "last_read_at")
    ):
        return StatsSnapshot("clock_invalid", tracking_since, message="Usage statistics contain future observations")

    elapsed = (as_of_utc - tracking_since).days
    status = "ready" if elapsed >= OBSERVATION_DAYS else "warming_up"
    return StatsSnapshot(status, tracking_since, observed, tuple(rows[-1]) if include_reads else ())


def check_health(paths: RuntimePaths, *, as_of_utc: datetime, include_reads=False) -> StatsSnapshot:
    """Return status and, optionally, formal reads from one disk-write-free snapshot."""
    try:
        with lock_directory(paths.state_root, shared=True, nonblocking=True) as descriptor:
            current = resolve_runtime_paths(state_lock=descriptor)
            if current != paths:
                return StatsSnapshot("unavailable", message="Workspace changed before statistics inspection")
            return _read_locked(paths, as_of_utc, descriptor, include_reads=include_reads)
    except FileNotFoundError:
        if not paths.state_root.exists():
            return StatsSnapshot("not_started")
        return StatsSnapshot("unavailable", message="Usage statistics path changed during inspection")
    except MemKBError as error:
        status = "corrupt" if error.code == "PATH_BOUNDARY_VIOLATION" else "unavailable"
        return StatsSnapshot(status, message=str(error))
    except sqlite3.OperationalError as error:
        if str(error).lower().startswith(("no such table:", "no such column:", "malformed database schema")):
            return StatsSnapshot("corrupt", message=str(error))
        return StatsSnapshot("unavailable", message=str(error))
    except sqlite3.DatabaseError as error:
        return StatsSnapshot("corrupt", message=str(error))
    except (OSError, subprocess.SubprocessError) as error:
        return StatsSnapshot("unavailable", message=str(error))


def _connect(path):
    return sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True, timeout=0, isolation_level=None)


def _apply_read(connection, current, others, status, client, now_utc):
    stamp = utc_isoformat(now_utc)
    formal = []
    downgraded = []
    for note in (current, *others):
        classification = classify_eligibility(note)
        if classification == "formal":
            formal.append((note_key(note), "id" if note.doc_id else "path", stamp))
        elif classification in ("draft", "deprecated"):
            downgraded.append((note_key(note),))

    connection.executemany(
        """INSERT INTO note_observations (note_key, key_type, first_observed_formal_at)
           VALUES (?, ?, ?) ON CONFLICT (note_key) DO UPDATE
           SET first_observed_formal_at = excluded.first_observed_formal_at
           WHERE note_observations.first_observed_formal_at IS NULL""",
        formal,
    )
    connection.executemany(
        "UPDATE note_observations SET first_observed_formal_at = NULL WHERE note_key = ?",
        downgraded,
    )

    key = note_key(current)
    if status == "formal":
        previous, = connection.execute(
            "SELECT last_read_at FROM note_observations WHERE note_key = ?", (key,),
        ).fetchone()
        if previous is None or _parse_utc(previous) <= now_utc:
            connection.execute(
                "UPDATE note_observations SET last_read_at = ?, last_read_path = ? WHERE note_key = ?",
                (stamp, current.rel_path, key),
            )
    else:
        connection.execute(
            "INSERT INTO note_observations (note_key, key_type) VALUES (?, ?) ON CONFLICT DO NOTHING",
            (key, "id" if current.doc_id else "path"),
        )
    connection.execute(
        """INSERT INTO daily_reads (note_key, day, client, read_status, read_count)
           VALUES (?, ?, ?, ?, 1)
           ON CONFLICT (note_key, day, client, read_status)
           DO UPDATE SET read_count = read_count + 1""",
        (key, now_utc.date().isoformat(), client, status),
    )


def _initialize(paths, descriptor, current, others, status, client, now_utc, snapshot_current):
    root = paths.state_root
    with TemporaryDirectory(prefix=".usage-stats-", dir=root) as directory:
        staged = Path(directory) / STATS_DATABASE
        os.close(os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        with closing(_connect(staged)) as connection:
            if connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise sqlite3.OperationalError("Could not enable statistics WAL")
            with db.write_transaction(connection):
                for statement in _SCHEMA:
                    connection.execute(statement)
                connection.execute(
                    "INSERT INTO stats_meta VALUES (1, ?, ?, ?)",
                    (_SCHEMA_VERSION, paths.config.vault_id, utc_isoformat(now_utc)),
                )
                _apply_read(connection, current, others, status, client, now_utc)
            if connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() != (0, 0, 0):
                raise sqlite3.OperationalError("Could not checkpoint the staged statistics database")

        if resolve_runtime_paths(state_lock=descriptor) != paths:
            return
        if any(info is not None for info in _files(root).values()):
            return
        if snapshot_current is not None and not snapshot_current():
            return
        # Publish the closed, committed database without replacing a concurrent initializer.
        os.link(staged, STATS_DATABASE, dst_dir_fd=descriptor, follow_symlinks=False)
        staged.unlink()


def record_read(
    paths: RuntimePaths, current: Note, others, *, client: str, now_utc=None, snapshot_current=None,
) -> None:
    """Record a successful eligible read after the caller has finished index access."""
    status = classify_eligibility(current)
    if status is None or paths.config is None:
        return
    if client not in CLIENTS:
        client = "unknown"

    with lock_directory(paths.state_root, shared=True, nonblocking=True) as descriptor:
        if resolve_runtime_paths(state_lock=descriptor) != paths:
            return
        if snapshot_current is not None and not snapshot_current():
            return
        now_utc = datetime.now(timezone.utc) if now_utc is None else now_utc.astimezone(timezone.utc)
        health = _read_locked(paths, now_utc, descriptor, include_reads=False)
        if health.status == "not_started":
            _initialize(paths, descriptor, current, others, status, client, now_utc, snapshot_current)
        elif health.status in READABLE_STATUSES:
            _files(paths.state_root)
            with closing(_connect(paths.state_root / STATS_DATABASE)) as connection:
                with db.write_transaction(connection):
                    if snapshot_current is None or snapshot_current():
                        _apply_read(connection, current, others, status, client, now_utc)
