"""Backup, crash-safe restore, vault snapshots and confirmed preference purge tests."""

import io
import json
import os
import selectors
import signal
import sqlite3
import subprocess
import sys
import unittest
from contextlib import ExitStack, closing, contextmanager, redirect_stdout
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from helpers import REPO, isolated_workspace, snapshot_paths
from memkb import cli as memkb_cli
from memkb import db, ops_recovery, pref_store, runtime


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.ws = stack.enter_context(isolated_workspace())
        stack.enter_context(patch.dict(os.environ, self.ws.env, clear=True))
        before = snapshot_paths(*self.ws.external_paths)
        self.addCleanup(lambda: self.assertEqual(before, snapshot_paths(*self.ws.external_paths)))
        self.assertEqual(0, self.ws.init().returncode)
        self.preference = self.ws.state / "preferences.sqlite"
        self.drafts = self.ws.state / "draft_state.sqlite"
        self.view = self.ws.state / "views/USER.md"
        self.manifest = self.ws.root / "export/manifest.json"
        self.draft_args = (
            "kb", "write-draft", "--request-id", "first-draft", "--title", "Synthetic index fixture",
            "--doc-type", "concept", "--summary", "Restore and reindex",
            "--body-md", "## 定义\nSynthetic definition\n\n## 使用场景\nSynthetic usage\n\n## 示例\nSynthetic evidence\n",
            "--tags", "synthetic", "--source-note", "Generated fixture",
        )

    def result(self, *args):
        return self.ws.run([str(self.ws.entry), *map(str, args)])

    def output(self, *args):
        completed = self.result(*args)
        self.assertEqual(0, completed.returncode, completed.stderr)
        return json.loads(completed.stdout)

    def set_preference(self, statement, request):
        return self.output(
            "pref", "upsert", "--request-id", request, "--statement", statement,
            "--source-quote", statement, "--source-client", "cli",
        )

    def test_purge_requires_confirmation_and_a_live_target_without_any_writes(self):
        target = self.set_preference("Synthetic preference for refusal", "purge-refusal")["pref_id"]
        self.output("backup", "--out", self.manifest.parent)
        before = snapshot_paths(self.ws.root)
        self.assertIn("CONFIRMATION_REQUIRED", self.result("purge-pref", "--pref-id", target).stderr)
        self.assertIn("INVALID_ARGUMENT", self.result("purge-pref", "--confirm").stderr)
        response = self.output("purge-pref", "--pref-id", "pref_000000000000", "--confirm")
        self.assertEqual(("not_found", False), (response["status"], response["deleted"]))
        self.assertEqual(before, snapshot_paths(self.ws.root))

        self.preference.unlink()
        before = snapshot_paths(self.ws.root)
        response = self.output("purge-pref", "--pref-id", target, "--confirm")
        self.assertEqual(("not_found", False), (response["status"], response["deleted"]))
        self.assertEqual(before, snapshot_paths(self.ws.root))
        cold = self.ws.root / "absent-state"
        result = self.ws.run([str(self.ws.entry), "purge-pref", "--pref-id", target, "--confirm"],
                             env={**self.ws.env, "MEMKB_ROOT": str(cold)})
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("not_found", json.loads(result.stdout)["status"])
        self.assertFalse(cold.exists())

    def test_purge_removes_current_sqlite_and_view_residue_preserving_5_1_backups(self):
        old_statement = "Synthetic prior sensitive marker 93d2"
        new_statement = "Synthetic latest sensitive marker 0fd1"
        request = "synthetic-request-a542"
        target = self.set_preference(old_statement, request)["pref_id"]
        self.output("pref", "upsert", "--request-id", "synthetic-edit-4a7c", "--pref-id", target,
                    "--expected-version", 1, "--statement", new_statement,
                    "--source-quote", "Synthetic current user quote edaa", "--source-client", "cli")
        evidence = "Synthetic candidate evidence 7791"
        candidate = self.output("candidate", "append", "--request-id", "synthetic-candidate-3cce",
                                "--related-pref-id", target, "--proposed-statement", "Synthetic suggestion 5be1",
                                "--evidence-summary", evidence, "--source-client", "cli")
        retained = self.set_preference("Synthetic unrelated retained preference", "keep-after-purge")
        self.output(*self.draft_args)
        # A Story 5.1 preference database has neither optional purge table.
        with closing(sqlite3.connect(self.preference)) as connection, connection:
            for table in pref_store._PURGE_TABLES:
                connection.execute(f"DROP TABLE {table}")
        self.output("backup", "--out", self.manifest.parent)
        recovery = self.output("restore", "--from", self.manifest, "--confirm")
        previous = Path(recovery["previous_backup"]).parent
        backups = snapshot_paths(self.manifest.parent, previous)
        orphan = self.view.parent / f".USER.md.123.{('a' * 32)}.tmp"
        orphan.write_bytes(self.view.read_bytes())
        keep = self.view.parent / "unrelated.tmp"
        keep.write_text("Synthetic unrelated file")
        vault = snapshot_paths(self.ws.vault)
        draft = snapshot_paths(self.drafts)
        markers = (old_statement, new_statement, target, candidate["candidate_id"], request, evidence,
                   "Synthetic current user quote edaa", "Synthetic suggestion 5be1")

        result = self.output("purge-pref", "--pref-id", target, "--confirm")
        self.assertEqual(("complete", True, []), (result["status"], result["deleted"], result["pending_steps"]))
        self.assertEqual({"preferences": 1, "history": 1, "candidates": 1, "receipts": 3}, result["affected"])
        self.assertIn("Existing backups may still contain", result["backup_warning"])
        self.assertFalse(orphan.exists())
        self.assertEqual("Synthetic unrelated file", keep.read_text())
        for path in self.preference.parent.glob("preferences.sqlite*"):
            for marker in markers:
                self.assertNotIn(marker.encode(), path.read_bytes(), path.name)
        wal = self.preference.with_name(self.preference.name + "-wal")
        self.assertFalse(wal.exists() and wal.stat().st_size)
        self.assertFalse(self.preference.with_name(self.preference.name + "-journal").exists())
        for marker in markers:
            self.assertNotIn(marker, self.view.read_text())
        for directory in (self.manifest.parent, previous):
            with closing(sqlite3.connect(f"{(directory / self.preference.name).as_uri()}?immutable=1", uri=True)) as copy:
                self.assertEqual((new_statement,), copy.execute(
                    "SELECT statement FROM shared_preferences WHERE pref_id = ?", (target,),
                ).fetchone())
        self.assertEqual(backups, snapshot_paths(self.manifest.parent, previous))
        self.assertEqual(vault, snapshot_paths(self.ws.vault))
        self.assertEqual(draft, snapshot_paths(self.drafts))
        live = self.output("pref", "read", "--render-markdown")
        self.assertEqual([retained["pref_id"]], [row["pref_id"] for row in live["preferences"]])
        self.assertTrue(live["view_sync_status"]["up_to_date"])
        self.assertEqual(live["markdown"], self.view.read_text().split("\n", 1)[1])

        clean = self.ws.root / "after-cleaning"
        self.output("backup", "--out", clean)
        self.output("restore", "--from", clean / "manifest.json", "--confirm")
        replay = self.result("pref", "upsert", "--request-id", request, "--statement", old_statement,
                             "--source-quote", old_statement, "--source-client", "cli")
        self.assertEqual(1, replay.returncode)
        self.assertIn("REQUEST_PURGED", replay.stderr)
        self.assertTrue(all(marker not in replay.stderr for marker in markers))
        before = snapshot_paths(self.ws.root)
        self.assertEqual("not_found", self.output("purge-pref", "--pref-id", target, "--confirm")["status"])
        self.assertEqual(before, snapshot_paths(self.ws.root))

    def test_purge_resumes_view_vacuum_and_locked_wal_across_processes(self):
        marker = "Synthetic interrupted purge 7f96"
        target = self.set_preference(marker, "purge-interrupted")["pref_id"]
        args = ["purge-pref", "--pref-id", target, "--confirm"]
        with patch.object(pref_store, "atomic_replace_text", side_effect=OSError("injected view failure")):
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(1, memkb_cli.main(args))
            pending = json.loads(output.getvalue())
        self.assertEqual(("maintenance_pending", True, ["view", "vacuum", "wal"]),
                         (pending["status"], pending["deleted"], pending["pending_steps"]))
        self.assertIn(marker, self.view.read_text())
        self.assertEqual([], self.output("pref", "read")["preferences"])

        script = """
import sqlite3
import sys
from contextlib import closing, contextmanager
sys.path.insert(0, sys.argv[1])
from memkb import cli, db, pref_store
vacuum = pref_store.vacuum_after_purge
def locked_vacuum(paths, lock):
    statements = []
    write_connection = db.write_connection
    @contextmanager
    def traced_connection(*args, **kwargs):
        with write_connection(*args, **kwargs) as connection:
            connection.set_trace_callback(statements.append)
            yield connection
    with closing(sqlite3.connect(paths.state_root / pref_store.DATABASE)) as writer:
        writer.execute('BEGIN IMMEDIATE')
        db.BUSY_TIMEOUT_MS = 50
        db.write_connection = traced_connection
        try:
            vacuum(paths, lock)
        finally:
            db.write_connection = write_connection
            assert 'VACUUM' in statements, statements
pref_store.vacuum_after_purge = locked_vacuum
raise SystemExit(cli.main(sys.argv[2:]))
"""
        result = self.ws.run([sys.executable, "-I", "-B", "-c", script, str(REPO), *args])
        self.assertEqual(1, result.returncode, result.stderr)
        retried = json.loads(result.stdout)
        self.assertEqual(["vacuum", "wal"], retried["pending_steps"])
        self.assertEqual(pending["affected"], retried["affected"])
        self.assertNotIn(marker, self.view.read_text())

        latest = "Synthetic preference committed between purge attempts"
        with patch.object(pref_store, "atomic_replace_text", side_effect=OSError("injected view failure")):
            written = pref_store.pref_upsert_direct(request_id="between-purge-attempts", statement=latest,
                                                     source_quote=latest, source_client="cli")
            self.assertIn("view_sync_warning", written)
            self.assertNotIn(latest, self.view.read_text())
            view_pending = ops_recovery.purge_pref(pref_id=target, confirm=True)
        self.assertEqual(["view", "vacuum", "wal"], view_pending["pending_steps"])

        finish = pref_store.finish_preference_purge

        with closing(sqlite3.connect(self.preference, isolation_level=None)) as reader, \
                patch.object(db, "BUSY_TIMEOUT_MS", 50):
            def hold_sqlite_reader(paths, lock, digest):
                reader.execute("UPDATE view_sync_meta SET updated_at = '2001-01-01T00:00:00Z'")
                reader.execute("BEGIN")
                reader.execute("SELECT updated_at FROM view_sync_meta").fetchall()
                finish(paths, lock, digest)

            with patch.object(pref_store, "finish_preference_purge", side_effect=hold_sqlite_reader):
                wal_pending = ops_recovery.purge_pref(pref_id=target, confirm=True)
            before_busy_retry = snapshot_paths(self.ws.state)
            with self.assertRaisesRegex(runtime.MemKBError, "previous committed deletion remains") as blocked:
                ops_recovery.purge_pref(pref_id=target, confirm=True)
            self.assertEqual("PURGE_BUSY", blocked.exception.code)
            self.assertEqual(before_busy_retry, snapshot_paths(self.ws.state))
        self.assertEqual(["wal"], wal_pending["pending_steps"])
        self.assertEqual(pending["affected"], wal_pending["affected"])
        self.assertIn(latest, self.view.read_text())
        self.assertEqual("complete", self.output(*args)["status"])
        self.assertNotIn(marker.encode(), self.preference.read_bytes())
        wal = self.preference.with_name(self.preference.name + "-wal")
        self.assertFalse(wal.exists() and wal.stat().st_size)

    def test_purge_recovers_after_kill_during_wal_progress_deletion(self):
        marker = "Synthetic final WAL transaction crash 9791"
        target = self.set_preference(marker, "purge-killed-in-wal")["pref_id"]
        args = ("purge-pref", "--pref-id", target, "--confirm")
        script = """
import os
import signal
import sys
from contextlib import contextmanager
sys.path.insert(0, sys.argv[1])
from memkb import cli, db, pref_store
finish = pref_store.finish_preference_purge
transaction = db.write_transaction

@contextmanager
def interrupt(connection):
    with transaction(connection):
        yield
        os.kill(os.getpid(), signal.SIGKILL)

def interrupt_finish(*args):
    db.write_transaction = interrupt
    finish(*args)

pref_store.finish_preference_purge = interrupt_finish
raise SystemExit(cli.main(sys.argv[2:]))
"""
        killed = self.ws.run([sys.executable, "-I", "-B", "-c", script, str(REPO), *args])
        self.assertEqual(-signal.SIGKILL, killed.returncode, killed.stderr)
        self.assertFalse(self.preference.with_name(self.preference.name + "-journal").exists())
        for path in self.ws.state.glob("preferences.sqlite*"):
            self.assertNotIn(marker.encode(), path.read_bytes())
        with closing(sqlite3.connect(self.preference)) as recovery:
            self.assertEqual(("wal",), recovery.execute("PRAGMA journal_mode").fetchone())
            self.assertEqual([("wal",)], recovery.execute(
                f"SELECT next_step FROM {pref_store._PURGE_PROGRESS}",
            ).fetchall())
        self.assertEqual("complete", self.output(*args)["status"])
        with closing(sqlite3.connect(self.preference)) as ready:
            self.assertEqual(("wal",), ready.execute("PRAGMA journal_mode").fetchone())
            self.assertEqual([], ready.execute(f"SELECT * FROM {pref_store._PURGE_PROGRESS}").fetchall())
        self.assertEqual("not_found", self.output(*args)["status"])

    def test_purge_completion_allows_reader_to_pin_only_new_wal_metadata(self):
        marker = "Synthetic checkpoint metadata fixture 580c"
        target = self.set_preference(marker, "purge-optional-checkpoint")["pref_id"]
        wal = self.preference.with_name(self.preference.name + "-wal")
        finish = pref_store.finish_preference_purge
        transaction = db.write_transaction

        def hold_reader_after_commit(*args):
            with closing(sqlite3.connect(self.preference, isolation_level=None)) as reader, \
                    patch.object(db, "BUSY_TIMEOUT_MS", 50):
                @contextmanager
                def pin_after_commit(connection):
                    with transaction(connection):
                        yield
                    reader.execute("BEGIN")
                    self.assertEqual([], reader.execute(f"SELECT * FROM {pref_store._PURGE_PROGRESS}").fetchall())

                with patch.object(db, "write_transaction", pin_after_commit):
                    finish(*args)
                self.assertGreater(wal.stat().st_size, 0)
                self.assertNotIn(marker.encode(), wal.read_bytes())

        with patch.object(pref_store, "finish_preference_purge", side_effect=hold_reader_after_commit):
            result = ops_recovery.purge_pref(pref_id=target, confirm=True)
        self.assertEqual(("complete", []), (result["status"], result["pending_steps"]))

    def test_online_backup_restore_and_reindex(self):
        self.set_preference("Original preference", "initial")
        draft = self.output(*self.draft_args)
        formal = self.ws.vault / "40-concepts/formal fixture.md"
        formal.write_text("---\nid: formal-fixture\nstatus: verified\n---\nSynthetic search evidence.\n")
        before_search = self.output("kb", "search", "--query", "search evidence")
        with closing(sqlite3.connect(self.preference)) as pref, closing(sqlite3.connect(self.drafts)) as work:
            for database in (pref, work):
                database.execute("PRAGMA wal_autocheckpoint=0")
                database.execute("BEGIN IMMEDIATE")
            pref.execute("UPDATE shared_preferences SET confirmation_note = 'live WAL preference'")
            work.execute("UPDATE draft_idempotency SET updated_at = 'live WAL draft'")
            pref.commit()
            work.commit()
            for path in (self.preference, self.drafts):
                self.assertGreater(Path(str(path) + "-wal").stat().st_size, 0)

            exported = self.output("backup", "--out", self.manifest.parent)
            self.assertEqual(str(self.manifest), exported["manifest"])
            for path, sql, expected in (
                (self.preference, "SELECT confirmation_note FROM shared_preferences", "live WAL preference"),
                (self.drafts, "SELECT updated_at FROM draft_idempotency", "live WAL draft"),
            ):
                with closing(sqlite3.connect(self.manifest.parent / path.name)) as copy:
                    self.assertEqual(expected, copy.execute(sql).fetchone()[0])

        self.set_preference("A later preference", "later")
        before_seq = self.output("pref", "read")["view_sync_status"]["last_commit_seq"]
        self.drafts.unlink()
        before_vault = snapshot_paths(self.ws.vault)
        restored = self.output("restore", "--from", self.manifest, "--confirm")
        recovery = json.loads(Path(restored["previous_backup"]).read_text())
        self.assertFalse(recovery["databases"][self.drafts.name]["source_present"])
        self.assertGreater(restored["view_sequence"], before_seq)
        preferences = self.output("pref", "read", "--render-markdown")
        self.assertEqual(["Original preference"], [row["statement"] for row in preferences["preferences"]])
        self.assertTrue(preferences["view_sync_status"]["up_to_date"])
        self.assertEqual(preferences["markdown"], self.view.read_text().split("\n", 1)[1])
        self.assertEqual(draft, self.output(*self.draft_args))

        (self.ws.state / "kb-index.sqlite").unlink()
        unavailable = self.ws.root / "temporarily moved Vault"
        self.ws.vault.rename(unavailable)
        try:
            self.assertIn("VAULT_UNAVAILABLE", self.result("reindex").stderr)
            self.assertEqual(1, len(self.output("pref", "read")["preferences"]))
            self.set_preference("Still writable", "outage")
        finally:
            unavailable.rename(self.ws.vault)
        self.assertGreaterEqual(self.output("reindex")["note_count"], 2)
        with closing(sqlite3.connect(self.ws.state / "kb-index.sqlite")) as database:
            indexed = database.execute("SELECT rel_path FROM kb_docs WHERE doc_id = 'formal-fixture'").fetchone()
        self.assertEqual(("40-concepts/formal fixture.md",), indexed)
        self.assertEqual(before_search, self.output("kb", "search", "--query", "search evidence"))
        self.assertEqual(draft, self.output(*self.draft_args))
        self.assertEqual(before_vault, snapshot_paths(self.ws.vault))

    def test_invalid_restore_inputs_preserve_current_both_databases(self):
        self.set_preference("Preserved preference", "preserve")
        self.output(*self.draft_args)
        self.output("backup", "--out", self.manifest.parent)
        good_manifest = self.manifest.read_bytes()
        snapshot = self.manifest.parent / self.drafts.name
        original = snapshot.read_bytes()
        current = snapshot_paths(self.preference, self.drafts, self.view, self.ws.vault)
        self.assertIn("CONFIRMATION_REQUIRED", self.result("restore", "--from", self.manifest).stderr)
        self.manifest.write_text("{not-json")
        self.assertIn("INVALID_BACKUP", self.result("restore", "--from", self.manifest, "--confirm").stderr)
        self.manifest.write_bytes(good_manifest)
        snapshot.write_bytes(b"a different SQLite database")
        self.assertIn("INVALID_BACKUP", self.result("restore", "--from", self.manifest, "--confirm").stderr)
        outside = self.ws.root / self.drafts.name
        outside.write_bytes(original)
        snapshot.unlink()
        snapshot.symlink_to(outside)
        self.assertIn("PATH_BOUNDARY_VIOLATION", self.result("restore", "--from", self.manifest, "--confirm").stderr)
        self.assertFalse((self.ws.state / runtime.RESTORE_MARKER).exists())
        self.assertEqual(current, snapshot_paths(self.preference, self.drafts, self.view, self.ws.vault))

    def test_restore_rejects_redirected_view_directory_before_switching_databases(self):
        self.set_preference("Preference from the export", "original")
        self.output("backup", "--out", self.manifest.parent)
        self.set_preference("Preserve current data", "later")
        redirected = self.ws.state / "redirected-view"
        self.view.parent.rename(redirected)
        self.view.parent.symlink_to(redirected, target_is_directory=True)
        marker = self.ws.state / runtime.RESTORE_MARKER
        before = snapshot_paths(self.preference, self.drafts, redirected, self.view.parent)
        self.assertIn("PATH_BOUNDARY_VIOLATION", self.result("restore", "--from", self.manifest, "--confirm").stderr)
        self.assertFalse(marker.exists())
        self.assertEqual(before, snapshot_paths(self.preference, self.drafts, redirected, self.view.parent))

    def test_restore_uses_surviving_sequence_from_damaged_preference_store(self):
        self.set_preference("Preference from the export", "original")
        self.output("backup", "--out", self.manifest.parent)
        with closing(sqlite3.connect(self.preference)) as connection:
            connection.execute("UPDATE shared_preferences SET statement = X'4142'")
            connection.execute("UPDATE idempotency_keys SET response_json = X'4142'")
            connection.execute("UPDATE view_sync_meta SET last_commit_seq = 42")
            connection.commit()
        self.view.unlink()
        result = self.output("restore", "--from", self.manifest, "--confirm")
        damaged = result["pre_backup_databases"][self.preference.name]
        self.assertEqual("damaged", damaged["status"])
        self.assertEqual("Invalid value type in preference table shared_preferences", damaged["reason"])
        self.assertEqual(43, result["view_sequence"])
        self.assertTrue(self.view.read_text().startswith("<!-- memkb commit sequence: 43 -->"))
        self.assertIn("Preference from the export", self.view.read_text())

    def test_backup_rejects_hardlinked_sqlite_sidecar_without_opening_it(self):
        self.set_preference("Preserve current data", "original")
        outside = self.ws.root / "unrelated-file"
        outside.write_bytes(b"Known unrelated bytes")
        sidecar = self.preference.with_suffix(".sqlite-shm")
        sidecar.unlink(missing_ok=True)
        os.link(outside, sidecar)
        before = snapshot_paths(outside, sidecar)
        result = self.result("backup", "--out", self.manifest.parent)
        self.assertIn("PATH_BOUNDARY_VIOLATION", result.stderr)
        self.assertFalse(self.manifest.exists())
        self.assertEqual(before, snapshot_paths(outside, sidecar))

    def test_failed_view_publish_leaves_recovery_in_progress_with_one_sequence(self):
        self.set_preference("Recovered data", "original")
        self.output("backup", "--out", self.manifest.parent)
        self.set_preference("Newer data", "newer")
        marker = self.ws.state / runtime.RESTORE_MARKER
        self.view.write_text(self.view.read_text().replace("sequence: 2", "sequence: 30"))
        with patch("memkb.pref_store.atomic_replace_text", side_effect=OSError("injected view failure")):
            with self.assertRaisesRegex(runtime.MemKBError, "injected view failure"):
                ops_recovery.restore(source=self.manifest, confirm=True)
        interrupted = json.loads(marker.read_text())
        self.assertEqual(31, interrupted["sequence"])
        self.assertIn("RESTORE_IN_PROGRESS", self.result("pref", "read").stderr)
        self.assertEqual("RESTORE_IN_PROGRESS", self.output("doctor")["workspace"]["code"])
        other = self.manifest.with_name("another.json")
        other.write_bytes(self.manifest.read_bytes() + b"\n")
        self.assertIn("RESTORE_IN_PROGRESS", self.result("restore", "--from", other, "--confirm").stderr)
        # Private restore data survives even if the export database files are moved.
        self.manifest.parent.rename(self.ws.root / "original export moved")
        result = self.output("restore", "--from", self.manifest, "--confirm")
        self.assertEqual(interrupted["sequence"], result["view_sequence"])
        self.assertEqual(interrupted["previous_backup"], result["previous_backup"])
        self.assertFalse(marker.exists())
        self.assertIn("Recovered data", self.view.read_text())
        self.assertNotIn("Newer data", self.view.read_text())

    def test_vault_snapshot_requires_an_explicit_command_and_ignores_git_env_redirection(self):
        read = self.ws.git("rev-parse", "--verify", "HEAD")
        self.assertNotEqual(0, read.returncode)
        self.output("backup", "--out", self.manifest.parent)
        read = self.ws.git("rev-parse", "--verify", "HEAD")
        self.assertNotEqual(0, read.returncode)
        env = dict(self.ws.env, GIT_DIR=str(self.ws.root / "external-git"))
        result = self.ws.run([str(self.ws.entry), "vault-snapshot"], env=env)
        self.assertEqual(0, result.returncode, result.stderr)
        committed = json.loads(result.stdout)
        self.assertEqual(committed["commit"], self.ws.git("rev-parse", "HEAD").stdout.strip())
        self.assertTrue(committed["committed"])
        self.assertFalse((self.ws.root / "external-git").exists())
        self.assertEqual({"commit": committed["commit"], "committed": False}, self.output("vault-snapshot"))

    def test_backup_waits_for_the_preference_commit_and_view_operation(self):
        self.set_preference("Before the in-flight write", "before")
        writer = """
import sys
sys.path.insert(0, sys.argv[1])
from memkb import pref_store
publish = pref_store.refresh_view
def wait_before_view(*args, **kwargs):
    print("SQLITE_COMMITTED", flush=True)
    sys.stdin.readline()
    return publish(*args, **kwargs)
pref_store.refresh_view = wait_before_view
pref_store.pref_upsert_direct(request_id="in-flight", statement="Committed during backup",
                              source_quote="Committed during backup", source_client="cli")
"""
        exporter = """
import sys
sys.path.insert(0, sys.argv[1])
from memkb import ops_recovery
lock = ops_recovery.lock_directory
def wait_for_state(*args, **kwargs):
    print("WAITING_FOR_STATE", flush=True)
    return lock(*args, **kwargs)
ops_recovery.lock_directory = wait_for_state
ops_recovery.backup(out=sys.argv[2])
print("BACKUP_DONE", flush=True)
"""
        with ExitStack() as stack:
            def spawn(script, *args):
                process = subprocess.Popen(
                    [sys.executable, "-I", "-B", "-c", script, str(REPO), *map(str, args)],
                    cwd=self.ws.working_directory, env=self.ws.env, stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                stack.enter_context(process)
                stack.callback(lambda: process.kill() if process.poll() is None else None)
                return process

            def expect(process, message):
                with selectors.DefaultSelector() as ready:
                    ready.register(process.stdout, selectors.EVENT_READ)
                    self.assertTrue(ready.select(10), f"Timed out waiting for {message!r}")
                self.assertEqual(message, process.stdout.readline())

            writing = spawn(writer)
            expect(writing, b"SQLITE_COMMITTED\n")
            exporting = spawn(exporter, self.manifest.parent)
            expect(exporting, b"WAITING_FOR_STATE\n")
            self.assertFalse(self.manifest.exists())
            self.assertIsNone(exporting.poll())
            writing.stdin.write(b"resume\n")
            writing.stdin.flush()
            self.assertEqual((b"", b""), writing.communicate(timeout=10))
            self.assertEqual(0, writing.returncode)
            expect(exporting, b"BACKUP_DONE\n")
            self.assertEqual((b"", b""), exporting.communicate(timeout=10))
            self.assertEqual(0, exporting.returncode)

        with closing(sqlite3.connect(self.manifest.parent / self.preference.name)) as saved:
            sequence, rendered = saved.execute(
                "SELECT last_commit_seq, last_rendered_seq FROM view_sync_meta",
            ).fetchone()
            self.assertEqual((2, 2), (sequence, rendered))
        self.assertIn("Committed during backup", self.view.read_text())

    def test_recovery_preserves_damaged_database_and_sidecars_and_backs_up_healthy_store(self):
        self.set_preference("From the valid backup", "backup")
        saved_draft = self.output(*self.draft_args)
        self.output("backup", "--out", self.manifest.parent)
        self.output(*[arg if arg != "first-draft" else "later-draft" for arg in self.draft_args])
        originals = {
            self.preference.name: b"corrupt live database\0broken bytes",
            self.preference.name + "-wal": b"damaged WAL bytes",
            self.preference.name + "-shm": b"damaged SHM bytes",
            self.preference.name + "-journal": b"damaged journal bytes",
        }
        for name, content in originals.items():
            (self.ws.state / name).write_bytes(content)
        self.assertIn("BACKUP_FAILED", self.result("backup", "--out", self.ws.root / "failed backup").stderr)
        self.assertFalse((self.ws.root / "failed backup").exists())
        restored = self.output("restore", "--from", self.manifest, "--confirm")
        package = Path(restored["previous_backup"])
        payload = json.loads(package.read_text())
        self.assertFalse(payload["restorable"])
        self.assertEqual("damaged", payload["databases"][self.preference.name]["status"])
        for name, content in originals.items():
            rescued = "damaged-" + name
            self.assertEqual(content, (package.parent / rescued).read_bytes())
            self.assertEqual(sha256(content).hexdigest(), payload["databases"][self.preference.name]["preserved_files"][rescued])
        with closing(sqlite3.connect(package.parent / self.drafts.name)) as healthy:
            latest = healthy.execute("SELECT request_id FROM draft_idempotency ORDER BY request_id").fetchall()
        self.assertEqual([("first-draft",), ("later-draft",)], latest)
        self.assertEqual("From the valid backup", self.output("pref", "read")["preferences"][0]["statement"])
        self.assertEqual(saved_draft, self.output(*self.draft_args))
        self.assertIn("INVALID_BACKUP", self.result("restore", "--from", package, "--confirm").stderr)

    def test_structurally_damaged_and_uninitialized_draft_are_reported_separately(self):
        self.set_preference("Valid preference", "valid")
        self.output(*self.draft_args)
        self.output("backup", "--out", self.manifest.parent)
        self.drafts.unlink()
        with closing(sqlite3.connect(self.drafts)) as database:
            database.execute("CREATE TABLE draft_idempotency (wrong TEXT)")
        invalid = self.drafts.read_bytes()
        result = self.output("restore", "--from", self.manifest, "--confirm")
        captured = result["pre_backup_databases"][self.drafts.name]
        self.assertEqual("damaged", captured["status"])
        self.assertEqual(invalid, (Path(result["previous_backup"]).parent / ("damaged-" + self.drafts.name)).read_bytes())
        self.drafts.write_bytes(b"")
        result = self.output("restore", "--from", self.manifest, "--confirm")
        captured = result["pre_backup_databases"][self.drafts.name]
        self.assertEqual("uninitialized", captured["status"])
        self.assertTrue(captured["source_present"])
        self.assertTrue(json.loads(Path(result["previous_backup"]).read_text())["restorable"])

    def test_busy_backup_is_not_classified_as_database_damage(self):
        self.set_preference("Current preference", "valid")
        self.output("backup", "--out", self.manifest.parent)
        live = snapshot_paths(self.preference, self.view)
        with patch("memkb.db.online_backup", side_effect=sqlite3.OperationalError("database is locked")):
            with self.assertRaisesRegex(runtime.MemKBError, "database is locked"):
                ops_recovery.restore(source=self.manifest, confirm=True)
        self.assertFalse((self.ws.state / runtime.RESTORE_MARKER).exists())
        self.assertEqual(live, snapshot_paths(self.preference, self.view))

    def test_view_written_but_status_not_committed_can_be_retried(self):
        self.set_preference("Before the restore", "before")
        self.output("backup", "--out", self.manifest.parent)
        self.set_preference("Later preference", "later")
        write_status = pref_store._record_view_status

        def interrupt(connection, sequence, warning=None):
            if warning is None:
                raise OSError("injected failure after view publication")
            return write_status(connection, sequence, warning)

        with patch("memkb.pref_store._record_view_status", side_effect=interrupt):
            with self.assertRaisesRegex(runtime.MemKBError, "injected failure after view publication"):
                ops_recovery.restore(source=self.manifest, confirm=True)
        marker_path = self.ws.state / runtime.RESTORE_MARKER
        self.assertEqual(1, marker_path.stat().st_nlink)
        marker = json.loads(marker_path.read_text())
        self.assertTrue(self.view.read_text().startswith(f"<!-- memkb commit sequence: {marker['sequence']} -->"))
        self.assertIn("RESTORE_IN_PROGRESS", self.result("pref", "read").stderr)
        result = self.output("restore", "--from", self.manifest, "--confirm")
        self.assertEqual(marker["sequence"], result["view_sequence"])
        self.assertTrue(self.output("pref", "read")["view_sync_status"]["up_to_date"])

    def test_backup_package_kill_before_rename_keeps_existing_empty_destination_retryable(self):
        self.set_preference("Current preference", "valid")
        self.manifest.parent.mkdir()
        child = """
import os, signal, sys
sys.path.insert(0, sys.argv[1])
from memkb import ops_recovery
rename = ops_recovery.os.rename
def interrupt(source, target, **options):
    if source.startswith(".memkb-backup-"):
        os.kill(os.getpid(), signal.SIGKILL)
    return rename(source, target, **options)
ops_recovery.os.rename = interrupt
ops_recovery.backup(out=sys.argv[2])
"""
        killed = self.ws.run([sys.executable, "-I", "-B", "-c", child, str(REPO), str(self.manifest.parent)])
        self.assertEqual(-9, killed.returncode)
        self.assertEqual([], list(self.manifest.parent.iterdir()))
        self.output("backup", "--out", self.manifest.parent)
        original = self.manifest.read_bytes()
        self.assertIn("BACKUP_CONFLICT", self.result("backup", "--out", self.manifest.parent).stderr)
        self.assertEqual(original, self.manifest.read_bytes())

    def test_staged_bad_view_and_unsafe_draft_schema_never_publish_marker(self):
        self.set_preference("Valid preference", "valid")
        self.output(*self.draft_args)
        self.output("backup", "--out", self.manifest.parent)
        original = self.manifest.read_text()
        for name, sql in (
            (self.preference.name, "UPDATE shared_preferences SET statement = X'FF'"),
            (self.drafts.name, "DROP TABLE draft_idempotency"),
        ):
            with self.subTest(name=name):
                target = self.manifest.parent / name
                initial = target.read_bytes()
                with closing(sqlite3.connect(target)) as database:
                    database.execute(sql)
                    database.commit()
                data = json.loads(original)
                data["databases"][name]["sha256"] = sha256(target.read_bytes()).hexdigest()
                self.manifest.write_text(json.dumps(data))
                self.assertIn("INVALID_BACKUP", self.result("restore", "--from", self.manifest, "--confirm").stderr)
                self.assertFalse((self.ws.state / runtime.RESTORE_MARKER).exists())
                target.write_bytes(initial)
                self.manifest.write_text(original)

    def test_backup_fails_when_destination_parent_moves_without_writing_into_replacement(self):
        self.set_preference("Current preference", "valid")
        parent = self.ws.root / "output parent"
        moved = self.ws.root / "moved parent"
        parent.mkdir()
        destination = parent / "package"
        transfer = ops_recovery._transfer

        def move_parent(*args, **kwargs):
            if parent.exists() and not moved.exists():
                parent.rename(moved)
                parent.mkdir()
                (parent / "keep").write_text("replacement parent")
            return transfer(*args, **kwargs)

        with patch("memkb.ops_recovery._transfer", side_effect=move_parent):
            with self.assertRaisesRegex(runtime.MemKBError, "Directory changed"):
                ops_recovery.backup(out=destination)
        self.assertEqual(["keep"], [node.name for node in parent.iterdir()])
        self.assertFalse((moved / "package").exists())

    def test_restore_waits_for_draft_reservation_and_for_published_file_receipt(self):
        self.set_preference("Before drafts", "pref")
        self.output("backup", "--out", self.manifest.parent)
        draft = """
import json, sys
sys.path.insert(0, sys.argv[1])
from memkb import cli, kb_draft
name = sys.argv[2]
original = getattr(kb_draft, name)
def wait_before_operation(*args, **kwargs):
    print("DRAFT_PAUSED", flush=True)
    sys.stdin.readline()
    return original(*args, **kwargs)
setattr(kb_draft, name, wait_before_operation)
raise SystemExit(cli.main(sys.argv[3:]))
"""
        restore = """
import sys
sys.path.insert(0, sys.argv[1])
from memkb import cli, kb_draft
original = kb_draft.draft_lock
def waiting(*args, **kwargs):
    print("RESTORE_WAITING", flush=True)
    return original(*args, **kwargs)
kb_draft.draft_lock = waiting
raise SystemExit(cli.main(["restore", "--from", sys.argv[2], "--confirm"]))
"""

        def expect(process, message):
            with selectors.DefaultSelector() as ready:
                ready.register(process.stdout, selectors.EVENT_READ)
                self.assertTrue(ready.select(10), f"Timed out waiting for {message!r}")
            self.assertEqual(message, process.stdout.readline())

        for index, stage in enumerate(("_publish", "_record_written")):
            with self.subTest(stage=stage), ExitStack() as stack:
                def spawn(script, *args):
                    process = subprocess.Popen(
                        [sys.executable, "-I", "-B", "-c", script, str(REPO), *map(str, args)],
                        cwd=self.ws.working_directory, env=self.ws.env, stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    )
                    stack.enter_context(process)
                    stack.callback(lambda: process.kill() if process.poll() is None else None)
                    return process

                request = f"inflight-draft-{index}"
                draft_args = [request if arg == "first-draft" else arg for arg in self.draft_args]
                count_before = len(list((self.ws.vault / "00-inbox").glob("*.md")))
                writing = spawn(draft, stage, *draft_args)
                expect(writing, b"DRAFT_PAUSED\n")
                with closing(sqlite3.connect(self.drafts)) as live:
                    self.assertEqual(
                        ("PENDING_WRITE",),
                        live.execute("SELECT write_state FROM draft_idempotency WHERE request_id = ?", (request,)).fetchone(),
                    )
                count_paused = len(list((self.ws.vault / "00-inbox").glob("*.md")))
                self.assertEqual(count_before + index, count_paused)
                restoring = spawn(restore, self.manifest)
                expect(restoring, b"RESTORE_WAITING\n")
                self.assertIsNone(restoring.poll())
                self.assertFalse((self.ws.state / runtime.RESTORE_MARKER).exists())
                writing.stdin.write(b"resume\n")
                writing.stdin.flush()
                output, error = writing.communicate(timeout=10)
                self.assertEqual(0, writing.returncode, error)
                self.assertTrue(json.loads(output)["saved"])
                output, error = restoring.communicate(timeout=10)
                self.assertEqual(0, restoring.returncode, error)
                current = Path(json.loads(output)["previous_backup"]).parent / self.drafts.name
                with closing(sqlite3.connect(current)) as preserved:
                    self.assertEqual(
                        ("WRITTEN",),
                        preserved.execute("SELECT write_state FROM draft_idempotency WHERE request_id = ?", (request,)).fetchone(),
                    )
                with closing(sqlite3.connect(self.drafts)) as live:
                    self.assertEqual([], live.execute("SELECT request_id FROM draft_idempotency").fetchall())

    def test_restore_resumes_after_exception_between_database_switches(self):
        self.set_preference("Stored preference", "before")
        self.output(*self.draft_args)
        self.output("backup", "--out", self.manifest.parent)
        self.set_preference("Later preference", "later")
        real_replace = ops_recovery._replace_live_database

        def replace_one(root, stage, name):
            if name == self.drafts.name:
                raise OSError("injected exception replacing the second database")
            return real_replace(root, stage, name)

        with patch("memkb.ops_recovery._replace_live_database", side_effect=replace_one):
            with self.assertRaisesRegex(runtime.MemKBError, "injected exception replacing the second database"):
                ops_recovery.restore(source=self.manifest, confirm=True)
        marker = json.loads((self.ws.state / runtime.RESTORE_MARKER).read_text())
        self.assertIn("RESTORE_IN_PROGRESS", self.result("pref", "read").stderr)
        result = self.output("restore", "--from", self.manifest, "--confirm")
        self.assertEqual(marker["sequence"], result["view_sequence"])
