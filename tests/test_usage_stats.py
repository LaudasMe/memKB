"""Story 1 acceptance for successful knowledge reads and basic JSON statistics."""

import json
import os
import select
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from helpers import REPO, isolated_workspace, snapshot_paths
from memkb import kb_store, usage_stats
from memkb.runtime import MemKBError
from test_mcp import call, initialize, request, wire

_TARGET = "10-research/target.md"
_BODY = "## Section\nA successful read.\n"
_CLOCK = datetime(2026, 12, 26, 8, tzinfo=timezone.utc)
_CLIENT_INFO = "io.modelcontextprotocol/clientInfo"
_PROCESS_LOCK = """
import sqlite3, sys
with sqlite3.connect(sys.argv[1]) as connection:
    connection.execute('BEGIN IMMEDIATE')
    print('locked', flush=True)
    sys.stdin.readline()
    connection.rollback()
"""
_RACE_READ = """
import sys
sys.path.insert(0, sys.argv[1])
import os
from memkb import kb_store, usage_stats
from memkb.runtime import resolve_runtime_paths

paths = resolve_runtime_paths()
snapshot = kb_store.scan_vault(paths)
current, *others = [entry.note for entry in snapshot.notes]
real_link = os.link

def publish(*args, **kwargs):
    print('staged', flush=True)
    sys.stdin.readline()
    return real_link(*args, **kwargs)

usage_stats.os.link = publish
try:
    usage_stats.record_read(paths, current, others, client=sys.argv[2])
except FileExistsError:
    pass
"""


_PAUSED_KB_READ = """
import sys
sys.path.insert(0, sys.argv[1])
from memkb import kb_store, usage_stats

record = usage_stats.record_read

def wait_before_accounting(*args, **kwargs):
    print('snapshot-ready', flush=True)
    sys.stdin.readline()
    return record(*args, **kwargs)

usage_stats.record_read = wait_before_accounting
response = kb_store.kb_read(target='target')
assert 'A successful read.' in response['body_md']
"""


