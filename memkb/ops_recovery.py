"""Crash-safe workspace backup, restore and confirmed preference purge."""

import errno
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import tempfile
from contextlib import ExitStack, closing, contextmanager
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from . import db, kb_draft, pref_store
from .ops import (
    bound_workspace,
    check_real_directory,
    ensure_private_directory,
    protected_host_paths,
)
from .runtime import (
    RESTORE_MARKER,
    MemKBError,
    atomic_replace_text,
    lock_directory,
    paths_overlap,
    resolve_child_path,
    resolve_runtime_paths,
    verify_directory_lock,
)

_MANIFEST = "manifest.json"
_DATABASES = (pref_store.DATABASE, kb_draft.DRAFT_DATABASE)
RESTORE_WARNING = "Restoring an older snapshot may roll back recent revocations and request receipts."
PURGE_BACKUP_WARNING = "Existing backups may still contain this preference and its related data."
_PURGE_STEPS = ("view", "vacuum", "wal")
_STALE_VIEW_TEMPORARY = re.compile(r"\.USER\.md\.[0-9]+\.[0-9a-f]{32}\.tmp")


def _sync_directory(path):
    # Flush renames and removals independently of the SQLite file data.
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_file(path):
    with path.open("rb") as stream:
        os.fsync(stream.fileno())


def _sync_restore_view(paths):
    _fsync_file(paths.state_root / pref_store.VIEW_PATH)
    _fsync_file(paths.state_root / pref_store.DATABASE)
    wal = paths.state_root / (pref_store.DATABASE + "-wal")
    if wal.exists():
        _fsync_file(wal)
    _sync_directory(paths.state_root / "views")
    _sync_directory(paths.state_root)


def _absolute_backup_path(location):
    try:
        return Path(location).expanduser().absolute()
    except RuntimeError as error:
        raise MemKBError("INVALID_ARGUMENT", f"Cannot expand backup path: {location}") from error


def _backup_path(paths, location):
    path = _absolute_backup_path(location)
    try:
        physical = path.resolve()
    except (OSError, RuntimeError) as error:
        raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Cannot resolve backup path: {path}") from error
    if path.is_symlink() or any(
        paths_overlap(candidate, protected)
        for candidate in (path, physical)
        for protected in (paths.vault_root, *protected_host_paths())
    ):
        raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Unsafe backup path: {path}")
    if paths_overlap(physical, paths.state_root):
        # Only the dedicated directory may hold ordinary backup packages.
        backups = paths.state_root / "backups"
        if backups.resolve() != backups:
            raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a real backup directory: {backups}")
        if physical != backups:
            resolve_child_path(backups, physical)
    return physical


@contextmanager
def _private_reader(directory_fd, name):
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Symbolic link is not a package file: {name}") from error
        raise
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a private regular file: {name}")
        yield stream


@contextmanager
def _directory_fd(path):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        try:
            descriptor = os.open(path.anchor, flags)
            stack.callback(os.close, descriptor)
            for part in path.parts[1:]:
                descriptor = os.open(part, flags, dir_fd=descriptor)
                stack.callback(os.close, descriptor)
        except OSError as error:
            if error.errno in (errno.ELOOP, errno.ENOTDIR):
                raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a real package directory: {path}") from error
            raise
        verify_directory_lock(path, descriptor)
        yield descriptor


@contextmanager
def _private_writer(directory_fd, name):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(os.open(name, flags, 0o600, dir_fd=directory_fd), "wb") as stream:
        yield stream
        stream.flush()
        os.fsync(stream.fileno())


def _package_data(directory_fd, name):
    with _private_reader(directory_fd, name) as stream:
        raw = stream.read(64 * 1024 + 1)
    if len(raw) > 64 * 1024:
        raise ValueError(f"Package metadata is too large: {name}")
    return raw


def _transfer(directory_fd, name, destination_fd=None, *, destination_name=None):
    digest = sha256()
    with _private_reader(directory_fd, name) as source, ExitStack() as stack:
        before = os.fstat(source.fileno())
        target = None if destination_fd is None else stack.enter_context(
            _private_writer(destination_fd, destination_name or name)
        )
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
            if target is not None:
                target.write(chunk)
        after = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if (
            not os.path.samestat(before, after)
            or (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
        ):
            raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Package file changed while reading: {name}")
    return digest.hexdigest()


def _validate_packaged_database(path):
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)) as connection:
        connection.execute("PRAGMA trusted_schema=OFF")
        if connection.execute("PRAGMA foreign_key_check").fetchone():
            raise db.InvalidSnapshot(f"Foreign key check failed for {path.name}")
        if path.name == pref_store.DATABASE:
            return pref_store.validate_snapshot(connection)
        kb_draft.validate_snapshot(connection)
        return None




