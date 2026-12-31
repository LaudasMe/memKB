"""Story 2 CLI, governance and read-only diagnostics acceptance."""

import json
import os
import sqlite3
import sys
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from helpers import REPO, isolated_workspace, snapshot_paths
from memkb import kb_store, stats_report, usage_stats
from memkb.runtime import MemKBError, resolve_runtime_paths

_AS_OF = datetime(2026, 12, 25, tzinfo=timezone.utc)
_TARGET = "10-research/target.md"
_TARGET_ID = "target"
_BODY = "## Section\nA successful read.\n"
_CLIENTS = ("codex", "agy", "dsh", "cli", "unknown")
_GROUPS = {
    "active": "活跃知识",
    "identity_pending": "身份连续性待确认",
    "observation_unknown": "观察时间未知",
    "observation_pending": "观察期未满",
    "candidates": "满 90 天未记录到读取",
}
_FIXED_CLI = """
import sys
from datetime import datetime
sys.path.insert(0, sys.argv[1])
from memkb.cli import main
raise SystemExit(main(sys.argv[3:], as_of_utc=datetime.fromisoformat(sys.argv[2])))
"""
_LEAVE_WAL = """
import os
import sqlite3
import sys
connection = sqlite3.connect(sys.argv[1])
connection.execute("UPDATE daily_reads SET read_count = read_count + 2")
connection.commit()
os._exit(0)
"""


def _init(workspace):
    completion = workspace.init()
    if completion.returncode != 0:
        raise RuntimeError(completion.stderr)


def _note(workspace, rel_path, *, note_id, status="verified", title=None, extra=""):
    path = workspace.vault / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = []
    if note_id is not None:
        fields.append(f"id: {note_id}")
    if status is not None:
        fields.append(f"status: {status}")
    if title is not None:
        fields.append(f"title: {title}")
    if extra:
        fields.append(extra)
    content = "\n".join(fields)
    path.write_text(f"---\n{content}\n---\n{_BODY}", encoding="utf-8")
    return path


def _read_at(workspace, at, target=_TARGET_ID, **arguments):
    record_read = usage_stats.record_read
    with patch.dict(os.environ, workspace.env, clear=True), patch.object(
        usage_stats, "record_read",
        side_effect=lambda *args, **kwargs: record_read(*args, **kwargs, now_utc=at),
    ):
        return kb_store.kb_read(target=target, **arguments)


def _write_reads(workspace, events):
    """Seed formal history after a real successful read has registered note identities."""
    with closing(sqlite3.connect(workspace.state / usage_stats.STATS_DATABASE)) as connection, connection:
        for note_id, rel_path, at, client, count in events:
            key = f"id:{note_id}"
            stamp = usage_stats.utc_isoformat(at)
            observation, = connection.execute(
                "SELECT last_read_at FROM note_observations WHERE note_key = ?", (key,),
            ).fetchall()
            if observation[0] is None or observation[0] < stamp:
                connection.execute(
                    "UPDATE note_observations SET last_read_at = ?, last_read_path = ? WHERE note_key = ?",
                    (stamp, rel_path, key),
                )
            connection.execute(
                "INSERT INTO daily_reads VALUES (?, ?, ?, 'formal', ?) "
                "ON CONFLICT (note_key, day, client, read_status) "
                "DO UPDATE SET read_count = read_count + excluded.read_count",
                (key, at.date().isoformat(), client, count),
            )


def seed_a11(workspace):
    """Initialize an A11 WorkspaceFixture and return candidate paths and equal-title paths."""
    _init(workspace)
    _note(workspace, _TARGET, note_id=_TARGET_ID)
    candidate_paths = []
    same_title_paths = []
    for index in range(80):
        directory = "10-research" if index % 2 == 0 else "20-decisions"
        rel_path = f"{directory}/待复核-{index:02}.md"
        title = "同名知识" if index in (0, 1) else None
        _note(workspace, rel_path, note_id=f"candidate-{index:02}", title=title)
        candidate_paths.append(rel_path)
        if title is not None:
            same_title_paths.append(rel_path)

    events = []
    for index in range(24):
        directory = "10-research" if index % 2 == 0 else "20-decisions"
        note_id = f"active-{index:02}"
        rel_path = f"{directory}/{note_id}.md"
        _note(workspace, rel_path, note_id=note_id)
        events.append((note_id, rel_path, _AS_OF - timedelta(days=1), "codex", 25 - index))
    _read_at(workspace, _AS_OF - timedelta(days=120))
    events.append((_TARGET_ID, _TARGET, _AS_OF - timedelta(days=45), "cli", 1))
    _write_reads(workspace, events)
    return candidate_paths, same_title_paths


