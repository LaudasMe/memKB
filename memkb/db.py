"""SQLite connection policy, transactions, read-only access and online backup."""

import json
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import closing, contextmanager, nullcontext, suppress
from pathlib import Path

from .runtime import MemKBError, lock_directory, resolve_child_path, resolve_runtime_paths

BUSY_TIMEOUT_MS = 5000


class InvalidSnapshot(sqlite3.DatabaseError):
    """Raised when a packaged SQLite snapshot fails structural or content validation."""
_SQLITE_BUSY_OR_LOCKED = (5, 6)  # SQLite result codes available before Python 3.11

# SQLite's exclusive locking mode keeps the WAL index in memory. The child
# exits without closing SQLite, which would checkpoint and change live files.
_READ_WORKER = """
import errno
import fcntl
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

# The POSIX SQLite VFS locks the pending, reserved and shared bytes here.
# Hold all of them while checking for a WAL so a concurrent SQLite writer
# cannot create, delete or checkpoint it between the check and the SELECT.
def lock_database(descriptor, deadline):
    pending_byte = 0x40000000
    while True:
        try:
            fcntl.lockf(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB, 512, pending_byte)
            return
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise sqlite3.OperationalError("database is locked") from error
            time.sleep(min(0.01, remaining))

database, timeout_ms, queries = json.load(sys.stdin)
path = Path(database)
exit_code = 1
try:
    try:
        # Keep the guard descriptor open for the entire process lifetime.
        descriptor = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
        deadline = time.monotonic() + timeout_ms / 1000
        lock_database(descriptor, deadline)
        journal = Path(database + "-journal")
        if journal.exists() and journal.stat().st_size:
            raise sqlite3.OperationalError("SQLite rollback journal requires recovery before reading")
        # With no WAL, SQLite's normal writable open would create one. The
        # native database lock stabilizes the main file for an immutable read.
        options = "mode=rw" if Path(database + "-wal").exists() else "mode=ro&immutable=1"
        # The guard already owns SQLite's file lock. unix-none avoids taking a
        # second lock on another descriptor, which can conflict on macOS.
        connection = sqlite3.connect(
            f"{path.as_uri()}?{options}&vfs=unix-none", uri=True,
            timeout=max(0, deadline - time.monotonic()), isolation_level=None,
        )
        if connection.execute("PRAGMA locking_mode=EXCLUSIVE").fetchone()[0] != "exclusive":
            raise sqlite3.OperationalError("Could not enable exclusive SQLite snapshot access")
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA temp_store=MEMORY")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")
        rows = [
            [dict(row) for row in connection.execute(statement, parameters)]
            for statement, parameters in queries
        ]
        output = json.dumps({"rows": rows})
    except sqlite3.Error as error:
        output = json.dumps({"error_type": type(error).__name__, "message": str(error)})
    except OSError as error:
        output = json.dumps({"error_type": "OperationalError", "message": str(error)})
    except (TypeError, ValueError) as error:
        output = json.dumps({"error_type": "DatabaseError", "message": str(error)})
    sys.stdout.write(output)
    sys.stdout.flush()
    exit_code = 0
finally:
    os._exit(exit_code)
"""