@contextmanager
def _backup_destination(directory):
    """Stage an entire package beside its destination and publish one directory entry."""
    with ensure_private_directory(Path(directory.anchor), directory.parent) as parent:
        verify_directory_lock(directory.parent, parent)
        try:
            existing = os.open(
                directory.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent,
            )
        except FileNotFoundError:
            pass
        except OSError as error:
            if error.errno in (errno.ENOTDIR, errno.ELOOP):
                raise MemKBError("BACKUP_CONFLICT", f"Backup destination is not a real directory: {directory}") from error
            raise
        else:
            try:
                if os.listdir(existing):
                    raise MemKBError("BACKUP_CONFLICT", f"Backup destination is not empty: {directory}")
            finally:
                os.close(existing)
        name = f".memkb-backup-{uuid4().hex}"
        os.mkdir(name, 0o700, dir_fd=parent)
        stage = directory.parent / name
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        descriptor = os.open(name, flags, dir_fd=parent)
        try:
            yield descriptor
            os.fsync(descriptor)
            verify_directory_lock(directory.parent, parent)
            verify_directory_lock(stage, descriptor)
            try:
                os.rename(name, directory.name, src_dir_fd=parent, dst_dir_fd=parent)
            except OSError as error:
                if error.errno in (errno.EEXIST, errno.ENOTEMPTY, errno.ENOTDIR, errno.EISDIR):
                    raise MemKBError("BACKUP_CONFLICT", f"Backup destination changed: {directory}") from error
                raise
            os.fsync(parent)
        finally:
            try:
                if stage.exists() and os.path.samestat(stage.lstat(), os.fstat(descriptor)):
                    shutil.rmtree(stage)
            finally:
                os.close(descriptor)


def _preserve_database_files(root, name, output_fd, *, prefix):
    originals = {}
    with _directory_fd(root) as source:
        for suffix, info in db.database_files(root, name).items():
            if info is None:
                continue
            filename = f"{prefix}-{name}{suffix}"
            digest = _transfer(source, name + suffix, output_fd, destination_name=filename)
            if digest != _transfer(output_fd, filename):
                raise OSError(f"Rescue copy failed checksum verification: {filename}")
            originals[filename] = digest
    if f"{prefix}-{name}" not in originals:
        raise OSError(f"Database disappeared before it could be preserved: {name}")
    return originals


def _database_damage(error):
    # Python 3.9 does not expose sqlite_errorcode. Only known SQLite corruption
    # diagnostics qualify, never ordinary permission, I/O or busy failures.
    code = getattr(error, "sqlite_errorcode", 0) & 0xFF
    return (
        isinstance(error, db.InvalidSnapshot)
        or code in (11, 26)  # SQLITE_CORRUPT, SQLITE_NOTADB
        or str(error) in ("database disk image is malformed", "file is not a database")
        or str(error).startswith(("malformed database schema", "Could not decode to UTF-8 column"))
    )


def _export_database(root, work, work_fd, output_fd, name, initialize, *, rescue):
    snapshot = work / name
    try:
        # A damaged header is an independent corruption signal. SQLite can
        # otherwise report READONLY_RECOVERY first when old journals exist.
        with _directory_fd(root) as source_fd:
            try:
                with _private_reader(source_fd, name) as stream:
                    header = stream.read(16)
            except FileNotFoundError:
                header = b""
            if header and header != b"SQLite format 3\x00":
                raise db.InvalidSnapshot(f"Invalid SQLite header in {name}")
        present = db.online_backup(root, name, snapshot, initialize)
        try:
            sequence = _validate_packaged_database(snapshot)
        except kb_draft.UninitializedDraft:
            with closing(sqlite3.connect(snapshot)) as connection:
                initialize(connection)
            sequence = _validate_packaged_database(snapshot)
            status = "uninitialized"
        else:
            status = "snapshot" if present else "missing"
    except sqlite3.DatabaseError as error:
        if not rescue or not _database_damage(error):
            raise
        originals = _preserve_database_files(root, name, output_fd, prefix="damaged")
        sequence = pref_store.read_surviving_view_sequence(snapshot) if name == pref_store.DATABASE else None
        return {
            "source_present": True, "status": "damaged", "preserved_files": originals, "reason": str(error),
        }, sequence
    digest = _transfer(work_fd, name, output_fd)
    entry = {"sha256": digest, "source_present": present, "status": status}
    if rescue and status == "uninitialized":
        entry["preserved_files"] = _preserve_database_files(root, name, output_fd, prefix="uninitialized")
    return entry, sequence