class UsageStatsAcceptance(unittest.TestCase):
    def setUp(self):
        fixture = isolated_workspace()
        self.workspace = fixture.__enter__()
        self.addCleanup(fixture.__exit__, None, None, None)
        environment = patch.dict(os.environ, self.workspace.env, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.entry = str(self.workspace.entry)
        self.database = self.workspace.state / usage_stats.STATS_DATABASE
        initialized = self.workspace.init()
        self.assertEqual(initialized.returncode, 0, initialized.stderr)

    def note(self, rel_path=_TARGET, *, note_id="target", status="verified", extra=""):
        path = self.workspace.vault / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        fields = [f"id: {note_id}"] if note_id is not None else []
        if status is not None:
            fields.append(f"status: {status}")
        if extra:
            fields.append(extra)
        content = "\n".join(fields)
        path.write_text(f"---\n{content}\n---\n{_BODY}", encoding="utf-8")
        return path

    def stats(self):
        result = self.workspace.run([self.entry, "stats", "--json"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout)

    def rows(self, statement):
        with closing(sqlite3.connect(self.database)) as connection:
            return connection.execute(statement).fetchall()

    def read_at(self, now, **arguments):
        record_read = usage_stats.record_read

        def timed_read(*args, **kwargs):
            record_read(*args, **kwargs, now_utc=now)

        with patch.object(usage_stats, "record_read", side_effect=timed_read):
            return kb_store.kb_read(target="target", **arguments)

    @contextmanager
    def process(self, script, *args):
        child = subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", script, *map(str, args)],
            cwd=self.workspace.working_directory, env=self.workspace.env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            yield child
        finally:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=5)

    def wait_ready(self, process, line):
        self.assertTrue(select.select([process.stdout], [], [], 8)[0], "Process never reached the test barrier")
        self.assertEqual(process.stdout.readline().strip(), line)

    def finish(self, process):
        _, stderr = process.communicate("\n", timeout=8)
        self.assertEqual(process.returncode, 0, stderr)

    def test_same_utc_day_across_sources_and_legacy_session_isolation(self):
        self.note()
        params = {"target": "target"}
        handshake = initialize("2025-11-25")
        handshake["params"]["clientInfo"]["name"] = "  Codex-CLI  "
        legacy = call("codex", "kb_read", params, version=None)
        agy = call("agy", "kb_read", params)
        agy["params"]["_meta"][_CLIENT_INFO] = {"name": " Antigravity "}
        dsh = call("dsh", "kb_read", params)
        dsh["params"]["_meta"][_CLIENT_INFO] = {"name": "dsh-mcp-client"}

        def mcp(*messages):
            completed = subprocess.run(
                [self.entry, "mcp"], input=b"".join(map(wire, messages)), capture_output=True,
                cwd=self.workspace.working_directory, env=self.workspace.env, timeout=15,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            replies = [json.loads(line) for line in completed.stdout.splitlines()]
            for reply in replies:
                self.assertNotIn("error", reply)
                self.assertFalse(reply["result"].get("isError", False), reply)

        mcp(handshake, request(None, "notifications/initialized"), legacy, agy)
        cli = self.workspace.run([self.entry, "kb", "read", "--target", "target"])
        self.assertEqual(cli.returncode, 0, cli.stderr)
        self.assertEqual(json.loads(cli.stdout)["body_md"], _BODY)
        report = self.stats()
        self.assertEqual(report["status"], "warming_up")
        self.assertEqual(report["source_counts"], {"codex": 1, "agy": 1, "dsh": 0, "cli": 1, "unknown": 0})
        self.assertEqual(
            [(item["rel_path"], item["read_count"], item["active_days"]) for item in report["active_ranking"]],
            [(_TARGET, 3, 1)],
        )

        missing = call("missing", "kb_read", params)
        invalid = call("invalid", "kb_read", params)
        invalid["params"]["_meta"][_CLIENT_INFO] = {"name": " codex" + " " * 64}
        forged = call("forged", "kb_read", params)
        forged["params"]["_meta"][_CLIENT_INFO] = {"name": "cli"}
        mcp(handshake, request(None, "notifications/initialized"), legacy, dsh, missing, invalid, forged)
        self.assertEqual(kb_store.kb_read(target="target")["body_md"], _BODY)
        self.assertEqual(self.stats()["source_counts"], {"codex": 2, "agy": 1, "dsh": 1, "cli": 1, "unknown": 4})

    def test_first_read_baselines_full_snapshot_and_preserves_read_only_queries(self):
        self.note()
        for index in range(100):
            self.note(f"40-concepts/note-{index}.md", note_id=f"note-{index}")
        self.assertEqual(kb_store.kb_read(target="target")["body_md"], _BODY)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM note_observations"), [(101,)])
        tracking, = self.rows("SELECT tracking_since FROM stats_meta")
        self.assertEqual(self.rows("SELECT DISTINCT first_observed_formal_at FROM note_observations"), [tracking])
        self.assertEqual(self.rows("SELECT note_key, read_count FROM daily_reads"), [("id:target", 1)])

        paths = (self.workspace.state, self.workspace.vault, *self.workspace.external_paths)
        before = snapshot_paths(*paths)
        report = self.stats()
        self.assertEqual(report["formal_note_count"], 101)
        self.assertEqual(report["observed_days"], 0)
        self.assertEqual(before, snapshot_paths(*paths))

    def test_initial_transaction_failure_leaves_no_stats_and_next_read_initializes(self):
        self.note()
        kb_store.sync_index()
        temp_names = {path.name for path in self.workspace.state.iterdir()}

        apply_read = usage_stats._apply_read

        def fail_after_write(*args):
            apply_read(*args)
            raise sqlite3.OperationalError("simulated failure before commit")

        with patch.object(usage_stats, "_apply_read", side_effect=fail_after_write):
            self.assertEqual(kb_store.kb_read(target="target")["body_md"], _BODY)
        self.assertEqual(temp_names, {path.name for path in self.workspace.state.iterdir()})
        self.assertEqual(self.stats()["status"], "not_started")
        self.assertEqual(kb_store.kb_read(target="target")["body_md"], _BODY)
        self.assertEqual(self.rows("SELECT read_count FROM daily_reads"), [(1,)])

    def test_two_initializers_publish_one_committed_database(self):
        self.note()
        with self.process(_RACE_READ, REPO, "codex") as first, self.process(_RACE_READ, REPO, "agy") as second:
            self.wait_ready(first, "staged")
            self.wait_ready(second, "staged")
            self.assertFalse(self.database.exists())
            first.stdin.write("\n")
            first.stdin.flush()
            self.finish(second)
            self.assertEqual(first.wait(timeout=8), 0, first.stderr.read())
        self.assertEqual(self.rows("SELECT read_count FROM daily_reads"), [(1,)])
        self.assertEqual(self.database.stat().st_nlink, 1)
        self.assertEqual(list(self.workspace.state.glob(".usage-stats-*")), [])

    def test_older_vault_snapshot_cannot_undo_a_concurrent_observed_demotion(self):
        self.note()
        victim = "20-decisions/victim.md"
        self.note(victim, note_id="victim")
        kb_store.kb_read(target="target")
        observation = "SELECT first_observed_formal_at FROM note_observations WHERE note_key = 'id:victim'"
        self.assertIsNotNone(self.rows(observation)[0][0])

        with self.process(_PAUSED_KB_READ, REPO) as stalled:
            self.wait_ready(stalled, "snapshot-ready")
            self.note(victim, note_id="victim", status="draft")
            kb_store.kb_read(target="target")
            self.assertEqual(self.rows(observation), [(None,)])
            stats_files = [
                self.database.with_name(self.database.name + suffix)
                for suffix in ("", "-wal", "-shm", "-journal")
            ]
            before = snapshot_paths(*stats_files)
            self.finish(stalled)
            self.assertEqual(before, snapshot_paths(*stats_files))

        self.assertEqual(self.rows(observation), [(None,)])
        self.assertEqual(self.rows("SELECT read_count FROM daily_reads WHERE note_key = 'id:target'"), [(2,)])

    def test_first_publication_skips_the_old_snapshot_after_a_duplicate_appears(self):
        self.note()
        with self.process(_PAUSED_KB_READ, REPO) as stalled:
            self.wait_ready(stalled, "snapshot-ready")
            self.note("20-decisions/duplicate.md", note_id="target")
            self.finish(stalled)

        self.assertFalse(self.database.exists())
        self.assertEqual(list(self.workspace.state.glob(".usage-stats-*")), [])

    def test_corrupt_and_wrong_vault_databases_are_preserved(self):
        self.note()
        self.database.write_bytes(b"preserve this malformed database")
        corrupt_before = snapshot_paths(self.database)
        self.assertEqual(kb_store.kb_read(target="target")["body_md"], _BODY)
        report = self.stats()
        self.assertEqual(report["status"], "corrupt")
        self.assertTrue(all(value is None for value in report["source_counts"].values()))
        self.assertEqual(report["active_ranking"], [])
        self.assertEqual(corrupt_before, snapshot_paths(self.database))

        self.database.unlink()
        kb_store.kb_read(target="target")
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("UPDATE stats_meta SET vault_id = 'different-vault'")
            connection.commit()
        mismatch_before = snapshot_paths(self.database)
        self.assertEqual(kb_store.kb_read(target="target")["body_md"], _BODY)
        self.assertEqual(self.stats()["status"], "vault_mismatch")
        self.assertEqual(mismatch_before, snapshot_paths(self.database))

    def test_empty_malformed_or_linked_database_files_are_preserved(self):
        self.note()
        wal = self.database.with_name(self.database.name + "-wal")
        self.database.touch()
        self.assertEqual(self.stats()["status"], "corrupt")
        self.database.unlink()

        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("CREATE TABLE unexpected (value TEXT)")
        self.assertEqual(self.stats()["status"], "corrupt")
        self.database.unlink()
        wal.write_bytes(b"orphan wal")
        before = snapshot_paths(wal, self.database)
        self.assertEqual(kb_store.kb_read(target="target")["body_md"], _BODY)
        self.assertEqual(self.stats()["status"], "corrupt")
        self.assertEqual(before, snapshot_paths(wal, self.database))
        wal.unlink()

        outside = self.workspace.root / "other.sqlite"
        outside.write_bytes(b"other data")
        for link in (lambda: self.database.symlink_to(outside), lambda: os.link(outside, self.database)):
            link()
            before = snapshot_paths(outside, self.database)
            self.assertEqual(kb_store.kb_read(target="target")["body_md"], _BODY)
            self.assertEqual(self.stats()["status"], "corrupt")
            self.assertEqual(before, snapshot_paths(outside, self.database))
            self.database.unlink()

    def test_incomplete_scan_leaves_missing_or_existing_statistics_unchanged(self):
        self.note()
        necessary = self.workspace.vault / "40-concepts"
        moved = self.workspace.root / "missing-directory"
        necessary.rename(moved)
        self.assertEqual(kb_store.kb_read(target="target")["body_md"], _BODY)
        self.assertFalse(self.database.exists())
        report = self.stats()
        self.assertEqual(report["status"], "vault_incomplete")
        self.assertIsNone(report["formal_note_count"])
        moved.rename(necessary)
        kb_store.kb_read(target="target")
        necessary.rename(moved)

        before = snapshot_paths(self.database)
        self.assertEqual(kb_store.kb_read(target="target")["body_md"], _BODY)
        self.assertEqual(self.stats()["status"], "vault_incomplete")
        self.assertEqual(before, snapshot_paths(self.database))

        necessary.write_text("This is not a directory.", encoding="utf-8")
        with self.assertRaises(MemKBError) as raised:
            kb_store.kb_read(target="target")
        self.assertEqual(raised.exception.code, "VAULT_UNAVAILABLE")
        self.assertEqual(self.stats()["status"], "vault_incomplete")
        self.assertEqual(before, snapshot_paths(self.database))

    def test_external_writer_skips_stats_without_waiting_for_default_timeout(self):
        self.note()
        kb_store.kb_read(target="target")
        with self.process(_PROCESS_LOCK, self.database) as child:
            self.wait_ready(child, "locked")
            response = self.workspace.run([self.entry, "kb", "read", "--target", "target"], timeout=3)
            self.assertEqual(response.returncode, 0, response.stderr)
            self.assertEqual(json.loads(response.stdout)["body_md"], _BODY)
            report = self.stats()
            self.assertEqual(report["status"], "unavailable")
            self.assertIsNone(report["source_counts"]["unknown"])
            self.finish(child)
        self.assertEqual(self.rows("SELECT read_count FROM daily_reads"), [(1,)])

    def test_observation_updates_preserve_history_and_id_rename(self):
        self.note()
        moving = self.note("20-decisions/moving.md", note_id="CaseSensitive")
        self.read_at(_CLOCK)
        renamed = self.workspace.vault / "40-concepts/moved.md"
        moving.rename(renamed)
        record_read = usage_stats.record_read
        with patch.object(
            usage_stats, "record_read",
            side_effect=lambda *args, **kwargs: record_read(*args, **kwargs, now_utc=_CLOCK + timedelta(days=1)),
        ):
            kb_store.kb_read(target="CaseSensitive")
        self.assertEqual(self.rows(
            "SELECT first_observed_formal_at, last_read_path FROM note_observations WHERE note_key = 'id:CaseSensitive'"
        ), [(usage_stats.utc_isoformat(_CLOCK), "40-concepts/moved.md")])

        self.note("40-concepts/moved.md", note_id="CaseSensitive", status="draft")
        self.note("30-playbooks/new.md", note_id="new")
        self.note("30-playbooks/path.md", note_id=None)
        next_observation = _CLOCK + timedelta(days=2)
        self.read_at(next_observation)
        self.assertEqual(self.rows(
            "SELECT first_observed_formal_at FROM note_observations WHERE note_key = 'id:CaseSensitive'"
        ), [(None,)])
        self.assertEqual(self.rows(
            "SELECT first_observed_formal_at FROM note_observations WHERE note_key = 'id:new'"
        ), [(usage_stats.utc_isoformat(next_observation),)])

        self.note("40-concepts/moved.md", note_id="CaseSensitive", status="deprecated")
        self.read_at(_CLOCK + timedelta(days=3))
        self.note("40-concepts/moved.md", note_id="CaseSensitive", status=None)
        self.note("30-playbooks/path.md", note_id="added-later")
        promoted = _CLOCK + timedelta(days=4)
        self.read_at(promoted)
        self.assertEqual(self.rows(
            "SELECT note_key, first_observed_formal_at FROM note_observations "
            "WHERE note_key IN ('id:CaseSensitive', 'id:added-later', 'path:30-playbooks/path.md') ORDER BY note_key"
        ), [
            ("id:CaseSensitive", usage_stats.utc_isoformat(promoted)),
            ("id:added-later", usage_stats.utc_isoformat(promoted)),
            ("path:30-playbooks/path.md", usage_stats.utc_isoformat(next_observation)),
        ])
        self.assertEqual(self.rows("SELECT read_count FROM daily_reads WHERE note_key = 'id:CaseSensitive'"), [(1,)])

    def test_eligibility_and_success_only(self):
        self.note()
        duplicate = "20-decisions/duplicate.md"
        invalid = "20-decisions/invalid.md"
        inbox = "00-inbox/verified.md"
        unmarked = "40-concepts/unmarked.md"
        kit = "50-kits/kit.md"
        asset = "_assets/asset.md"
        self.note(duplicate, note_id="duplicate")
        self.note("40-concepts/duplicate.md", note_id="duplicate")
        self.note(invalid, note_id="invalid", extra="tags: wrong")
        self.note(inbox, note_id="inbox")
        self.note(unmarked, note_id=None, status=None)
        self.note(kit, note_id="kit", extra="template_files: [_assets/asset.md]")
        self.note(asset, note_id="asset")

        for path in (duplicate, invalid):
            self.assertEqual(kb_store.kb_read(target=path, target_kind="path")["body_md"], _BODY)
        with self.assertRaises(MemKBError):
            kb_store.kb_read(target=asset, target_kind="path")
        with self.assertRaises(MemKBError):
            kb_store.kb_read(target="target", section="Missing")
        with self.assertRaises(MemKBError):
            kb_store.kb_read(target="duplicate")
        invalid_source = self.workspace.working_directory / "arguments.json"
        invalid_source.write_text('{"target":"target","client":"codex"}', encoding="utf-8")
        forged = self.workspace.run([self.entry, "kb", "read", "--arguments-json", str(invalid_source)])
        self.assertEqual(forged.returncode, 1)
        self.workspace.run([self.entry, "kb", "map"], timeout=10).check_returncode()
        self.workspace.run([self.entry, "kb", "search", "--query", "successful"], timeout=10).check_returncode()
        self.workspace.run([self.entry, "pref", "read"], timeout=10).check_returncode()
        self.assertEqual(self.stats()["status"], "not_started")

        kb_store.kb_read(target="target")
        self.assertEqual(kb_store.kb_read(target="target", section="Section")["section"], "Section")
        kb_store.kb_read(target=inbox, target_kind="path", allow_draft=True)
        kb_store.kb_read(target=unmarked, target_kind="path")
        self.assertEqual(kb_store.kb_read(target="kit")["body_md"], _BODY)
        self.assertEqual(self.rows("SELECT note_key, read_status, read_count FROM daily_reads ORDER BY note_key"), [
            ("id:inbox", "draft", 1), ("id:kit", "formal", 1),
            ("id:target", "formal", 2), (f"path:{unmarked}", "formal", 1),
        ])
        self.assertEqual(self.rows(
            "SELECT first_observed_formal_at, last_read_at FROM note_observations WHERE note_key = 'id:inbox'"
        ), [(None, None)])
        self.assertEqual(self.stats()["source_counts"]["unknown"], 4)


if __name__ == "__main__":
    unittest.main()