def seed_a07_corrupt(workspace):
    """Initialize a separate WorkspaceFixture with an unreadable statistics database."""
    _init(workspace)
    _note(workspace, _TARGET, note_id=_TARGET_ID)
    database = workspace.state / usage_stats.STATS_DATABASE
    database.write_bytes(b"Unsupported sqlite contents for A07")
    return database


class StatsReportAcceptance(unittest.TestCase):
    def setUp(self):
        fixture = isolated_workspace()
        self.workspace = fixture.__enter__()
        self.addCleanup(fixture.__exit__, None, None, None)
        self.database = self.workspace.state / usage_stats.STATS_DATABASE

    def note(self, rel_path=_TARGET, *, note_id=_TARGET_ID, **kwargs):
        return _note(self.workspace, rel_path, note_id=note_id, **kwargs)

    def read_at(self, at, target=_TARGET_ID, **arguments):
        return _read_at(self.workspace, at, target, **arguments)

    def run_cli(self, *arguments, as_of=None):
        if as_of is None:
            return self.workspace.run(["memkb", *arguments])
        return self.workspace.run([
            sys.executable, "-I", "-B", "-c", _FIXED_CLI, str(REPO), as_of.isoformat(), *arguments,
        ])

    def output(self, *arguments, as_of=None):
        completion = self.run_cli(*arguments, as_of=as_of)
        self.assertEqual(completion.returncode, 0, completion.stderr)
        self.assertEqual(completion.stderr, "")
        return completion.stdout

    def report(self, *arguments, as_of=_AS_OF):
        report = json.loads(self.output("stats", "--json", *arguments, as_of=as_of))
        self.assertIs(type(report), dict)
        return report

    def doctor(self):
        return json.loads(self.output("doctor"))["databases"]["usage_stats"]

    def group_paths(self, report, group):
        return [row["rel_path"] for row in report["governance"][group]]

    def assert_degraded(self, status):
        report = self.report(as_of=None)
        self.assertEqual(report["status"], status)
        self.assertEqual(report["source_counts"], dict.fromkeys(_CLIENTS))
        self.assertEqual(report["active_ranking"], [])
        self.assertEqual(report["governance"], {group: [] for group in _GROUPS})
        return report

    def test_at_case_05_current_eligibility_and_utc_read_counts(self):
        _init(self.workspace)
        self.note()
        for key, status in (("marked", "verified"), ("plain", None), ("draft", "draft"),
                            ("retired", "deprecated"), ("dup", "verified"), ("alias", "verified")):
            self.note(f"60-cases/{key}.md", note_id="dup" if key == "alias" else key, status=status,
                      title=key, extra="type: case")
        self.output("kb", "search", "--query", "successful", "--doc-type", "case")
        self.output("kb", "map", "--include-drafts")
        self.assertEqual("not_started", self.report("--type", "case")["status"])
        self.read_at(_AS_OF - timedelta(days=31), "plain", client="cli")
        self.read_at(_AS_OF, "marked", client="cli")
        self.read_at(_AS_OF, "marked", section="Section", client="cli")
        self.read_at(_AS_OF, "plain", client="agy")
        self.read_at(_AS_OF, "retired", allow_deprecated=True)
        self.read_at(_AS_OF, "draft", allow_draft=True)
        self.read_at(_AS_OF, "60-cases/dup.md", target_kind="path")
        self.read_at(_AS_OF)
        with self.assertRaises(MemKBError) as raised:
            self.read_at(_AS_OF, "marked", section="Absent")
        self.assertEqual(["Section"], raised.exception.details["available_headings"])
        with patch.object(usage_stats, "_connect", side_effect=sqlite3.OperationalError("read-only")) as blocked:
            self.assertEqual(_BODY, self.read_at(_AS_OF, "marked")["body_md"])
            blocked.assert_called_once()
        report = self.report("--type", "case")
        self.assertEqual(("case", "30d", 2), (report["doc_type"], report["window"], report["formal_note_count"]))
        self.assertEqual([("marked", 2), ("plain", 1)],
                         [(row["title"], row["read_count"]) for row in report["active_ranking"]])
        text = self.output("stats", "--type", "case", as_of=_AS_OF)
        self.assertIn("统计范围 case · 正式笔记 2 篇", text)
        self.assertIn("近 30 个 UTC 自然日", text)
        self.assertIn("60-cases/marked.md · marked · 活跃 1 天 · 读取 2 次", text)
        self.assertIn("60-cases/plain.md · plain [状态未填写] · 活跃 1 天 · 读取 1 次", text)
        top = self.report("--type", "case", "--window", "90d", "--top", "1")["active_ranking"]
        self.assertEqual([("plain", 2, 2)], [(row["title"], row["read_count"], row["active_days"]) for row in top])
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual([("id:draft", "draft", 1), ("id:retired", "deprecated", 1)], connection.execute(
                "SELECT note_key, read_status, read_count FROM daily_reads WHERE read_status != 'formal' ORDER BY note_key"
            ).fetchall())
        self.note("60-cases/draft.md", note_id="draft", title="promoted")
        self.assertEqual(report["active_ranking"], self.report("--type", "case")["active_ranking"])

    def test_a01_warming_up_at_14_days_does_not_age_old_notes(self):
        _init(self.workspace)
        self.note()
        for index in range(100):
            old = self.note(
                f"40-concepts/old-{index}.md", note_id=f"old-{index}",
                extra="created: 2024-12-25\nupdated_at: 2024-12-25",
            )
            then = (_AS_OF - timedelta(days=730)).timestamp()
            os.utime(old, (then, then))
        start = _AS_OF - timedelta(days=14)
        self.read_at(start)

        report = self.report()
        self.assertEqual(report["status"], "warming_up")
        self.assertEqual(report["formal_note_count"], 101)
        self.assertEqual(report["observed_days"], 14)
        self.assertEqual(report["tracking_since"], usage_stats.utc_isoformat(start))
        self.assertEqual(report["source_counts"]["unknown"], 1)
        self.assertEqual(report["governance"], {group: [] for group in _GROUPS})
        self.assertIn("14 / 90 天", self.output("stats", as_of=_AS_OF))

    def test_a02_exact_boundaries_and_recent_read_outside_utc_day_window(self):
        _init(self.workspace)
        self.note()
        mature = "10-research/mature.md"
        exact_read = "10-research/exact-read.md"
        recent_read = "10-research/recent-read.md"
        for name, rel_path in (("mature", mature), ("exact-read", exact_read), ("recent-read", recent_read)):
            self.note(rel_path, note_id=name)
        start = _AS_OF - timedelta(days=90)
        self.read_at(start)
        self.assertEqual(self.report(as_of=_AS_OF - timedelta(microseconds=1))["status"], "warming_up")
        _write_reads(self.workspace, [
            ("exact-read", exact_read, start, "cli", 1),
            ("recent-read", recent_read, start + timedelta(hours=1), "cli", 1),
        ])

        report = self.report("--window", "90d")
        self.assertEqual(report["status"], "ready")
        self.assertEqual(report["observed_days"], 90)
        self.assertEqual(self.group_paths(report, "candidates"), [exact_read, mature, _TARGET])
        self.assertEqual(self.group_paths(report, "active"), [recent_read])
        self.assertEqual(report["active_ranking"], [])
        text = self.output("stats", "--window", "90d", as_of=_AS_OF)
        for phrase in ("满 90 天未记录到读取", "偶发漏记", "人工判断", "直接复用附件", "kb_search", "Obsidian"):
            self.assertIn(phrase, text)

    def test_a03_observation_begins_when_newly_formal_note_is_seen(self):
        _init(self.workspace)
        self.note()
        start = _AS_OF - timedelta(days=100)
        self.read_at(start)
        late = "20-decisions/late.md"
        self.note(late, note_id="late", extra="created: 2024-12-25\nupdated_at: 2024-12-25")
        self.read_at(start + timedelta(days=80))

        report = self.report()
        self.assertEqual(report["observed_days"], 100)
        self.assertEqual(self.group_paths(report, "observation_pending"), [late])
        self.assertEqual(self.group_paths(report, "active"), [_TARGET])
        self.assertEqual(self.group_paths(report, "candidates"), [])
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute(
                "SELECT first_observed_formal_at, last_read_at FROM note_observations WHERE note_key = 'id:late'",
            ).fetchall(), [(usage_stats.utc_isoformat(start + timedelta(days=80)), None)])

    def test_a04_and_a05_ranking_uses_utc_days_counts_latest_read_and_note_key(self):
        _init(self.workspace)
        self.note()
        ranks = {
            "one-day": "10-research/one-day.md",
            "many-days": "10-research/many-days.md",
            "z-id": "10-research/a-path.md",
            "a-id": "10-research/z-path.md",
            "b-id": "10-research/earlier.md",
            "cross-source": "10-research/cross-source.md",
            "boundary": "10-research/boundary.md",
            "before-window": "10-research/before-window.md",
        }
        for note_id, rel_path in ranks.items():
            self.note(rel_path, note_id=note_id)
        self.read_at(_AS_OF - timedelta(days=100))
        last = _AS_OF - timedelta(hours=1)
        events = [
            ("one-day", ranks["one-day"], last, "codex", 60),
            ("boundary", ranks["boundary"], _AS_OF - timedelta(days=29), "cli", 1),
            ("before-window", ranks["before-window"], _AS_OF - timedelta(days=30), "cli", 1),
        ]
        events.extend(
            ("many-days", ranks["many-days"], last - timedelta(days=offset), "codex", 4 if offset == 0 else 1)
            for offset in range(15)
        )
        events.extend(
            (note_id, ranks[note_id], last - timedelta(minutes=age), "dsh", 5)
            for note_id, age in (("a-id", 0), ("z-id", 0), ("b-id", 1))
        )
        events.extend(("cross-source", ranks["cross-source"], last, source, 1) for source in ("codex", "agy", "cli"))
        _write_reads(self.workspace, events)

        report = self.report()
        expected = ["many-days", "one-day", "a-id", "z-id", "b-id", "cross-source", "boundary"]
        self.assertEqual([row["rel_path"] for row in report["active_ranking"]], [ranks[note_id] for note_id in expected])
        self.assertEqual(
            [(row["active_days"], row["read_count"]) for row in report["active_ranking"]],
            [(15, 18), (1, 60), (1, 5), (1, 5), (1, 5), (1, 3), (1, 1)],
        )
        self.assertEqual(report["source_counts"], {"codex": 79, "agy": 1, "dsh": 15, "cli": 3, "unknown": 1})
        self.assertIn("cli 含人工和维护读取", report["source_counts_scope"])
        self.assertIn(ranks["before-window"], self.group_paths(report, "active"))
        self.assertIn(
            ranks["before-window"],
            [row["rel_path"] for row in self.report("--window", "90d")["active_ranking"]],
        )

    def test_a07_corrupt_and_wrong_vault_are_visible_to_stats_and_doctor(self):
        seed_a07_corrupt(self.workspace)
        paths = (self.workspace.state, self.workspace.vault, *self.workspace.external_paths)
        before = snapshot_paths(*paths)
        report = self.assert_degraded("corrupt")
        self.assertIsNone(report["tracking_since"])
        self.assertIsNone(report["observed_days"])
        self.assertEqual(self.doctor()["status"], "corrupt")
        self.assertEqual(before, snapshot_paths(*paths))
        self.assertEqual(json.loads(self.output("kb", "read", "--target", _TARGET_ID))["body_md"], _BODY)

        self.database.unlink()
        self.read_at(_AS_OF - timedelta(days=120))
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE stats_meta SET vault_id = 'another-vault'")
        before = snapshot_paths(*paths)
        self.assert_degraded("vault_mismatch")
        self.assertEqual(self.doctor()["status"], "vault_mismatch")
        self.assertEqual(before, snapshot_paths(*paths))

    def test_missing_or_mismatched_precise_latest_read_blocks_governance(self):
        _init(self.workspace)
        self.note()
        started = _AS_OF - timedelta(days=100)
        latest = _AS_OF - timedelta(days=90) + timedelta(hours=1)
        self.read_at(started)
        self.read_at(latest)
        report = self.report("--window", "90d")
        self.assertEqual(self.group_paths(report, "active"), [_TARGET])
        self.assertEqual(report["active_ranking"], [])

        for previous_time, previous_path in ((None, None), (usage_stats.utc_isoformat(started), _TARGET)):
            with self.subTest(previous_time=previous_time):
                with closing(sqlite3.connect(self.database)) as connection, connection:
                    connection.execute(
                        "UPDATE note_observations SET last_read_at = ?, last_read_path = ?",
                        (previous_time, previous_path),
                    )
                before = snapshot_paths(self.database)
                self.assert_degraded("corrupt")
                self.assertEqual(self.doctor()["status"], "corrupt")
                self.assertEqual(self.read_at(_AS_OF)["body_md"], _BODY)
                self.assertEqual(before, snapshot_paths(self.database))

    def test_case_insensitive_identity_schema_returns_corrupt_json(self):
        _init(self.workspace)
        self.note("10-research/upper.md", note_id="X")
        self.note("10-research/lower.md", note_id="x")
        started = _AS_OF - timedelta(days=120)
        recent = _AS_OF - timedelta(days=1)
        with patch.dict(os.environ, self.workspace.env, clear=True):
            vault_id = resolve_runtime_paths().config.vault_id
        with closing(sqlite3.connect(self.database)) as connection, connection:
            for statement in usage_stats._SCHEMA:
                connection.execute(statement.replace("note_key TEXT PRIMARY KEY", "note_key TEXT COLLATE NOCASE PRIMARY KEY"))
            connection.execute("INSERT INTO stats_meta VALUES (1, 1, ?, ?)", (vault_id, usage_stats.utc_isoformat(started)))
            connection.execute("INSERT INTO note_observations VALUES ('id:X', 'id', ?, ?, ?)", (
                usage_stats.utc_isoformat(started),
                usage_stats.utc_isoformat(recent),
                "10-research/upper.md",
            ))
            connection.execute(
                "INSERT INTO daily_reads VALUES ('id:x', ?, 'codex', 'formal', 1)", (recent.date().isoformat(),),
            )
            self.assertEqual(connection.execute("PRAGMA quick_check").fetchall(), [("ok",)])

        before = snapshot_paths(self.database)
        self.assert_degraded("corrupt")
        self.assertEqual(self.doctor()["status"], "corrupt")
        self.assertEqual(self.read_at(_AS_OF, "x")["body_md"], _BODY)
        self.assertEqual(before, snapshot_paths(self.database))

    def test_staged_database_requires_successful_checkpoint_before_publication(self):
        _init(self.workspace)
        self.note()
        checkpoints = []

        class BusyCheckpoint(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                if sql == "PRAGMA wal_checkpoint(TRUNCATE)":
                    checkpoints.append(sql)
                    return super().execute("SELECT 1, 4, 0")
                return super().execute(sql, parameters)

        def connect_staging(path):
            return sqlite3.connect(
                f"{path.as_uri()}?mode=rw", uri=True, timeout=0, isolation_level=None, factory=BusyCheckpoint,
            )

        at = _AS_OF - timedelta(days=10)
        with patch.object(usage_stats, "_connect", side_effect=connect_staging):
            self.assertEqual(self.read_at(at)["body_md"], _BODY)
        self.assertEqual(checkpoints, ["PRAGMA wal_checkpoint(TRUNCATE)"])
        self.assertEqual(list(self.workspace.state.glob(".usage-stats-*")), [])
        self.assertEqual(list(self.workspace.state.glob(self.database.name + "*")), [])
        self.assertEqual(self.report()["status"], "not_started")

        self.assertEqual(self.read_at(at)["body_md"], _BODY)
        self.assertEqual(self.report()["source_counts"]["unknown"], 1)
        self.assertEqual(list(self.workspace.state.glob(self.database.name + "*")), [self.database])

    def test_a07_writer_lock_and_incomplete_vault_degrade_through_cli(self):
        _init(self.workspace)
        self.note()
        self.read_at(_AS_OF - timedelta(days=120))
        paths = (self.workspace.state, self.workspace.vault, *self.workspace.external_paths)
        with closing(sqlite3.connect(self.database, isolation_level=None)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            before = snapshot_paths(*paths)
            report = self.assert_degraded("unavailable")
            self.assertIsNone(report["observed_days"])
            self.assertEqual(self.doctor()["status"], "unavailable")
            self.assertEqual(before, snapshot_paths(*paths))
            connection.rollback()

        missing = self.workspace.vault / "40-concepts"
        missing.rename(self.workspace.root / "moved-concepts")
        before = snapshot_paths(*paths)
        report = self.assert_degraded("vault_incomplete")
        self.assertIsNone(report["formal_note_count"])
        self.assertEqual(before, snapshot_paths(*paths))

        missing.write_text("This is a file", encoding="utf-8")
        before = snapshot_paths(*paths)
        report = self.assert_degraded("vault_incomplete")
        self.assertIsNone(report["formal_note_count"])
        self.assertEqual(before, snapshot_paths(*paths))

    def test_a08_a09_stable_id_retains_reads_and_renamed_path_needs_confirmation(self):
        _init(self.workspace)
        self.note()
        stable = self.note("10-research/stable.md", note_id="stable")
        by_path = self.note("10-research/no-id.md", note_id=None)
        start = _AS_OF - timedelta(days=100)
        self.read_at(start)
        recent = _AS_OF - timedelta(days=7)
        self.read_at(recent, "stable", client="codex")
        self.read_at(recent, "10-research/no-id.md", target_kind="path", client="cli")
        stable_current = "40-concepts/stable-current.md"
        path_current = "40-concepts/path-current.md"
        stable.rename(self.workspace.vault / stable_current)
        by_path.rename(self.workspace.vault / path_current)

        report = self.report()
        self.assertEqual(self.group_paths(report, "active"), [stable_current])
        self.assertEqual(self.group_paths(report, "identity_pending"), [path_current])
        self.assertEqual(self.group_paths(report, "candidates"), [_TARGET])
        self.assertEqual(report["governance"]["identity_pending"][0]["markers"], ["path_identity"])
        self.assertEqual(report["source_counts"]["cli"], 0)
        self.assertEqual(report["active_ranking"][0]["last_read_at"], usage_stats.utc_isoformat(recent))
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute(
                "SELECT first_observed_formal_at, last_read_path FROM note_observations WHERE note_key = 'id:stable'",
            ).fetchall(), [(usage_stats.utc_isoformat(start), "10-research/stable.md")])

    def test_a10_draft_reads_do_not_count_after_promotion(self):
        _init(self.workspace)
        self.note()
        draft = "00-inbox/draft.md"
        self.note(draft, note_id="promoted", status="verified")
        self.read_at(_AS_OF - timedelta(days=100))
        for count in range(20):
            self.read_at(_AS_OF - timedelta(hours=20 - count), "promoted", client="codex", allow_draft=True)
        promoted = "20-decisions/promoted.md"
        (self.workspace.vault / draft).rename(self.workspace.vault / promoted)
        self.read_at(_AS_OF)

        report = self.report()
        self.assertEqual(self.group_paths(report, "observation_pending"), [promoted])
        self.assertEqual(self.group_paths(report, "candidates"), [])
        self.assertEqual([row["rel_path"] for row in report["active_ranking"]], [_TARGET])
        self.assertEqual(report["source_counts"]["codex"], 0)
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute(
                "SELECT read_status, SUM(read_count) FROM daily_reads WHERE note_key = 'id:promoted' GROUP BY read_status",
            ).fetchall(), [("draft", 20)])
            self.assertEqual(connection.execute(
                "SELECT first_observed_formal_at FROM note_observations WHERE note_key = 'id:promoted'",
            ).fetchall(), [(usage_stats.utc_isoformat(_AS_OF),)])

    def test_a13_eligibility_duplicate_alert_and_current_note_markers(self):
        _init(self.workspace)
        self.note()
        duplicate_a = "10-research/duplicate.md"
        duplicate_b = "20-decisions/duplicate.md"
        unmarked = "30-playbooks/unmarked.md"
        kit = "50-kits/kit.md"
        invalid = "10-research/invalid.md"
        inbox = "00-inbox/verified.md"
        asset = "_assets/kits/asset.md"
        self.note(duplicate_a, note_id="duplicate")
        self.note(unmarked, note_id="unmarked", status=None)
        self.note(kit, note_id="kit", extra=f"template_files: [{asset}]")
        self.note(invalid, note_id="invalid", extra="tags: unsupported-scalar")
        self.note(inbox, note_id="inbox")
        self.note(asset, note_id="asset")
        self.read_at(_AS_OF - timedelta(days=120))
        self.read_at(_AS_OF - timedelta(days=4), "duplicate", client="codex")
        self.read_at(_AS_OF - timedelta(days=2), "kit", client="agy")
        self.note(duplicate_b, note_id="duplicate")
        result = self.read_at(_AS_OF, duplicate_a, target_kind="path", client="cli")
        self.assertEqual(result["body_md"], _BODY)

        report = self.report()
        self.assertEqual(report["formal_note_count"], 3)
        self.assertEqual(report["source_counts"], {"codex": 0, "agy": 1, "dsh": 0, "cli": 0, "unknown": 1})
        self.assertEqual(report["duplicate_ids"], [{"id": "duplicate", "rel_paths": [duplicate_a, duplicate_b]}])
        self.assertEqual(self.group_paths(report, "candidates"), [_TARGET, unmarked])
        self.assertEqual(report["governance"]["candidates"][1]["markers"], ["unmarked_formal"])
        self.assertEqual(report["active_ranking"][0]["markers"], ["kit_card"])
        self.assertEqual(report["governance"]["active"][0]["rel_path"], kit)
        self.assertEqual(report["governance"]["active"][0]["markers"], ["kit_card"])
        text = self.output("stats", as_of=_AS_OF)
        self.assertIn("Vault 重复 ID", text)
        self.assertIn(f"duplicate · {duplicate_a} · {duplicate_b}", text)
        self.assertIn("状态未填写", text)
        self.assertIn("kit 说明卡，不代表附件复用", text)

    def test_a11_and_a15_text_json_parity_full_lists_and_type_before_top(self):
        candidates, equal_title = seed_a11(self.workspace)
        by_path = "10-research/handwritten.md"
        pending = "10-research/pending.md"
        unknown = "10-research/unknown.md"
        self.note(by_path, note_id=None)
        self.note(pending, note_id="pending")
        self.read_at(_AS_OF - timedelta(hours=1), "active-00")
        self.note(unknown, note_id="unknown")

        report = self.report()
        text = self.output("stats", as_of=_AS_OF)
        self.assertEqual(report["status"], "ready")
        self.assertEqual(len(report["active_ranking"]), 20)
        self.assertEqual(self.group_paths(report, "candidates"), sorted(candidates))
        self.assertEqual(self.group_paths(report, "identity_pending"), [by_path])
        self.assertEqual(self.group_paths(report, "observation_pending"), [pending])
        self.assertEqual(self.group_paths(report, "observation_unknown"), [unknown])
        self.assertIn(_TARGET, self.group_paths(report, "active"))
        self.assertNotIn(_TARGET, [row["rel_path"] for row in report["active_ranking"]])
        same_title = [row for row in report["governance"]["candidates"] if row["rel_path"] in equal_title]
        self.assertEqual({row["title"] for row in same_title}, {"同名知识"})
        self.assertEqual({row["rel_path"] for row in same_title}, set(equal_title))
        self.assertIn("按路径统计", text)
        self.assertIn("正式笔记 108 篇", text)
        self.assertIn(report["as_of_utc"], text)
        self.assertIn(report["tracking_since"], text)
        self.assertIn("120 / 90 天", text)
        self.assertIn(" · ".join(f"{client} {count}" for client, count in report["source_counts"].items()), text)

        ranking_text, governance_text = text.split("治理分档（近 90 天，全部来源）\n")
        text_ranking_rows = [line for line in ranking_text.splitlines() if line.startswith("  ")]
        expected_ranking = [
            f'  {row["rel_path"]} · {row["title"]} · 活跃 {row["active_days"]} 天 · 读取 {row["read_count"]} 次'
            for row in report["active_ranking"]
        ]
        self.assertEqual(text_ranking_rows, expected_ranking)
        text_groups = {}
        for line in governance_text.splitlines():
            if line.startswith("  "):
                text_groups[group_label].append(line.strip().split(" · ", 1)[0])
            else:
                group_label = line.split("（", 1)[0]
                text_groups[group_label] = []
        self.assertEqual(
            text_groups,
            {label: self.group_paths(report, group) for group, label in _GROUPS.items()},
        )

        limited = self.report("--top", "1", "--window", "90d")
        self.assertEqual(limited["governance"], report["governance"])
        self.assertEqual(limited["source_counts"], report["source_counts"])
        self.assertEqual(len(limited["active_ranking"]), 1)
        extended = self.report("--top", "100", "--window", "90d")
        self.assertIn(_TARGET, [row["rel_path"] for row in extended["active_ranking"]])
        filtered = self.report("--type", "decision", "--top", "1")
        self.assertEqual(filtered["doc_type"], "decision")
        self.assertEqual([row["rel_path"] for row in filtered["active_ranking"]], ["20-decisions/active-01.md"])
        decision_candidates = sorted(path for path in candidates if path.startswith("20-decisions/"))
        self.assertEqual(self.group_paths(filtered, "candidates"), decision_candidates)
        self.assertEqual(filtered["formal_note_count"], 52)

    def test_a15_argument_errors_and_execution_errors_leave_stdout_empty(self):
        _init(self.workspace)
        for arguments in (("--top", "0"), ("--top", "-1"), ("--top", "one"), ("--type", "other"), ("--window", "14d")):
            with self.subTest(arguments=arguments):
                completion = self.run_cli("stats", "--json", *arguments)
                self.assertEqual(completion.returncode, 2, completion.stderr)
                self.assertEqual(completion.stdout, "")
                self.assertIn("INVALID_ARGUMENT", completion.stderr)
        (self.workspace.state / "config.json").write_text("invalid JSON", encoding="utf-8")
        completion = self.run_cli("stats", "--json")
        self.assertEqual(completion.returncode, 1, completion.stderr)
        self.assertEqual(completion.stdout, "")
        self.assertIn("INVALID_CONFIG", completion.stderr)

    def test_a17_query_and_doctor_leave_all_files_and_live_wal_unchanged(self):
        _init(self.workspace)
        self.note()
        paths = (self.workspace.state, self.workspace.vault, *self.workspace.external_paths)
        before = snapshot_paths(*paths)
        report = self.assert_degraded("not_started")
        self.assertEqual(report["formal_note_count"], 1)
        health = self.doctor()
        self.assertEqual(health["status"], "not_started")
        self.assertIn("kb_read", health["message"])
        for suffix in ("", "-wal", "-shm", "-journal"):
            self.assertFalse(self.database.with_name(self.database.name + suffix).exists())
        self.assertEqual(before, snapshot_paths(*paths))

        self.read_at(_AS_OF - timedelta(days=120))
        keep_wal = self.workspace.run([sys.executable, "-I", "-B", "-c", _LEAVE_WAL, str(self.database)])
        self.assertEqual(keep_wal.returncode, 0, keep_wal.stderr)
        for suffix in ("-wal", "-shm"):
            self.assertTrue(self.database.with_name(self.database.name + suffix).exists())
        new = "40-concepts/new.md"
        self.note(new, note_id="new", extra="created: 2024-12-25\nupdated_at: 2024-12-25")
        before = snapshot_paths(*paths)
        for _ in range(2):
            report = self.report()
            self.assertEqual(report["status"], "ready")
            self.assertEqual(report["formal_note_count"], 2)
            self.assertEqual(report["source_counts"]["unknown"], 3)
            self.assertEqual(report["source_counts"]["cli"], 0)
            self.assertEqual(self.group_paths(report, "observation_unknown"), [new])
            self.assertEqual(self.group_paths(report, "candidates"), [_TARGET])
            text = self.output("stats", as_of=_AS_OF)
            self.assertIn(f"观察时间未知（1 篇）\n  {new}", text)
            self.assertEqual(self.doctor()["status"], "ready")
            self.assertEqual(before, snapshot_paths(*paths))

    def test_observed_demotion_restarts_formal_observation_and_keeps_old_reads(self):
        _init(self.workspace)
        self.note()
        start = _AS_OF - timedelta(days=120)
        moved_paths = {
            "draft": "20-decisions/demoted-draft.md",
            "deprecated": "20-decisions/demoted-deprecated.md",
        }
        for status, rel_path in moved_paths.items():
            self.note(rel_path, note_id=status)
        self.read_at(start)
        for status, rel_path in moved_paths.items():
            self.read_at(start, status, client="dsh")
            self.note(rel_path, note_id=status, status=status)
        self.read_at(_AS_OF - timedelta(days=2))
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute(
                "SELECT DISTINCT first_observed_formal_at FROM note_observations WHERE note_key != 'id:target'",
            ).fetchall(), [(None,)])
        for status, rel_path in moved_paths.items():
            self.note(rel_path, note_id=status)
        promoted = _AS_OF - timedelta(days=1)
        self.read_at(promoted)

        report = self.report()
        self.assertEqual(report["source_counts"]["dsh"], 2)
        self.assertEqual(self.group_paths(report, "observation_pending"), sorted(moved_paths.values()))
        self.assertEqual(self.group_paths(report, "candidates"), [])
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute(
                "SELECT DISTINCT first_observed_formal_at FROM note_observations WHERE note_key != 'id:target'",
            ).fetchall(), [(usage_stats.utc_isoformat(promoted),)])

        for at in (start - timedelta(seconds=1), promoted - timedelta(seconds=1)):
            with self.subTest(at=at):
                rolled_back = self.report(as_of=at)
                self.assertEqual(rolled_back["status"], "clock_invalid")
                self.assertIsNone(rolled_back["observed_days"])
                self.assertEqual(rolled_back["source_counts"], dict.fromkeys(_CLIENTS))
                self.assertEqual(rolled_back["governance"], {group: [] for group in _GROUPS})

    def test_report_uses_one_stable_vault_scan_and_one_database_snapshot(self):
        _init(self.workspace)
        self.note()
        self.read_at(_AS_OF - timedelta(days=100))
        with patch.dict(os.environ, self.workspace.env, clear=True):
            paths = resolve_runtime_paths()
            with patch.object(kb_store, "scan_vault", wraps=kb_store.scan_vault) as scan, patch(
                "memkb.db.read_snapshot", wraps=usage_stats.db.read_snapshot,
            ) as read:
                report = stats_report.build_report(paths, as_of_utc=_AS_OF)
        scan.assert_called_once_with(paths, stable=True)
        self.assertEqual(read.call_count, 1)
        self.assertEqual(read.call_args.args[:2], (self.workspace.state, usage_stats.STATS_DATABASE))
        self.assertEqual(report["status"], "ready")


if __name__ == "__main__":
    unittest.main()