def _regular_file(root, path):
    resolve_child_path(root, path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a real database file: {path}")
    return info


def database_files(root, name, *, require_private=False):
    """Inspect main, -wal, -shm and -journal regular files."""
    path = root / name
    files = {
        suffix: _regular_file(root, path.with_name(path.name + suffix))
        for suffix in ("", "-wal", "-shm", "-journal")
    }
    if require_private:
        for suffix, info in files.items():
            if info is not None and info.st_nlink != 1:
                raise MemKBError(
                    "PATH_BOUNDARY_VIOLATION", f"Expected a private database file: {root / (name + suffix)}",
                )
    return files


def _connect(path, options):
    return sqlite3.connect(
        f"{path.as_uri()}?{options}",
        uri=True,
        timeout=BUSY_TIMEOUT_MS / 1000,
        isolation_level=None,
    )


def _configure(connection):
    connection.row_factory = sqlite3.Row
    connection.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    connection.execute("PRAGMA foreign_keys=ON")


@contextmanager
def state_access(root: Path, *, shared=False, create=False):
    """Lock one operation, even when its databases have not been initialized."""
    if create:
        root.mkdir(parents=True, exist_ok=True)
    with lock_directory(root, shared=shared) if root.exists() else nullcontext() as descriptor:
        resolve_runtime_paths(state_lock=descriptor)
        yield descriptor


@contextmanager
def write_connection(root: Path, name: str, *, create=True, state_lock=None, allow_restore=False):
    """Hold or borrow the workspace lock throughout SQLite and WAL cleanup."""
    database_files(root, name)
    if create:
        root.mkdir(parents=True, exist_ok=True)
    lock = lock_directory(root) if state_lock is None else nullcontext(state_lock)
    with lock as descriptor:
        resolve_runtime_paths(state_lock=descriptor, allow_restore=allow_restore)
        database_files(root, name)
        with closing(_connect(root / name, "mode=rwc" if create else "mode=rw")) as connection:
            _configure(connection)
            if connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise sqlite3.OperationalError("Could not enable SQLite WAL")
            yield connection


def read_snapshot(
    root: Path, name: str, queries, *, state_lock=None, allow_restore=False,
    busy_timeout_ms=None, worker_timeout=None, require_private=False,
):
    """Execute internal SELECTs in a disk-write-free SQLite transaction."""
    if busy_timeout_ms is None:
        busy_timeout_ms = BUSY_TIMEOUT_MS
    lock = state_access(root, shared=True) if state_lock is None else nullcontext(state_lock)
    with lock as descriptor:
        if descriptor is None:
            return None
        resolve_runtime_paths(state_lock=descriptor, allow_restore=allow_restore)
        files = database_files(root, name, require_private=require_private)
        if files[""] is None:
            return None
        journal = files["-journal"]
        if journal is not None and journal.st_size:
            raise sqlite3.OperationalError("SQLite rollback journal requires recovery before reading")
        completed = subprocess.run(
            [sys.executable, "-I", "-B", "-c", _READ_WORKER],
            input=json.dumps([str(root / name), busy_timeout_ms, queries]),
            capture_output=True,
            text=True,
            timeout=busy_timeout_ms / 1000 + 5 if worker_timeout is None else worker_timeout,
            check=True,
            pass_fds=(descriptor,),
        )
    result = json.loads(completed.stdout)
    if "error_type" in result:
        error_type = getattr(sqlite3, result["error_type"], sqlite3.DatabaseError)
        raise error_type(result["message"])
    return result["rows"]


@contextmanager
def write_transaction(connection: sqlite3.Connection):
    """Commit an explicit write or propagate the original failure."""
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield
        connection.commit()
    except BaseException:
        if connection.in_transaction:
            with suppress(sqlite3.Error):
                connection.rollback()
        raise


def online_backup(root, name, destination, initialize):
    """Write one standalone SQLite snapshot and report whether it came from a live file."""
    files = database_files(root, name)
    for suffix, info in files.items():
        if info is not None and info.st_nlink != 1:
            raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a private database file: {root / (name + suffix)}")
    exists = files[""] is not None
    with closing(_connect(destination, "mode=rwc")) as target:
        _configure(target)
        if exists:
            with closing(_connect(root / name, "mode=ro")) as source:
                _configure(source)
                deadline = time.monotonic() + BUSY_TIMEOUT_MS / 1000

                def progress(status, _remaining, _total):
                    if status in _SQLITE_BUSY_OR_LOCKED and time.monotonic() >= deadline:
                        raise sqlite3.OperationalError("Timed out waiting for SQLite backup")

                source.backup(target, pages=128, progress=progress, sleep=0.05)
        else:
            with write_transaction(target):
                initialize(target)
        if target.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
            raise sqlite3.OperationalError("Could not make a standalone SQLite snapshot")
    destination.chmod(0o600)
    return exists