def _write_backup(paths, directory, *, rescue=False):
    """Export both stores before atomically publishing the package."""
    manifest = {"version": 1, "vault_id": paths.config.vault_id, "databases": {}}
    sequence = None
    with _backup_destination(directory) as output:
        with tempfile.TemporaryDirectory(prefix=".backup-work-", dir=paths.state_root) as work:
            with _directory_fd(Path(work)) as work_fd:
                for name, initialize in zip(_DATABASES, (pref_store.initialize_schema, kb_draft.initialize_schema)):
                    entry, view_sequence = _export_database(
                        paths.state_root, Path(work), work_fd, output, name, initialize, rescue=rescue,
                    )
                    manifest["databases"][name] = entry
                    if name == pref_store.DATABASE:
                        sequence = view_sequence
        manifest["restorable"] = all(entry["status"] != "damaged" for entry in manifest["databases"].values())
        with _private_writer(output, _MANIFEST) as stream:
            stream.write((json.dumps(manifest, indent=2) + "\n").encode())
    return {"manifest": str(directory / _MANIFEST), **manifest}, sequence


def backup(*, out):
    paths = bound_workspace()
    try:
        with kb_draft.draft_lock(paths), lock_directory(paths.state_root) as descriptor:
            paths = resolve_runtime_paths(state_lock=descriptor)
            package, _ = _write_backup(paths, _backup_path(paths, out))
            return package
    except (OSError, sqlite3.Error) as error:
        raise MemKBError("BACKUP_FAILED", f"Backup failed: {error}") from error


def _manifest_data(raw, vault_id):
    try:
        manifest = json.loads(raw)
        if (
            not isinstance(manifest, dict)
            or type(manifest.get("version")) is not int or manifest["version"] != 1
            or manifest.get("vault_id") != vault_id
            or not isinstance(manifest.get("databases"), dict)
            or set(manifest["databases"]) != set(_DATABASES)
        ):
            raise ValueError("Unsupported manifest or backup belongs to a different workspace")
        if manifest.get("restorable") is False:
            raise ValueError("This rescue package includes damaged originals and is not a restore source")
        for entry in manifest["databases"].values():
            if (
                not isinstance(entry, dict)
                or entry.get("status", "snapshot") not in ("snapshot", "missing", "uninitialized")
                or type(entry.get("source_present")) is not bool
                or not isinstance(entry.get("sha256"), str)
                or not re.fullmatch("[0-9a-f]{64}", entry["sha256"])
            ):
                raise ValueError("Invalid database checksum or source state")
    except (ValueError, RecursionError) as error:
        raise MemKBError("INVALID_BACKUP", f"Invalid backup manifest: {error}") from error
    return manifest, sha256(raw).hexdigest()


def _read_manifest(source_fd, name):
    try:
        return _package_data(source_fd, name)
    except (FileNotFoundError, ValueError) as error:
        raise MemKBError("INVALID_BACKUP", f"Cannot read backup manifest {name}: {error}") from error


def _verify_restore_files(directory, directory_fd, manifest, *, copy_to=None):
    try:
        view_sequence = None
        with ExitStack() as stack:
            copy_fd = None if copy_to is None else stack.enter_context(_directory_fd(copy_to))
            for name in _DATABASES:
                if _transfer(directory_fd, name, copy_fd) != manifest["databases"][name]["sha256"]:
                    raise MemKBError("INVALID_BACKUP", f"Checksum does not match for {name}")
                verify_directory_lock(copy_to or directory, copy_fd if copy_to is not None else directory_fd)
                sequence = _validate_packaged_database((copy_to or directory) / name)
                if sequence is not None:
                    view_sequence = sequence
        return view_sequence
    except (FileNotFoundError, sqlite3.Error) as error:
        raise MemKBError("INVALID_BACKUP", f"Invalid database snapshot: {error}") from error


