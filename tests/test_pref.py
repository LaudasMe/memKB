"""Preference and candidate acceptance tests (AT-01 through AT-06)."""

import json
import os
import selectors
import sqlite3
import subprocess
import sys
import unittest
from contextlib import ExitStack, closing, contextmanager
from unittest.mock import patch

from helpers import REPO, isolated_workspace, snapshot_paths
from memkb import db, pref_store, runtime


_WRITE_CHILD = """
import json
import sys
sys.path.insert(0, sys.argv[1])
from memkb.pref_store import MemKBError, pref_upsert_direct
print("ready", flush=True)
sys.stdin.readline()
try:
    print(json.dumps(pref_upsert_direct(**json.loads(sys.argv[2]))))
except MemKBError as error:
    print(json.dumps({"code": error.code, "message": str(error), "details": error.details}))
"""


class PreferenceTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.fixture = stack.enter_context(isolated_workspace())
        stack.enter_context(patch.dict(os.environ, self.fixture.env, clear=True))
        self.database = self.fixture.state / pref_store.DATABASE
        self.view = self.fixture.state / pref_store.VIEW_PATH
        external_before = snapshot_paths(self.fixture.home, self.fixture.vault)
        self.addCleanup(
            lambda: self.assertEqual(
                external_before, snapshot_paths(self.fixture.home, self.fixture.vault)
            )
        )

    def payload(self, request_id, statement="保留原始偏好。", **fields):
        return {
            "request_id": request_id,
            "statement": statement,
            "source_quote": " 用户原话，保留首尾空格。 ",
            "source_client": "cli",
            **fields,
        }

    def upsert(self, request_id, statement="保留原始偏好。", **fields):
        return pref_store.pref_upsert_direct(**self.payload(request_id, statement, **fields))

    def assert_pref_error(self, code, call, *args, **kwargs):
        with self.assertRaises(runtime.MemKBError) as failure:
            call(*args, **kwargs)
        self.assertEqual(code, failure.exception.code)
        return failure.exception

    def rows(self, statement, parameters=()):
        rows, = db.read_snapshot(self.fixture.state, pref_store.DATABASE, ((statement, parameters),))
        return [tuple(row.values()) for row in rows]

    def read_without_scratch(self):
        before = snapshot_paths(self.fixture.root)
        failure = AssertionError("Preference reads must not allocate scratch files")
        with patch.object(db, "TemporaryDirectory", create=True, side_effect=failure):
            with patch("tempfile.TemporaryDirectory", side_effect=failure):
                result = pref_store.pref_read(render_markdown=True)
        self.assertEqual(before, snapshot_paths(self.fixture.root))
        return result

    def compete(self, *payloads):
        processes = []
        try:
            for payload in payloads:
                processes.append(subprocess.Popen(
                    [sys.executable, "-I", "-B", "-c", _WRITE_CHILD, str(REPO), json.dumps(payload)],
                    cwd=self.fixture.working_directory,
                    env=self.fixture.env,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                ))
            with selectors.DefaultSelector() as ready:
                for process in processes:
                    ready.register(process.stdout, selectors.EVENT_READ)
                while ready.get_map():
                    readers = ready.select(timeout=10)
                    self.assertTrue(readers, "Preference writers did not reach the start gate")
                    for reader, _ in readers:
                        self.assertEqual("ready\n", reader.fileobj.readline())
                        ready.unregister(reader.fileobj)
                for process in processes:
                    process.stdin.write("\n")
                    process.stdin.flush()
            results = []
            for process in processes:
                stdout, stderr = process.communicate(timeout=20)
                self.assertEqual(0, process.returncode, stderr)
                results.append(json.loads(stdout))
            return results
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=5)

    def test_at_01_simultaneous_versioned_modifications(self):
        original = self.upsert("create")
        results = self.compete(*(
            self.payload(f"edit-{i}", f"偏好修改 {i}", pref_id=original["pref_id"],
                         expected_version=1, source_client=client)
            for i, client in enumerate(("codex", "agy", "dsh"))
        ))
        applied = [result for result in results if result.get("saved")]
        self.assertEqual(1, len(applied))
        self.assertEqual(["VERSION_CONFLICT"] * 2, [
            result["code"] for result in results if "code" in result
        ])
        self.assertEqual(original["pref_id"], applied[0]["pref_id"])
        self.assertEqual(2, applied[0]["version"])
        self.assertEqual([("保留原始偏好。", "保留原始偏好", 1)], self.rows(
            "SELECT statement, normalized_statement, pref_version FROM preference_statement_history"
        ))
        self.assertEqual(applied[0]["statement"], pref_store.pref_read()["preferences"][0]["statement"])
        self.assertTrue(pref_store.pref_read()["view_sync_status"]["up_to_date"])

    def test_at_01_concurrent_normalized_duplicates(self):
        results = self.compete(
            self.payload("first", "  ＡＢＣ　偏好！。 ", source_client="codex"),
            self.payload("second", "abc 偏好;", source_client="agy"),
        )
        applied, = [result for result in results if result.get("saved")]
        conflict, = [result for result in results if "code" in result]
        self.assertEqual("DUPLICATE_ACTIVE_PREFERENCE", conflict["code"])
        self.assertEqual(applied["pref_id"], conflict["details"]["pref_id"])
        self.assertEqual([("abc 偏好", "ACTIVE")], self.rows(
            "SELECT normalized_statement, status FROM shared_preferences"
        ))
        self.assertEqual([("APPLIED",), ("CONFLICT",)], self.rows(
            "SELECT outcome_status FROM idempotency_keys ORDER BY outcome_status"
        ))

    def test_direct_receipt_and_current_preference_preserve_verbatim_input(self):
        original = self.upsert("original", "  保留原文。  ")
        self.assertRegex(original["pref_id"], r"^pref_[0-9a-f]{12}$")
        self.assertEqual(1, original["version"])
        self.assertEqual("DIRECT", original["origin_type"])
        updated = self.upsert(
            "update", "修改表述。", pref_id=original["pref_id"], expected_version=1,
            source_quote="这是新的用户原话。", source_client="codex",
        )
        self.assertEqual(original["pref_id"], updated["pref_id"])
        self.assertEqual([("  保留原文。  ", 1)], self.rows(
            "SELECT statement, pref_version FROM preference_statement_history"
        ))
        self.assertEqual([("修改表述。", "这是新的用户原话。", "codex", 2)], self.rows(
            "SELECT statement, source_quote, source_client, version FROM shared_preferences"
        ))
        preferences = pref_store.pref_read()["preferences"]
        self.assertEqual([{key: value for key, value in updated.items() if key != "saved"}],
                         preferences)

    def test_at_05_cold_read_and_input_validation_do_not_create_state(self):
        before = snapshot_paths(self.fixture.root)
        self.assertEqual([], pref_store.pref_read(render_markdown=True)["preferences"])
        self.assert_pref_error("UNSUPPORTED_SCOPE", self.upsert, "bad", scope="PROJECT:A")
        self.assert_pref_error("UNSUPPORTED_SCOPE", pref_store.pref_read, scope="PROJECT:A")
        self.assert_pref_error("INVALID_ARGUMENT", pref_store.pref_read, render_markdown="false")
        for fields in (
            {"statement": " "}, {"source_quote": " "}, {"source_client": "agent"},
            {"pref_id": "pref_x"}, {"pref_id": "pref_x", "expected_version": True},
            {"expected_version": 2}, {"source_quote": "\ud800"},
        ):
            with self.subTest(fields=fields):
                self.assert_pref_error("INVALID_ARGUMENT", self.upsert, "bad", **fields)
        self.assertEqual(before, snapshot_paths(self.fixture.root))

    def test_at_05_read_missing_vault_and_checkpointed_database_is_disk_write_free(self):
        self.upsert("first", "全局偏好")
        read = self.read_without_scratch()
        self.assertIn("- 全局偏好", read["markdown"])
        self.assertTrue(read["view_sync_status"]["up_to_date"])
        self.assertFalse(self.fixture.vault.exists())

        # Some SQLite builds discard empty WAL and SHM files on the final close.
        for suffix in ("-wal", "-shm"):
            self.database.with_name(self.database.name + suffix).unlink(missing_ok=True)
        self.assertEqual(read, self.read_without_scratch())

    def test_explicit_preference_initialization_creates_an_empty_schema(self):
        pref_store.initialize_preferences()
        self.assertEqual([], pref_store.pref_read()["preferences"])
        self.assertFalse(self.view.exists())
        schema = {name for name, in self.rows(
            "SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
        )}
        self.assertEqual({
            "shared_preferences", "preference_statement_history", "preference_candidates",
            "idempotency_keys", "view_sync_meta", "idx_active_pref_unique", "idx_pref_hist_norm",
            "idx_cand_status_scope", "idx_cand_dedupe",
        }, schema)

    def test_reads_committed_orphan_wal_without_touching_workspace(self):
        self.upsert("first", "已完成检查点")
        crash_after_commit = """
import json
import os
import sys
from contextlib import contextmanager
sys.path.insert(0, sys.argv[1])
from memkb import db, pref_store

transaction = db.write_transaction
@contextmanager
def commit_then_exit(connection):
    with transaction(connection):
        yield
    os._exit(0)

db.write_transaction = commit_then_exit
pref_store.pref_upsert_direct(**json.loads(sys.argv[2]))
"""
        payload = self.payload("orphan", "已经提交但还未检查点")
        result = self.fixture.run(
            [sys.executable, "-I", "-B", "-c", crash_after_commit, str(REPO), json.dumps(payload)]
        )
        self.assertEqual(0, result.returncode, result.stderr)
        wal = self.database.with_name(self.database.name + "-wal")
        self.assertGreater(wal.stat().st_size, 0)
        self.database.with_name(self.database.name + "-shm").unlink()
        view = self.read_without_scratch()
        self.assertIn("已经提交但还未检查点", view["markdown"])
        self.assertEqual(2, view["view_sync_status"]["last_commit_seq"])
        self.assertFalse(view["view_sync_status"]["up_to_date"])
        replay = pref_store.pref_upsert_direct(**payload)
        self.assertEqual(1, replay["version"])
        self.assertIn("已经提交但还未检查点", self.view.read_text(encoding="utf-8"))

    def test_at_05_concurrent_publications_end_with_all_latest_preferences(self):
        results = self.compete(*(self.payload(f"request-{i}", f"全局偏好 {i}") for i in range(5)))
        self.assertTrue(all(result.get("saved") for result in results))
        self.assertTrue(all("view_sync_warning" not in result for result in results))
        read = pref_store.pref_read(render_markdown=True)
        header, body = self.view.read_text(encoding="utf-8").split("\n", 1)
        self.assertEqual("<!-- memkb commit sequence: 5 -->", header)
        self.assertEqual(read["markdown"], body)
        self.assertEqual(5, len(read["preferences"]))
        self.assertEqual(5, read["view_sync_status"]["last_rendered_seq"])
        self.assertFalse(list(self.view.parent.glob("*.tmp")))

    def test_at_05_older_snapshot_cannot_overwrite_recent_file(self):
        self.upsert("first", "第一条偏好")
        first = pref_store.pref_read(render_markdown=True)
        older = pref_store.ViewSnapshot(first["view_sync_status"]["last_commit_seq"], first["markdown"])
        self.upsert("second", "第二条偏好")
        latest = snapshot_paths(self.view)
        self.assertIsNone(pref_store.refresh_view(runtime.resolve_runtime_paths(), older))
        self.assertEqual(latest, snapshot_paths(self.view))

    def test_at_05_fresh_database_replaces_old_view_at_higher_sequence(self):
        self.view.parent.mkdir(parents=True)
        self.view.write_text(
            "<!-- memkb commit sequence: 41 -->\n- 旧数据库偏好\n", encoding="utf-8"
        )
        missing_database = self.read_without_scratch()
        self.assertEqual([], missing_database["preferences"])
        self.assertFalse(missing_database["view_sync_status"]["up_to_date"])
        pref_store.initialize_preferences()
        fresh_database = self.read_without_scratch()
        self.assertEqual([], fresh_database["preferences"])
        self.assertFalse(fresh_database["view_sync_status"]["up_to_date"])
        self.assertEqual(41, fresh_database["view_sync_status"]["last_commit_seq"])

        result = self.upsert("new", "新数据库偏好")
        self.assertTrue(result["saved"])
        self.assertNotIn("view_sync_warning", result)
        current = pref_store.pref_read(render_markdown=True)
        self.assertTrue(current["view_sync_status"]["up_to_date"])
        self.assertEqual(42, current["view_sync_status"]["last_commit_seq"])
        self.assertEqual(42, current["view_sync_status"]["last_rendered_seq"])
        self.assertEqual(
            "<!-- memkb commit sequence: 42 -->\n" + current["markdown"],
            self.view.read_text(encoding="utf-8"),
        )

    def test_at_05_publish_failure_keeps_commit_and_replay_repairs_view(self):
        first = self.upsert("first", "已发布的偏好")
        latest = snapshot_paths(self.view)
        with patch.object(pref_store, "atomic_replace_text", side_effect=OSError("test failure")):
            result = self.upsert("second", "等待发布的偏好")
        self.assertTrue(result["saved"])
        self.assertIn("test failure", result["view_sync_warning"])
        self.assertEqual(latest, snapshot_paths(self.view))
        read = pref_store.pref_read()
        self.assertEqual({first["pref_id"], result["pref_id"]},
                         {pref["pref_id"] for pref in read["preferences"]})
        self.assertFalse(read["view_sync_status"]["up_to_date"])
        self.assertIn("test failure", read["view_sync_status"]["last_error"])
        replayed = self.upsert("second", "等待发布的偏好")
        self.assertEqual({key: value for key, value in result.items() if key != "view_sync_warning"},
                         replayed)
        self.assertIn("等待发布的偏好", self.view.read_text(encoding="utf-8"))
        self.assertEqual([(2, 2, None)], self.rows(
            "SELECT last_commit_seq, last_rendered_seq, last_error FROM view_sync_meta"
        ))

    def test_at_06_conflict_replays_even_after_current_state_changes(self):
        original = self.upsert("first")
        payload = {
            "pref_id": original["pref_id"], "expected_version": 1,
        }
        winner = self.upsert("winner", "第一次修改", **payload)
        conflict = self.assert_pref_error(
            "VERSION_CONFLICT", self.upsert, "loser", "未成功修改", **payload
        )
        self.upsert("later", "第二次修改", pref_id=original["pref_id"], expected_version=2)
        replay = self.assert_pref_error(
            "VERSION_CONFLICT", self.upsert, "loser", "未成功修改", **payload
        )
        self.assertEqual(str(conflict), str(replay))
        self.assertEqual(conflict.details, replay.details)
        self.assertEqual(2, replay.details["current_version"])
        self.assert_pref_error(
            "IDEMPOTENCY_CONFLICT", self.upsert, "loser", "改过的参数", **payload
        )
        self.assert_pref_error("IDEMPOTENCY_CONFLICT", self.upsert, "loser", "。！！", **payload)
        self.assertEqual(winner, self.upsert("winner", "第一次修改", **payload))
        self.assertEqual([(3,)], self.rows("SELECT version FROM shared_preferences"))
        self.assertEqual([(3,)], self.rows("SELECT last_commit_seq FROM view_sync_meta"))
        self.assertEqual([(2,)], self.rows("SELECT count(*) FROM preference_statement_history"))

    def test_at_06_empty_normalized_statement_is_a_durable_rejection(self):
        rejection = self.assert_pref_error("INVALID_ARGUMENT", self.upsert, "punctuation", "。！！")
        replay = self.assert_pref_error("INVALID_ARGUMENT", self.upsert, "punctuation", "。！！")
        self.assertEqual(str(rejection), str(replay))
        self.assert_pref_error("IDEMPOTENCY_CONFLICT", self.upsert, "punctuation", "改过的参数")
        self.assertEqual([("REJECTED",)], self.rows("SELECT outcome_status FROM idempotency_keys"))
        self.assertEqual([], pref_store.pref_read()["preferences"])

    def test_at_06_conflicting_operation_id(self):
        self.upsert("request")
        with db.write_connection(self.fixture.state, pref_store.DATABASE) as connection:
            with db.write_transaction(connection):
                connection.execute(
                    "UPDATE idempotency_keys SET operation = 'another_operation' WHERE request_id = ?",
                    ("request",),
                )
        self.assert_pref_error("IDEMPOTENCY_CONFLICT", self.upsert, "request")

    def test_at_06_concurrent_identical_requests_share_one_receipt(self):
        payload = self.payload("same-request")
        first, second = self.compete(payload, payload)
        self.assertTrue(first["saved"])
        self.assertEqual(first, second)
        self.assertEqual([(1, 1)], self.rows(
            "SELECT last_commit_seq, last_rendered_seq FROM view_sync_meta"
        ))

    def test_corrupt_database_surfaces_error(self):
        self.fixture.state.mkdir()
        self.database.write_bytes(b"This is not a SQLite database.")
        before = snapshot_paths(self.fixture.state)
        with self.assertRaises(sqlite3.DatabaseError):
            pref_store.pref_read(render_markdown=True)
        self.assertEqual(before, snapshot_paths(self.fixture.state))

    def test_database_and_sidecar_symlinks_are_rejected_before_io(self):
        for suffix in ("", "-wal", "-shm", "-journal"):
            with self.subTest(suffix=suffix):
                self.fixture.state.mkdir(exist_ok=True)
                outside = self.fixture.root / "outside"
                outside.write_bytes(b"unchanged")
                link = self.database.with_name(self.database.name + suffix)
                link.symlink_to(outside)
                before = snapshot_paths(self.fixture.state, outside)
                self.assert_pref_error("PATH_BOUNDARY_VIOLATION", pref_store.pref_read)
                self.assert_pref_error("PATH_BOUNDARY_VIOLATION", self.upsert, "blocked")
                self.assertEqual(before, snapshot_paths(self.fixture.state, outside))
                link.unlink()

    def test_database_open_rechecks_conflicting_binding_after_waiting_for_state_lock(self):
        actual_lock = db.lock_directory
        other_vault = self.fixture.root / "other-vault"

        @contextmanager
        def install_binding_before_lock(path, **options):
            runtime.publish_workspace_config(runtime.RuntimePaths(path, other_vault, None))
            with actual_lock(path, **options) as locked:
                yield locked

        with patch.object(db, "lock_directory", side_effect=install_binding_before_lock):
            self.assert_pref_error("CONFIG_CONFLICT", self.upsert, "blocked")
        self.assertEqual(["config.json"], sorted(path.name for path in self.fixture.state.iterdir()))
        self.assertEqual(str(other_vault), json.loads(
            (self.fixture.state / "config.json").read_text(encoding="utf-8")
        )["vault_path"])

    def test_view_path_escape_is_only_a_publish_failure(self):
        self.fixture.state.mkdir()
        outside = self.fixture.root / "outside"
        outside.mkdir()
        self.view.parent.symlink_to(outside, target_is_directory=True)
        before = snapshot_paths(outside)
        result = self.upsert("saved")
        self.assertTrue(result["saved"])
        self.assertIn("view_sync_warning", result)
        self.assertEqual(before, snapshot_paths(outside))
        self.assertEqual(result["pref_id"], pref_store.pref_read()["preferences"][0]["pref_id"])

    def test_database_policy_and_original_write_lock_failure(self):
        self.upsert("initial")
        with db.write_connection(self.fixture.state, pref_store.DATABASE) as connection:
            for pragma, value in (("foreign_keys", 1), ("busy_timeout", 5000), ("journal_mode", "wal")):
                self.assertEqual(value, connection.execute(f"PRAGMA {pragma}").fetchone()[0])
        with closing(sqlite3.connect(self.database, isolation_level=None)) as holder:
            holder.execute("BEGIN IMMEDIATE")
            with self.assertRaisesRegex(sqlite3.OperationalError, "database is locked"):
                self.upsert("blocked", "不能覆盖原来的偏好")
            holder.rollback()
        self.assertEqual([("initial",)], self.rows("SELECT request_id FROM idempotency_keys"))
        self.assertEqual([("保留原始偏好。",)], self.rows("SELECT statement FROM shared_preferences"))

    def test_snapshot_honors_an_external_sqlite_write_lock(self):
        self.upsert("initial")
        with closing(sqlite3.connect(self.database, isolation_level=None)) as holder:
            holder.execute("BEGIN IMMEDIATE")
            holder.execute("UPDATE shared_preferences SET statement = '外部事务提交的偏好'")
            before = snapshot_paths(self.fixture.state)
            with self.assertRaisesRegex(sqlite3.OperationalError, "database is locked"):
                pref_store.pref_read()
            self.assertEqual(before, snapshot_paths(self.fixture.state))
            holder.commit()
        self.assertIn("外部事务提交的偏好", self.read_without_scratch()["markdown"])

    def test_nested_begin_failure_does_not_rollback_outer_transaction(self):
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as connection:
            connection.execute("CREATE TABLE sample (value TEXT)")
            with db.write_transaction(connection):
                connection.execute("INSERT INTO sample VALUES ('keep this')")
                with self.assertRaisesRegex(sqlite3.OperationalError, "within a transaction"):
                    with db.write_transaction(connection):
                        self.fail("A nested BEGIN must fail")
                self.assertTrue(connection.in_transaction)
            self.assertEqual([("keep this",)], connection.execute("SELECT value FROM sample").fetchall())