def _begin_restore(paths, source, requested):
    root = paths.state_root
    check_real_directory(root / Path(pref_store.VIEW_PATH).parent)
    disk_sequence = pref_store.read_view_sequence(paths) or 0
    staging = Path(tempfile.mkdtemp(prefix=".restore-data-", dir=root))
    try:
        with _directory_fd(source.parent) as source_fd, _directory_fd(staging) as staging_fd:
            raw = _read_manifest(source_fd, source.name)
            manifest, identity = _manifest_data(raw, paths.config.vault_id)
            backup_seq = _verify_restore_files(source.parent, source_fd, manifest, copy_to=staging)
            with _private_writer(staging_fd, _MANIFEST) as stream:
                stream.write(raw)
            os.fsync(staging_fd)
        backups = _backup_path(paths, root / "backups")
        current, current_seq = _write_backup(paths, backups / f"before-restore-{uuid4().hex}", rescue=True)
        sequence = max(backup_seq, current_seq or 0, disk_sequence) + 1
        if sequence >= 2**63 - 1:
            raise MemKBError("RESTORE_FAILED", "Preference view sequence has no space for the next preference write")
        state = {
            "identity": identity, "source": str(requested), "directory": staging.name, "sequence": sequence,
            "previous_backup": current["manifest"], "pre_backup_databases": current["databases"],
        }
        # The exclusive state lock guarantees a single publisher. A rename
        # creates the marker with link count one even if killed immediately.
        atomic_replace_text(root, RESTORE_MARKER, json.dumps(state) + "\n")
        return state, staging
    except BaseException:
        if not (root / RESTORE_MARKER).exists():
            shutil.rmtree(staging)
        raise


def _restore_state(root_fd):
    try:
        state = json.loads(_package_data(root_fd, RESTORE_MARKER))
        if (
            not isinstance(state, dict)
            or not isinstance(state.get("directory"), str)
            or not re.fullmatch(r"\.restore-data-[A-Za-z0-9_]+", state["directory"])
            or not isinstance(state.get("identity"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", state["identity"])
            or not isinstance(state.get("source"), str)
            or not Path(state["source"]).is_absolute()
            or type(state.get("sequence")) is not int or not 1 <= state["sequence"] < 2**63 - 1
            or not isinstance(state.get("previous_backup"), str)
            or not isinstance(state.get("pre_backup_databases"), dict)
        ):
            raise ValueError("Invalid recovery marker")
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError) as error:
        raise MemKBError("RESTORE_FAILED", f"Cannot read recovery marker: {error}") from error
    return state


def _resume_restore(paths, state, source, requested):
    try:
        with _directory_fd(source.parent) as source_fd:
            raw = _package_data(source_fd, source.name)
    except FileNotFoundError:
        if str(requested) != state["source"]:
            raise MemKBError("RESTORE_IN_PROGRESS", "Retry the incomplete restore using its original manifest path")
    except ValueError as error:
        raise MemKBError("RESTORE_IN_PROGRESS", "The selected manifest differs from the ongoing restore") from error
    else:
        if sha256(raw).hexdigest() != state["identity"]:
            raise MemKBError("RESTORE_IN_PROGRESS", "The selected manifest differs from the ongoing restore")
    staging = resolve_child_path(paths.state_root, state["directory"])
    if staging != paths.state_root / state["directory"]:
        raise MemKBError("PATH_BOUNDARY_VIOLATION", f"Expected a real recovery staging directory: {staging}")
    with _directory_fd(staging) as staging_fd:
        manifest, identity = _manifest_data(_read_manifest(staging_fd, _MANIFEST), paths.config.vault_id)
        if identity != state["identity"]:
            raise MemKBError("RESTORE_FAILED", "Private recovery manifest checksum differs from the marker")
        _verify_restore_files(staging, staging_fd, manifest)
    return staging


def _replace_live_database(root, staging, name):
    # WAL and rollback journals from the previous inode must never be used
    # with the snapshot. The recovery marker remains visible across every step.
    files = db.database_files(root, name)
    with _directory_fd(root) as root_fd, _directory_fd(staging) as staging_fd:
        temporary = f".publish-{uuid4().hex}"
        try:
            _transfer(staging_fd, name, staging_fd, destination_name=temporary)
            verify_directory_lock(root, root_fd)
            for suffix, info in files.items():
                if suffix and info is not None:
                    os.unlink(name + suffix, dir_fd=root_fd)
            os.replace(temporary, name, src_dir_fd=staging_fd, dst_dir_fd=root_fd)
            os.fsync(root_fd)
        finally:
            try:
                os.unlink(temporary, dir_fd=staging_fd)
            except FileNotFoundError:
                pass


def _publish_restored_view(paths, sequence, descriptor):
    snapshot = pref_store.prepare_restored_view(paths, sequence, descriptor)
    warning = pref_store.refresh_view(paths, snapshot, state_lock=descriptor, restoring=True)
    if warning is not None:
        raise MemKBError("RESTORE_FAILED", warning)
    _sync_restore_view(paths)


def restore(*, source, confirm):
    if confirm is not True:
        raise MemKBError("CONFIRMATION_REQUIRED", f"{RESTORE_WARNING} Rerun with --confirm to continue.")
    paths = bound_workspace(restoring=True)
    root = paths.state_root
    try:
        with kb_draft.draft_lock(paths, allow_restore=True), lock_directory(root) as descriptor:
            paths = resolve_runtime_paths(state_lock=descriptor, allow_restore=True)
            requested = _absolute_backup_path(source)
            source_path = _backup_path(paths, requested)
            state = _restore_state(descriptor)
            if state is None:
                state, staging = _begin_restore(paths, source_path, requested)
            else:
                staging = _resume_restore(paths, state, source_path, requested)
            # Also sync on retry if the first process exited just after publishing the marker.
            os.fsync(descriptor)
            for name in _DATABASES:
                verify_directory_lock(root, descriptor)
                _replace_live_database(root, staging, name)
            _publish_restored_view(paths, state["sequence"], descriptor)
            os.unlink(RESTORE_MARKER, dir_fd=descriptor)
            os.fsync(descriptor)
            # Once the marker is removed, the complete restored state stands
            # on its own. Cleanup may be interrupted without invalidating it.
            shutil.rmtree(staging, ignore_errors=True)
        return {
            "previous_backup": state["previous_backup"], "view_sequence": state["sequence"],
            "pre_backup_databases": state["pre_backup_databases"],
        }
    except (OSError, sqlite3.Error) as error:
        raise MemKBError("RESTORE_FAILED", f"Restore failed: {error}") from error


def _refresh_purged_view(paths, state_lock):
    snapshot = pref_store.purge_view_snapshot(paths, state_lock)
    if pref_store.refresh_view(paths, snapshot, state_lock=state_lock, force=True) is not None:
        raise MemKBError("VIEW_SYNC_FAILED", "Could not publish the preference view")
    with _directory_fd(paths.state_root / "views") as directory:
        # A previous process can exit between writing and replacing USER.md.
        # The workspace lock makes the application's leftover files safe to remove.
        for name in os.listdir(directory):
            if _STALE_VIEW_TEMPORARY.fullmatch(name):
                os.unlink(name, dir_fd=directory)
        with _private_reader(directory, pref_store.VIEW_NAME) as view:
            os.fsync(view.fileno())
        os.fsync(directory)
    os.fsync(state_lock)


def _maintain_preference_purge(paths, state_lock, progress):
    digest = progress["target_digest"]
    pending = list(_PURGE_STEPS[_PURGE_STEPS.index(progress["next_step"]):])
    if pending[0] != "view":
        # A preference write between attempts may have committed without publishing.
        pending.insert(0, "view")
    operations = {
        "view": _refresh_purged_view,
        "vacuum": pref_store.vacuum_after_purge,
        "wal": lambda paths, lock: pref_store.finish_preference_purge(paths, lock, digest),
    }
    while pending:
        try:
            operations[pending[0]](paths, state_lock)
            if len(pending) > 1 and pending[1] != progress["next_step"]:
                pref_store.purge_step_completed(paths, state_lock, digest, pending[1])
        except (MemKBError, OSError, sqlite3.Error):
            break
        pending.pop(0)
    return {
        "status": "maintenance_pending" if pending else "complete",
        "deleted": True,
        "affected": {"preferences": 1, **{name: progress[name] for name in ("history", "candidates", "receipts")}},
        "pending_steps": pending,
        "backup_warning": PURGE_BACKUP_WARNING,
    }


def purge_pref(*, pref_id, confirm):
    """Remove one explicitly confirmed preference through the maintenance CLI."""
    if confirm is not True:
        raise MemKBError("CONFIRMATION_REQUIRED", "Specify the target preference ID and rerun with --confirm")
    pref_store.validate_pref_id(pref_id)
    paths = resolve_runtime_paths()
    try:
        with db.state_access(paths.state_root) as state_lock:
            try:
                progress = pref_store.begin_preference_purge(paths, state_lock, pref_id)
            except sqlite3.OperationalError as error:
                if str(error) not in ("database is locked", "database table is locked"):
                    raise
                raise MemKBError(
                    "PURGE_BUSY",
                    "SQLite is locked. This attempt could not verify purge progress. "
                    "Any previous committed deletion remains in effect. Retry with the same confirmation after the lock clears.",
                ) from error
            if progress is None:
                return {"status": "not_found", "deleted": False, "backup_warning": PURGE_BACKUP_WARNING}
            return _maintain_preference_purge(paths, state_lock, progress)
    except (OSError, sqlite3.Error, subprocess.SubprocessError, ValueError, RecursionError) as error:
        raise MemKBError("PURGE_FAILED", "Could not process the preference purge. Retry with the same confirmation.") from error
