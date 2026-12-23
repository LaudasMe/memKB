"""Preference and candidate acceptance tests (AT-01 through AT-06)."""

import base64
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
from memkb import db, ops_recovery, pref_store, runtime


_WRITE_CHILD = """
import json
import sys
sys.path.insert(0, sys.argv[1])
from memkb import pref_store
from memkb.runtime import MemKBError
print("ready", flush=True)
sys.stdin.readline()
try:
    print(json.dumps(getattr(pref_store, sys.argv[2])(**json.loads(sys.argv[3]))))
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

    def append(self, request_id, proposed_statement="建议偏好", **fields):
        return pref_store.candidate_append(**{
            "request_id": request_id, "proposed_statement": proposed_statement,
            "evidence_summary": "已脱敏的推断摘要", "source_client": "codex", **fields,
        })

    def decide(self, request_id, candidate, decision="ACCEPT", **fields):
        return pref_store.candidate_adjudicate(**{
            "request_id": request_id, "candidate_id": candidate["candidate_id"],
            "expected_version": candidate["version"], "decision": decision,
            "resolved_by_client": "agy", **fields,
        })

    def revoke(self, request_id, preference, **fields):
        return pref_store.pref_revoke(**{
            "request_id": request_id, "pref_id": preference["pref_id"],
            "expected_version": preference["version"], "source_client": "dsh", **fields,
        })

    def retire_renamed_preference(self):
        original = self.upsert("original", "旧表述。")
        renamed = self.upsert("renamed", "撤销时的表述。", pref_id=original["pref_id"], expected_version=1)
        return self.revoke("retire", renamed)

    def preference_state(self):
        tables = {
            "shared_preferences": "pref_id", "preference_statement_history": "id",
            "preference_candidates": "candidate_id", "view_sync_meta": "view_name",
        }
        business_rows = db.read_snapshot(
            self.fixture.state, pref_store.DATABASE,
            tuple((f"SELECT * FROM {table} ORDER BY {key}", ()) for table, key in tables.items()),
        )
        return business_rows, snapshot_paths(self.view)

    def read_without_scratch(self, **fields):
        before = snapshot_paths(self.fixture.root)
        failure = AssertionError("Preference reads must not allocate scratch files")
        with patch.object(db, "TemporaryDirectory", create=True, side_effect=failure):
            with patch("tempfile.TemporaryDirectory", side_effect=failure):
                result = pref_store.pref_read(render_markdown=True, **fields)
        self.assertEqual(before, snapshot_paths(self.fixture.root))
        return result

    def compete(self, *payloads, operation="pref_upsert_direct"):
        processes = []
        try:
            for payload in payloads:
                processes.append(subprocess.Popen(
                    [sys.executable, "-I", "-B", "-c", _WRITE_CHILD,
                     str(REPO), operation, json.dumps(payload)],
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

    def test_candidate_append_merges_only_compatible_associations_and_replays(self):
        first_pref = self.upsert("first-pref", "已有偏好一")["pref_id"]
        other_pref = self.upsert("other-pref", "已有偏好二")["pref_id"]
        sequence = pref_store.pref_read()["view_sync_status"]
        first = self.append("first", "ＡＢＣ。", source_session_ref="session-1")
        linked = self.append("link", "abc!", related_pref_id=first_pref,
                             evidence_summary="补充的脱敏摘要")
        self.assertEqual(first["candidate_id"], linked["candidate_id"])
        self.assertEqual((2, 2, first_pref), (
            linked["occurrence_count"], linked["version"], linked["related_pref_id"],
        ))
        self.assertEqual(first, self.append("first", "ＡＢＣ。", source_session_ref="session-1"))
        self.assert_pref_error("IDEMPOTENCY_CONFLICT", self.append, "first", "ABC",
                               source_session_ref="session-1")
        continued = self.append("unlinked", "ABC", evidence_summary="补充的脱敏摘要")
        self.assertEqual((first["candidate_id"], 3, 3, first_pref), (
            continued["candidate_id"], continued["occurrence_count"],
            continued["version"], continued["related_pref_id"],
        ))
        other = self.append("other", "abc", related_pref_id=other_pref)
        self.assertNotEqual(first["candidate_id"], other["candidate_id"])
        self.assertEqual((1, 1), (other["version"], other["occurrence_count"]))
        self.assertEqual([("ＡＢＣ。", "已脱敏的推断摘要\n\n补充的脱敏摘要", "session-1")], self.rows(
            """SELECT proposed_statement, evidence_summary, source_session_ref
               FROM preference_candidates WHERE candidate_id = ?""",
            (first["candidate_id"],),
        ))
        self.assertEqual(sequence, pref_store.pref_read()["view_sync_status"])

    def test_candidate_append_requires_an_existing_association_in_scope(self):
        original = self.upsert("original")
        foreign = self.upsert("foreign", "其他作用域的偏好")
        with db.write_connection(self.fixture.state, pref_store.DATABASE) as connection:
            with db.write_transaction(connection):
                connection.execute(
                    "UPDATE shared_preferences SET scope = 'PROJECT:other' WHERE pref_id = ?",
                    (foreign["pref_id"],),
                )
        self.append("original-candidate")
        before = self.preference_state()
        for index, pref_id in enumerate(("pref_000000000000", foreign["pref_id"])):
            with self.subTest(pref_id=pref_id):
                request_id = f"invalid-association-{index}"
                for _ in range(2):
                    self.assert_pref_error("INVALID_ARGUMENT", self.append, request_id, related_pref_id=pref_id)
                self.assert_pref_error(
                    "IDEMPOTENCY_CONFLICT", self.append, request_id, related_pref_id=original["pref_id"],
                )
                self.assertEqual(before, self.preference_state())

    def test_candidate_evidence_rejects_sensitive_material_and_dedupes_multiline_blocks(self):
        first = "偏好示例\n\n已脱敏"
        second = '仅引用占位符 password=[REDACTED] 和 Authorization: Bearer <redacted>。'
        added = self.append("first", evidence_summary=first)
        self.append("second", evidence_summary=second)
        repeated = self.append("repeat", evidence_summary=first)
        self.assertEqual((added["candidate_id"], 3, 3), (
            repeated["candidate_id"], repeated["occurrence_count"], repeated["version"],
        ))
        candidate, = pref_store.candidate_list()["items"]
        self.assertEqual(f"{first}\n\n{second}", candidate["evidence_summary"])

        before = self.preference_state()
        for index, summary in enumerate((
            "示例 API_KEY=synthetic-test-value",
            '示例 {"password": "synthetic only"}',
            "Authorization: Bearer synthetic-only",
            "仅供测试 ghp_synthetic_only",
            "-----BEGIN OPENSSH PRIVATE KEY-----\n仅供测试\n-----END OPENSSH PRIVATE KEY-----",
            "示例路径 /Users/synthetic/private.md",
            "示例路径 /home/synthetic/private.md",
            "示例路径 ~/private.md",
            r"示例路径 C:\Users\synthetic\private.md",
        )):
            with self.subTest(index=index):
                error = self.assert_pref_error(
                    "INVALID_ARGUMENT", self.append, f"sensitive-{index}", evidence_summary=summary,
                )
                self.assertEqual("evidence_summary must exclude credentials, private keys and home paths",
                                 str(error))
                self.assertEqual({}, error.details)
                self.assertEqual(before, self.preference_state())
        receipts = self.rows("SELECT response_json FROM idempotency_keys WHERE request_id LIKE 'sensitive-%'")
        self.assertEqual(9, len(receipts))
        self.assertTrue(all("synthetic" not in response for response, in receipts))

    def test_at_02_linked_modification_rechecks_both_versions_states_and_scope(self):
        original = self.upsert("original", "原偏好")
        linked = self.append("linked", "修改建议", related_pref_id=original["pref_id"])
        change = self.payload(
            "edit", "经确认的偏好", pref_id=original["pref_id"], expected_version=1,
            source_candidate_id=linked["candidate_id"], expected_candidate_version=1,
            source_quote=None, confirmation_note="同意按第 1 条修改。",
        )
        current = self.append("dedupe", "修改建议")
        before = self.preference_state()
        self.assert_pref_error("VERSION_CONFLICT", pref_store.pref_upsert_direct, **change)
        self.assertEqual(before, self.preference_state())
        self.assert_pref_error(
            "IDEMPOTENCY_CONFLICT", pref_store.pref_upsert_direct,
            **{**change, "expected_candidate_version": current["version"]},
        )

        updated = pref_store.pref_upsert_direct(**{
            **change, "request_id": "edit-updated", "expected_candidate_version": current["version"],
        })
        self.assertEqual((original["pref_id"], 2, None, "同意按第 1 条修改。"), (
            updated["pref_id"], updated["version"], updated["source_quote"], updated["confirmation_note"],
        ))
        self.assertEqual([("原偏好", 1)], self.rows(
            "SELECT statement, pref_version FROM preference_statement_history"
        ))
        self.assertEqual([("MERGED_INTO_EXISTING", 3, original["pref_id"], "同意按第 1 条修改。")],
                         self.rows("""SELECT status, version, resulting_pref_id, resolution_note
                                      FROM preference_candidates"""))
        self.assertIn("- 经确认的偏好", self.view.read_text(encoding="utf-8"))

        rejected = self.append("rejected", "不接受的修改")
        self.decide("reject", rejected, "REJECT")
        pending = self.append("pending", "另一个建议")
        before = self.preference_state()
        invalid_attempts = (
            ("CANDIDATE_NOT_PENDING", "stale-candidate", rejected, 2),
            ("VERSION_CONFLICT", "stale-preference", pending, 1),
        )
        for code, request_id, candidate, pref_version in invalid_attempts:
            with self.subTest(code=code):
                self.assert_pref_error(
                    code, pref_store.pref_upsert_direct, **{
                        **change, "request_id": request_id, "expected_version": pref_version,
                        "source_candidate_id": candidate["candidate_id"],
                    },
                )
                self.assertEqual(before, self.preference_state())

        with db.write_connection(self.fixture.state, pref_store.DATABASE) as connection:
            with db.write_transaction(connection):
                connection.execute(
                    "UPDATE preference_candidates SET scope = 'PROJECT:other' WHERE candidate_id = ?",
                    (pending["candidate_id"],),
                )
        before = self.preference_state()
        self.assert_pref_error(
            "UNSUPPORTED_SCOPE", pref_store.pref_upsert_direct, **{
                **change, "request_id": "wrong-scope", "expected_version": 2,
                "source_candidate_id": pending["candidate_id"],
            },
        )
        self.assertEqual(before, self.preference_state())

        still_pending = self.append("pending-after-revoke", "候选仍待审")
        with db.write_connection(self.fixture.state, pref_store.DATABASE) as connection:
            with db.write_transaction(connection):
                connection.execute(
                    """UPDATE shared_preferences SET status = 'REVOKED', version = 3,
                       revoked_at = '2026-12-22T00:00:00Z' WHERE pref_id = ?""",
                    (original["pref_id"],),
                )
        before = self.preference_state()
        self.assert_pref_error(
            "REVOKED_MATCH_REQUIRES_CONFIRMATION", pref_store.pref_upsert_direct, **{
                **change, "request_id": "revoked-target", "expected_version": 3,
                "source_candidate_id": still_pending["candidate_id"],
                "expected_candidate_version": still_pending["version"],
            },
        )
        self.assertEqual(before, self.preference_state())

    def test_at_03_revoke_supersedes_only_pending_matches_and_replays_original_receipt(self):
        original = self.upsert("original", "旧表达。")
        renamed = self.upsert("renamed", "当前表达", pref_id=original["pref_id"], expected_version=1)
        other = self.upsert("other", "另一个正式偏好")
        historical = self.append("historical", "旧表达！", related_pref_id=other["pref_id"])
        current = self.append("current", "当前表达。")
        linked = self.append("linked", "两条候选同文", related_pref_id=original["pref_id"])
        unlinked = self.append("unlinked", "两条候选同文", related_pref_id=other["pref_id"])
        closed = self.append("closed", "别的相关建议", related_pref_id=original["pref_id"])
        self.decide("reject", closed, "REJECT")

        receipt = self.revoke("revoke", renamed, reason="用户撤回")
        self.assertEqual((original["pref_id"], 3, "REVOKED", 3), (
            receipt["pref_id"], receipt["version"], receipt["status"], receipt["superseded_candidate_count"],
        ))
        self.assertEqual([(3, "REVOKED", receipt["revoked_at"])], self.rows(
            "SELECT version, status, revoked_at FROM shared_preferences WHERE pref_id = ?", (original["pref_id"],),
        ))
        candidates = {candidate_id: values for candidate_id, *values in self.rows(
            """SELECT candidate_id, status, version, resolved_by_client, resolved_at, resolution_note
               FROM preference_candidates"""
        )}
        for match in (historical, current, linked):
            self.assertEqual(["SUPERSEDED", 2, "dsh", receipt["revoked_at"], "用户撤回"],
                             candidates[match["candidate_id"]])
        self.assertEqual(["PENDING", 1, None, None, None], candidates[unlinked["candidate_id"]])
        self.assertEqual(["REJECTED", 2], candidates[closed["candidate_id"]][:2])
        self.assertEqual([(4, 4)], self.rows("SELECT last_commit_seq, last_rendered_seq FROM view_sync_meta"))
        self.assertNotIn("当前表达", self.view.read_text(encoding="utf-8"))

        before = self.preference_state()
        self.assertEqual({**receipt, "code": "ALREADY_APPLIED"}, self.revoke("revoke", renamed, reason="用户撤回"))
        self.assert_pref_error("IDEMPOTENCY_CONFLICT", self.revoke, "revoke", renamed, reason="改理由")
        self.assert_pref_error("VERSION_CONFLICT", self.revoke, "stale-revoke", renamed)
        self.assert_pref_error("PREFERENCE_NOT_ACTIVE", self.revoke, "new-revoke", receipt)
        self.assertEqual(before, self.preference_state())

        restored = self.upsert("restore", "旧表达。", confirm_revoked_pref_id=receipt["pref_id"],
                               confirm_revoked_version=receipt["version"])
        before = self.preference_state()
        self.assertEqual(4, restored["version"])
        self.assertEqual({**receipt, "code": "ALREADY_APPLIED"}, self.revoke("revoke", renamed, reason="用户撤回"))
        self.assertEqual(before, self.preference_state())

    def test_at_03_revoke_and_candidate_invalidation_roll_back_together(self):
        original = self.upsert("original", "撤销目标")
        self.append("linked", "撤销目标")
        with db.write_connection(self.fixture.state, pref_store.DATABASE) as connection:
            connection.execute("""CREATE TRIGGER fail_candidate_update BEFORE UPDATE ON preference_candidates
                BEGIN SELECT RAISE(ABORT, 'test candidate update failure'); END""")
        before = self.preference_state()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "test candidate update failure"):
            self.revoke("failed-revoke", original)
        self.assertEqual(before, self.preference_state())
        self.assertEqual([], self.rows("SELECT request_id FROM idempotency_keys WHERE request_id = 'failed-revoke'"))

    def test_at_03_concurrent_revocations_check_the_live_version_and_apply_once(self):
        preference = self.upsert("create", "并发撤销")
        candidate = self.append("candidate", "并发撤销。")
        results = self.compete(*(
            {"request_id": f"revoke-{client}", "pref_id": preference["pref_id"],
             "expected_version": 1, "source_client": client}
            for client in ("agy", "dsh", "codex")
        ), operation="pref_revoke")
        applied, = [result for result in results if result.get("saved")]
        self.assertEqual((2, 1), (applied["version"], applied["superseded_candidate_count"]))
        self.assertEqual(["VERSION_CONFLICT", "VERSION_CONFLICT"], [
            result["code"] for result in results if "code" in result
        ])
        self.assertEqual([(2, "SUPERSEDED")], self.rows(
            "SELECT version, status FROM preference_candidates WHERE candidate_id = ?", (candidate["candidate_id"],),
        ))
        self.assertEqual([(2, 2)], self.rows("SELECT last_commit_seq, last_rendered_seq FROM view_sync_meta"))

    def test_at_03_explicit_history_query_is_disk_write_free_and_reports_verbatim_matches(self):
        self.assertEqual([], self.read_without_scratch(include_revoked_matches_for=["旧表述"])["revoked_matches"])
        revoked = self.retire_renamed_preference()
        live = self.upsert("live", "保留的偏好")
        ordinary = self.read_without_scratch()
        self.assertNotIn("revoked_matches", ordinary)
        self.assertNotIn("撤销时的表述", ordinary["markdown"])
        self.assertEqual([live["pref_id"]], [row["pref_id"] for row in ordinary["preferences"]])
        requested = self.read_without_scratch(
            include_revoked_matches_for=[" 旧表述！ ", "撤销时的表述", "旧表述", "保留的偏好", "无匹配"],
        )
        self.assertEqual({**ordinary, "revoked_matches": [
            {"pref_id": revoked["pref_id"], "version": revoked["version"], "revoked_at": revoked["revoked_at"],
             "matched_statement": statement} for statement in ("旧表述。", "撤销时的表述。")
        ]}, requested)
        self.assertEqual({**ordinary, "revoked_matches": []}, self.read_without_scratch(include_revoked_matches_for=[]))
        before = snapshot_paths(self.fixture.root)
        for value in ("旧表述", ("旧表述",), [True], [""], ["。！"], ["\ud800"], ["旧表述", {}]):
            self.assert_pref_error("INVALID_ARGUMENT", pref_store.pref_read, include_revoked_matches_for=value)
        self.assertEqual(before, snapshot_paths(self.fixture.root))
        self.assertFalse(self.fixture.vault.exists())

    def assert_confirmation_pair_receipts(self, submit, revoked):
        confirmation = {"confirm_revoked_pref_id": revoked["pref_id"], "confirm_revoked_version": revoked["version"]}
        stale = {**confirmation, "confirm_revoked_version": revoked["version"] - 1}
        before = self.preference_state()
        conflict = self.assert_pref_error("VERSION_CONFLICT", submit, "pair-conflict", **stale)
        rejections = {}
        for field, value in confirmation.items():
            partial = {field: value}
            request_id = f"partial-{field}"
            rejections[field] = self.assert_pref_error("INVALID_ARGUMENT", submit, request_id, **partial)
            self.assertEqual([("REJECTED",)], self.rows(
                "SELECT outcome_status FROM idempotency_keys WHERE request_id = ?", (request_id,),
            ))
            self.assert_pref_error("IDEMPOTENCY_CONFLICT", submit, request_id, **confirmation)
            self.assert_pref_error("IDEMPOTENCY_CONFLICT", submit, "pair-conflict", **{field: stale[field]})
        for field, value in (("confirm_revoked_pref_id", 2), ("confirm_revoked_version", True)):
            self.assert_pref_error("INVALID_ARGUMENT", submit, "malformed-pair", **{**confirmation, field: value})
        self.assertEqual([], self.rows("SELECT request_id FROM idempotency_keys WHERE request_id = 'malformed-pair'"))
        self.assertEqual(before, self.preference_state())

        applied = submit("complete-pair", **confirmation)
        before = self.preference_state()
        self.assertEqual(applied, submit("complete-pair", **confirmation))
        self.assertEqual(conflict.details, self.assert_pref_error(
            "VERSION_CONFLICT", submit, "pair-conflict", **stale,
        ).details)
        for field, value in confirmation.items():
            partial = {field: value}
            self.assert_pref_error("IDEMPOTENCY_CONFLICT", submit, "complete-pair", **partial)
            replay = self.assert_pref_error("INVALID_ARGUMENT", submit, f"partial-{field}", **partial)
            self.assertEqual(str(rejections[field]), str(replay))
        self.assertEqual(before, self.preference_state())

    def test_at_03_direct_partial_confirmation_participates_in_durable_receipts(self):
        revoked = self.retire_renamed_preference()

        def submit(request_id, **fields):
            return self.upsert(request_id, "旧表述。", **fields)

        self.assert_confirmation_pair_receipts(submit, revoked)

    def test_at_03_candidate_partial_confirmation_participates_in_durable_receipts(self):
        revoked = self.retire_renamed_preference()
        candidate = self.append("candidate", "旧表述。")

        def submit(request_id, **fields):
            return self.decide(request_id, candidate, user_confirmation_note="确认恢复。", **fields)

        self.assert_confirmation_pair_receipts(submit, revoked)

    def test_at_03_direct_restoration_requires_matching_id_and_version(self):
        revoked = self.retire_renamed_preference()
        pref_id = revoked["pref_id"]
        before = self.preference_state()
        for request, code, fields in (
            ("unconfirmed", "REVOKED_MATCH_REQUIRES_CONFIRMATION", {}),
            ("id-only", "INVALID_ARGUMENT", {"confirm_revoked_pref_id": pref_id}),
            ("wrong-id", "REVOKED_MATCH_REQUIRES_CONFIRMATION",
             {"confirm_revoked_pref_id": "pref_wrong", "confirm_revoked_version": 3}),
            ("stale", "VERSION_CONFLICT", {"confirm_revoked_pref_id": pref_id, "confirm_revoked_version": 2}),
        ):
            with self.subTest(request=request):
                self.assert_pref_error(code, self.upsert, request, "旧表述！", **fields)
                self.assertEqual(before, self.preference_state())
        confirmation = {"confirm_revoked_pref_id": pref_id, "confirm_revoked_version": 3,
                        "source_quote": "用户亲口确认", "confirmation_note": "恢复这条旧偏好"}
        self.assert_pref_error("IDEMPOTENCY_CONFLICT", self.upsert, "unconfirmed", "旧表述！", **confirmation)
        restored = self.upsert("restore", "旧表述！", **confirmation)
        self.assertEqual((pref_id, 4, "DIRECT", "用户亲口确认", "恢复这条旧偏好"), (
            restored["pref_id"], restored["version"], restored["origin_type"],
            restored["source_quote"], restored["confirmation_note"],
        ))
        self.assertEqual([("旧表述。", 1), ("撤销时的表述。", 3)], self.rows(
            "SELECT statement, pref_version FROM preference_statement_history ORDER BY id"
        ))
        self.assertEqual([(None, "ACTIVE")], self.rows("SELECT revoked_at, status FROM shared_preferences"))
        self.assertEqual([], pref_store.pref_read(include_revoked_matches_for=["旧表述"])["revoked_matches"])
        before = self.preference_state()
        self.assertEqual(restored, self.upsert("restore", "旧表述！", **confirmation))
        self.assertEqual(before, self.preference_state())

    def assert_candidate_restoration(self, revoked, candidate):
        note = {"user_confirmation_note": "同意恢复这条偏好。"}
        pref_id = revoked["pref_id"]
        before = self.preference_state()
        for request, code, fields in (
            ("unconfirmed", "REVOKED_MATCH_REQUIRES_CONFIRMATION", {}),
            ("stale", "VERSION_CONFLICT", {"confirm_revoked_pref_id": pref_id, "confirm_revoked_version": 2}),
            ("wrong-id", "REVOKED_MATCH_REQUIRES_CONFIRMATION",
             {"confirm_revoked_pref_id": "pref_wrong", "confirm_revoked_version": 3}),
        ):
            self.assert_pref_error(code, self.decide, request, candidate, **note, **fields)
            self.assertEqual(before, self.preference_state())
        confirmation = {**note, "confirm_revoked_pref_id": pref_id, "confirm_revoked_version": 3}
        receipt = self.decide("restore", candidate, **confirmation)
        self.assertEqual((pref_id, "ACCEPTED", candidate["version"] + 1), (
            receipt["resulting_pref_id"], receipt["status"], receipt["version"],
        ))
        active, = pref_store.pref_read()["preferences"]
        self.assertEqual((pref_id, 4, "CANDIDATE_CONFIRMED", None, note["user_confirmation_note"]), (
            active["pref_id"], active["version"], active["origin_type"], active["source_quote"],
            active["confirmation_note"],
        ))
        self.assertTrue(pref_store.pref_read()["view_sync_status"]["up_to_date"])
        before = self.preference_state()
        self.assertEqual(receipt, self.decide("restore", candidate, **confirmation))
        self.assert_pref_error("IDEMPOTENCY_CONFLICT", self.decide, "restore", candidate,
                               **{**confirmation, "confirm_revoked_version": 4})
        self.assertEqual(before, self.preference_state())
        return active

    def test_at_03_accepting_a_historical_statement_restores_the_original_id(self):
        revoked = self.retire_renamed_preference()
        candidate = self.append("candidate", "旧表述！")
        self.assertEqual("旧表述！", self.assert_candidate_restoration(revoked, candidate)["statement"])

    def test_at_03_accepting_a_linked_different_statement_restores_the_original_id(self):
        revoked = self.retire_renamed_preference()
        candidate = self.append("candidate", "与前文不同的新表述", related_pref_id=revoked["pref_id"])
        self.assertEqual("与前文不同的新表述", self.assert_candidate_restoration(revoked, candidate)["statement"])

    def test_at_03_confirmed_restoration_preserves_active_uniqueness_and_pending_candidate(self):
        first = self.upsert("original", "后来与另一条偏好重合")
        q = self.upsert("rename", "另一种描述", pref_id=first["pref_id"], expected_version=1)
        p = self.upsert("active", "后来与另一条偏好重合")
        revoked = self.revoke("revoke", q)
        candidate = self.append("candidate", p["statement"], related_pref_id=q["pref_id"])
        before = self.preference_state()
        confirmation = {"confirm_revoked_pref_id": q["pref_id"], "confirm_revoked_version": revoked["version"]}
        self.assert_pref_error("REVOKED_MATCH_REQUIRES_CONFIRMATION", self.decide, "ask", candidate,
                               user_confirmation_note="同意。")
        error = self.assert_pref_error("DUPLICATE_ACTIVE_PREFERENCE", self.decide, "confirm", candidate,
                                       user_confirmation_note="确认恢复。", **confirmation)
        self.assertEqual(p["pref_id"], error.details["pref_id"])
        self.assert_pref_error("DUPLICATE_ACTIVE_PREFERENCE", self.upsert, "direct", p["statement"], **confirmation)
        self.assertEqual(before, self.preference_state())

        edit_candidate = self.append("new-edit", "修改目前生效的偏好", related_pref_id=p["pref_id"])
        before = self.preference_state()
        self.assert_pref_error(
            "REVOKED_MATCH_REQUIRES_CONFIRMATION", self.upsert, "edit", q["statement"],
            pref_id=p["pref_id"], expected_version=p["version"], source_candidate_id=edit_candidate["candidate_id"],
            expected_candidate_version=edit_candidate["version"], **confirmation,
        )
        self.assertEqual(before, self.preference_state())

    def test_at_03_direct_creation_reports_active_duplicate_before_revoked_history(self):
        original = self.upsert("original", "旧表述。")
        renamed = self.upsert("rename", "修改后的表述", pref_id=original["pref_id"], expected_version=1)
        active = self.upsert("active", "旧表述！")
        revoked = self.revoke("revoke", renamed)
        before = self.preference_state()
        for request_id, confirmation in (
            ("direct", {}),
            ("confirmed", {"confirm_revoked_pref_id": revoked["pref_id"], "confirm_revoked_version": revoked["version"]}),
        ):
            duplicate = self.assert_pref_error(
                "DUPLICATE_ACTIVE_PREFERENCE", self.upsert, request_id, "旧表述", **confirmation,
            )
            self.assertEqual(active["pref_id"], duplicate.details["pref_id"])
            self.assertEqual(before, self.preference_state())

    def test_at_03_multiple_revoked_matches_require_selection_and_honor_explicit_association(self):
        first = self.upsert("first", "相同表述")
        renamed = self.upsert("rename", "曾经改过的表述", pref_id=first["pref_id"], expected_version=1)
        other = self.upsert("other", "相同表述")
        revoked = [self.revoke("retire-first", renamed), self.revoke("retire-other", other)]
        unrelated, intended = sorted(revoked, key=lambda result: result["pref_id"])
        candidate = self.append("suggest", "相同表述", related_pref_id=intended["pref_id"])
        self.assertEqual(intended["pref_id"], candidate["conflict_hints"]["revoked_pref_id"])
        unconfirmed = self.assert_pref_error(
            "REVOKED_MATCH_REQUIRES_CONFIRMATION", self.upsert, "ambiguous", "相同表述",
        )
        self.assertEqual({(row["pref_id"], row["version"]) for row in revoked}, {
            (row["pref_id"], row["version"]) for row in unconfirmed.details["revoked_matches"]
        })
        history = pref_store.pref_read(include_revoked_matches_for=["相同表述"])["revoked_matches"]
        self.assertEqual({(row["pref_id"], "相同表述") for row in revoked}, {
            (row["pref_id"], row["matched_statement"]) for row in history
        })
        before = self.preference_state()
        mismatch = self.assert_pref_error(
            "REVOKED_MATCH_REQUIRES_CONFIRMATION", self.decide, "wrong-selection", candidate,
            user_confirmation_note="确认。", confirm_revoked_pref_id=unrelated["pref_id"],
            confirm_revoked_version=unrelated["version"],
        )
        self.assertEqual(intended["pref_id"], mismatch.details["pref_id"])
        self.assertEqual(before, self.preference_state())
        receipt = self.decide("choose", candidate, user_confirmation_note="确认。",
                              confirm_revoked_pref_id=intended["pref_id"], confirm_revoked_version=intended["version"])
        self.assertEqual(intended["pref_id"], receipt["resulting_pref_id"])
        self.assertEqual([(unrelated["pref_id"], unrelated["version"])], self.rows(
            "SELECT pref_id, version FROM shared_preferences WHERE status = 'REVOKED'"
        ))

    def test_at_04_candidate_pagination_filtered_count_and_partial_review(self):
        cold = snapshot_paths(self.fixture.root)
        self.assertEqual({"items": [], "next_cursor": None, "total_pending": 0},
                         pref_store.candidate_list())
        self.assertEqual(cold, snapshot_paths(self.fixture.root))
        self.assertEqual((0, None), (pref_store.pref_read()["pending_candidate_count"],
                                    pref_store.pref_read()["organizer_hint"]))
        original = self.upsert("existing", "Existing")
        view_before = snapshot_paths(self.view)
        with patch.object(pref_store, "_now", return_value="2026-12-22T00:00:00Z"):
            existing = self.append("existing-candidate", "Ｅｘｉｓｔｉｎｇ！")
            fresh = self.append("fresh", "新候选")
            third = self.append("third", "第三条候选")
            rejected = self.append("rejected", "曾被拒绝")
            self.decide("reject", rejected, "REJECT")
            repeated = self.append("repeated", "曾被拒绝！")
        self.assertEqual(view_before, snapshot_paths(self.view))
        self.assertEqual(1, pref_store.pref_read()["view_sync_status"]["last_commit_seq"])
        before = snapshot_paths(self.fixture.root)
        with patch("tempfile.TemporaryDirectory", side_effect=AssertionError("list must not write")):
            page = pref_store.candidate_list(limit=2)
            second_page = pref_store.candidate_list(limit=2, cursor=page["next_cursor"])
            rejected_page = pref_store.candidate_list(status="REJECTED")
        self.assertEqual(before, snapshot_paths(self.fixture.root))
        items = page["items"] + second_page["items"]
        self.assertEqual(sorted(
            (item["candidate_id"] for item in (existing, fresh, third, repeated)), reverse=True,
        ), [item["candidate_id"] for item in items])
        self.assertIsNone(second_page["next_cursor"])
        self.assertEqual(4, rejected_page["total_pending"])
        self.assertEqual([rejected["candidate_id"]],
                         [item["candidate_id"] for item in rejected_page["items"]])
        hints = {item["candidate_id"]: item["conflict_hints"] for item in items}
        self.assertEqual(original["pref_id"], hints[existing["candidate_id"]]["active_pref_id"])
        self.assertEqual(rejected["candidate_id"],
                         hints[repeated["candidate_id"]]["rejected_candidate_id"])
        self.assertTrue(pref_store.pref_read()["organizer_hint"])
        invalid_anchor = json.dumps(["PENDING", "2026-12-22T00:00:00Z", "cand_ABCDEF123456"])
        invalid_id_cursor = base64.urlsafe_b64encode(invalid_anchor.encode("ascii")).decode("ascii")
        for args in ({"limit": 0}, {"limit": 101}, {"limit": True}, {"status": "ALL"},
                     {"cursor": "invalid"}, {"cursor": 7}, {"cursor": invalid_id_cursor},
                     {"status": "REJECTED", "cursor": page["next_cursor"]}):
            with self.subTest(args=args):
                self.assert_pref_error("INVALID_ARGUMENT", pref_store.candidate_list, **args)
        selected = next(item for item in items if item["candidate_id"] == fresh["candidate_id"])
        accepted = self.decide(
            "accept", selected, final_statement="确认后的正式表述",
            user_confirmation_note="同意这条修改后的表述。",
        )
        self.assertEqual("ACCEPTED", accepted["status"])
        self.assertEqual(3, pref_store.candidate_list()["total_pending"])
        self.assertEqual(
            {item["candidate_id"] for item in (existing, third, repeated)},
            {item["candidate_id"] for item in pref_store.candidate_list()["items"]},
        )
        self.assertEqual([("确认后的正式表述", "CANDIDATE_CONFIRMED", None, "同意这条修改后的表述。")],
                         self.rows("""SELECT statement, origin_type, source_quote, confirmation_note
                                      FROM shared_preferences WHERE pref_id = ?""",
                                   (accepted["resulting_pref_id"],)))
        before = self.preference_state()
        self.assertEqual(accepted, self.decide(
            "accept", selected, final_statement="确认后的正式表述",
            user_confirmation_note="同意这条修改后的表述。",
        ))
        self.assert_pref_error(
            "IDEMPOTENCY_CONFLICT", self.decide, "accept", selected, final_statement="改写",
            user_confirmation_note="同意这条修改后的表述。",
        )
        self.assert_pref_error(
            "IDEMPOTENCY_CONFLICT", self.decide, "accept", selected, final_statement="",
            user_confirmation_note="同意这条修改后的表述。",
        )
        self.assert_pref_error(
            "IDEMPOTENCY_CONFLICT", self.decide, "accept", selected,
            final_statement="确认后的正式表述", user_confirmation_note="",
        )
        self.assert_pref_error(
            "INVALID_ARGUMENT", self.decide, "accept", selected, final_statement=123,
            user_confirmation_note="同意这条修改后的表述。",
        )
        self.assert_pref_error("CANDIDATE_NOT_PENDING", self.decide, "reject-late", selected, "REJECT")
        self.assertEqual(before, self.preference_state())
        merge_view = snapshot_paths(self.view)
        merged = self.decide("merge", existing, user_confirmation_note="同意归并到已有偏好。")
        self.assertEqual(("MERGED_INTO_EXISTING", original["pref_id"]),
                         (merged["status"], merged["resulting_pref_id"]))
        self.assertEqual(view_before.keys(), merge_view.keys())
        self.assertEqual(merge_view, snapshot_paths(self.view))
        self.assertEqual([("Existing", 1)], self.rows(
            "SELECT statement, version FROM shared_preferences WHERE pref_id = ?", (original["pref_id"],),
        ))

    def test_at_04_confirmation_validation_version_and_oldest_pending_hint(self):
        with patch.object(pref_store, "_now", return_value="2026-12-15T00:00:00.000000Z"):
            old = self.append("old", "旧待审候选")
        with patch.object(pref_store, "_now", return_value="2026-12-22T00:00:00.000000Z"):
            self.assertIsNone(pref_store.pref_read()["organizer_hint"])
            self.append("repeat", "旧待审候选")
        with patch.object(pref_store, "_now", return_value="2026-12-22T00:00:00.000001Z"):
            before = snapshot_paths(self.fixture.root)
            read = pref_store.pref_read()
            self.assertEqual(1, read["pending_candidate_count"])
            self.assertTrue(read["organizer_hint"])
            self.assertEqual(before, snapshot_paths(self.fixture.root))
        self.assert_pref_error("INVALID_ARGUMENT", self.decide, "missing-note", old)
        before = self.preference_state()
        self.assert_pref_error("VERSION_CONFLICT", self.decide, "stale", old, "REJECT")
        self.assertEqual(before, self.preference_state())

    def test_at_04_revoked_current_history_association_and_recheck_precede_merge(self):
        prior = self.upsert("prior", "后来撤销的旧表述")
        self.upsert("rename", "撤销时的表述", pref_id=prior["pref_id"], expected_version=1)
        active = self.upsert("active", "后来撤销的旧表述")
        historical = self.append("historical", "后来撤销的旧表述")
        self.assertEqual(active["pref_id"], historical["conflict_hints"]["active_pref_id"])
        self.assertIsNone(historical["conflict_hints"]["revoked_pref_id"])

        # Story 2.3 owns the public revoke transition. Seed its relevant result.
        with db.write_connection(self.fixture.state, pref_store.DATABASE) as connection:
            with db.write_transaction(connection):
                connection.execute(
                    """UPDATE shared_preferences SET status = 'REVOKED', version = 3,
                       revoked_at = '2026-12-22T00:00:00Z' WHERE pref_id = ?""",
                    (prior["pref_id"],),
                )
        related = self.append("related", "正文不同", related_pref_id=prior["pref_id"])
        current = self.append("current", "撤销时的表述")
        alternative = self.append("alternative", "与撤销无关的候选")
        for row in (related, current):
            self.assertEqual(prior["pref_id"], row["conflict_hints"]["revoked_pref_id"])
        hints = {row["candidate_id"]: row["conflict_hints"] for row in pref_store.candidate_list()["items"]}
        self.assertEqual(prior["pref_id"], hints[historical["candidate_id"]]["revoked_pref_id"])
        self.assertEqual(active["pref_id"], hints[historical["candidate_id"]]["active_pref_id"])
        before = self.preference_state()
        for index, (candidate, fields) in enumerate((
            (historical, {}), (related, {}), (current, {}),
            (alternative, {"final_statement": "后来撤销的旧表述"}),
        )):
            with self.subTest(index=index):
                conflict = self.assert_pref_error(
                    "REVOKED_MATCH_REQUIRES_CONFIRMATION", self.decide, f"blocked-{index}", candidate,
                    user_confirmation_note="同意这一条。", **fields,
                )
                self.assertEqual(prior["pref_id"], conflict.details["pref_id"])
                self.assertEqual(3, conflict.details["current_version"])
                self.assertEqual(before, self.preference_state())
        for index, (statement, candidate) in enumerate((
            ("新正文", related), ("后来撤销的旧表述", alternative),
        )):
            self.assert_pref_error(
                "REVOKED_MATCH_REQUIRES_CONFIRMATION", self.upsert, f"blocked-edit-{index}", statement,
                pref_id=active["pref_id"], expected_version=1, source_candidate_id=candidate["candidate_id"],
                expected_candidate_version=candidate["version"],
            )
            self.assertEqual(before, self.preference_state())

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
            "idx_cand_status_scope", "idx_cand_dedupe", "purged_preference_requests", "preference_purge_progress",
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

    def test_purge_invalidates_only_affected_success_and_conflict_receipts(self):
        old_statement = "Synthetic historical shared wording"
        original = self.upsert("purge-original", old_statement)
        target = original["pref_id"]
        current = self.upsert("purge-renamed", "Synthetic new wording", pref_id=target, expected_version=1)
        old_candidate = self.append("purge-unlinked-history", old_statement)
        self.decide("purge-reject-history", old_candidate, "REJECT")
        linked = self.append("purge-linked", "Synthetic separate text", related_pref_id=target)
        linked_error = {
            "request_id": "purge-linked-error", "candidate_id": linked["candidate_id"],
            "expected_version": 999, "decision": "REJECT", "resolved_by_client": "cli",
        }
        self.assert_pref_error("VERSION_CONFLICT", pref_store.candidate_adjudicate, **linked_error)

        other = self.upsert("keep-reused-history", old_statement)
        candidate = self.append("keep-candidate-with-purged-hint", old_statement, related_pref_id=other["pref_id"])
        self.assertEqual(old_candidate["candidate_id"], candidate["conflict_hints"]["rejected_candidate_id"])
        other_decision = self.decide("keep-own-candidate-receipt", candidate, user_confirmation_note="Synthetic confirmation")
        self.assertEqual(other["pref_id"], other_decision["resulting_pref_id"])
        other_unrelated = self.upsert("keep-unrelated", "Synthetic unrelated shared wording")
        self.revoke("purge-revoked", current)
        conflict_payload = self.payload("purge-revoked-conflict", current["statement"])
        conflict = self.assert_pref_error(
            "REVOKED_MATCH_REQUIRES_CONFIRMATION", pref_store.pref_upsert_direct, **conflict_payload,
        )
        self.assertEqual(target, conflict.details["revoked_matches"][0]["pref_id"])

        result = ops_recovery.purge_pref(pref_id=target, confirm=True)
        self.assertEqual("complete", result["status"])
        self.assertEqual({"preferences": 1, "history": 1, "candidates": 2, "receipts": 9}, result["affected"])
        self.assertEqual(
            [(candidate["candidate_id"], other["pref_id"], other["pref_id"])],
            self.rows("SELECT candidate_id, related_pref_id, resulting_pref_id FROM preference_candidates"),
        )
        self.assertCountEqual([other["pref_id"], other_unrelated["pref_id"]],
                              [row["pref_id"] for row in pref_store.pref_read()["preferences"]])
        self.assertEqual(other, self.upsert("keep-reused-history", old_statement))
        self.assertEqual(other_decision, self.decide(
            "keep-own-candidate-receipt", candidate, user_confirmation_note="Synthetic confirmation",
        ))

        receipts = self.compete(self.payload("purge-original", old_statement), conflict_payload)
        for receipt in receipts:
            self.assertEqual("REQUEST_PURGED", receipt["code"])
            self.assertEqual({}, receipt["details"])
            self.assertNotIn(target, json.dumps(receipt))
            self.assertNotIn(old_statement, json.dumps(receipt))
        self.assert_pref_error("REQUEST_PURGED", pref_store.candidate_adjudicate, **linked_error)
        self.assert_pref_error(
            "REQUEST_PURGED", self.append, "keep-candidate-with-purged-hint", old_statement,
            related_pref_id=other["pref_id"],
        )

    def test_purge_write_lock_or_transaction_failure_leaves_all_records_intact(self):
        original = self.upsert("atomic-purge-create", "Synthetic before edit")
        target = original["pref_id"]
        self.upsert("atomic-purge-edit", "Synthetic after edit", pref_id=target, expected_version=1)
        self.append("atomic-purge-candidate", related_pref_id=target)

        with closing(sqlite3.connect(self.database, isolation_level=None)) as blocked:
            blocked.execute("BEGIN IMMEDIATE")
            before = snapshot_paths(self.fixture.state)
            with patch.object(db, "BUSY_TIMEOUT_MS", 50):
                self.assert_pref_error("PURGE_BUSY", ops_recovery.purge_pref, pref_id=target, confirm=True)
            self.assertEqual(before, snapshot_paths(self.fixture.state))
            blocked.rollback()

        with db.write_connection(self.fixture.state, pref_store.DATABASE) as connection:
            connection.execute(
                "CREATE TRIGGER interrupt_purge BEFORE DELETE ON shared_preferences "
                "BEGIN SELECT RAISE(ABORT, 'injected deletion failure'); END"
            )
        before = self.preference_state()
        receipts = self.rows("SELECT * FROM idempotency_keys ORDER BY request_id")
        self.assert_pref_error("PURGE_FAILED", ops_recovery.purge_pref, pref_id=target, confirm=True)
        self.assertEqual(before, self.preference_state())
        self.assertEqual(receipts, self.rows("SELECT * FROM idempotency_keys ORDER BY request_id"))
        for table in pref_store._PURGE_TABLES:
            self.assertEqual([], self.rows(f"SELECT * FROM {table}"))

    def test_purge_preserves_unrelated_historical_receipt_with_shared_literals(self):
        shared = {"source_quote": "Synthetic shared quote", "confirmation_note": "Synthetic shared note"}
        target = self.upsert("purge-literal", "Synthetic target statement", **shared)
        other = self.upsert("keep-old-receipt", "Synthetic first unrelated statement", **shared)
        modified = self.upsert("keep-new-receipt", "Synthetic latest unrelated statement", pref_id=other["pref_id"],
                               expected_version=1, source_quote="Synthetic new quote", confirmation_note="Synthetic new note")
        lookup = "SELECT * FROM idempotency_keys WHERE request_id = 'keep-old-receipt'"
        previous_receipt = self.rows(lookup)

        result = ops_recovery.purge_pref(pref_id=target["pref_id"], confirm=True)
        self.assertEqual("complete", result["status"])
        self.assertEqual(previous_receipt, self.rows(lookup))
        self.assertEqual(other, self.upsert("keep-old-receipt", "Synthetic first unrelated statement", **shared))
        self.assertEqual([(modified["statement"], modified["confirmation_note"])],
                         self.rows("SELECT statement, confirmation_note FROM shared_preferences"))
        self.assert_pref_error("REQUEST_PURGED", self.upsert, "purge-literal", "Synthetic target statement", **shared)

    def test_purge_scrubs_revoke_reasons_from_retained_candidates_across_restore_cycles(self):
        shared = "Synthetic reused wording"
        original = self.upsert("purge-reason-initial", shared)
        target = self.upsert("purge-reason-edited", "Synthetic latest wording", pref_id=original["pref_id"], expected_version=1)
        other = self.upsert("keep-reason-owner", shared)
        reasons = ("Synthetic target revoke reason 4af9", "Synthetic target revoke reason d810")
        scrubbed = set()
        for cycle, reason in enumerate(reasons):
            candidate = self.append(f"keep-reason-link-{cycle}", shared, related_pref_id=other["pref_id"])
            scrubbed.add(candidate["candidate_id"])
            revoked = self.revoke(f"purge-reason-revoked-{cycle}", target, reason=reason)
            target = self.upsert(f"purge-reason-restored-{cycle}", target["statement"],
                                 confirm_revoked_pref_id=target["pref_id"], confirm_revoked_version=revoked["version"])
        self.append("keep-other-owned-candidate", shared, related_pref_id=other["pref_id"])
        self.revoke("keep-other-owned-reason", other, reason="Synthetic other preference reason")
        rows_sql = "SELECT * FROM preference_candidates ORDER BY candidate_id"
        before, = db.read_snapshot(self.fixture.state, pref_store.DATABASE, ((rows_sql, ()),))
        self.assertCountEqual(reasons, [row["resolution_note"] for row in before if row["candidate_id"] in scrubbed])
        self.assertEqual(["Synthetic other preference reason"],
                         [row["resolution_note"] for row in before if row["candidate_id"] not in scrubbed])

        self.assertEqual("complete", ops_recovery.purge_pref(pref_id=target["pref_id"], confirm=True)["status"])
        after, = db.read_snapshot(self.fixture.state, pref_store.DATABASE, ((rows_sql, ()),))
        self.assertEqual([dict(row, resolution_note=None) if row["candidate_id"] in scrubbed else row
                          for row in before], after)
        for path in self.fixture.state.glob("preferences.sqlite*"):
            contents = path.read_bytes()
            for reason in reasons:
                self.assertNotIn(reason.encode(), contents, path.name)

    def test_purge_removes_target_wording_from_candidate_linked_to_different_preference(self):
        marker = "Synthetic private target wording 124b"
        target = self.upsert("purge-wording-owner", marker)
        other = self.upsert("keep-different-wording", "Independent preference on a different subject")
        candidate = self.append("purge-wording-candidate", marker, related_pref_id=other["pref_id"])
        self.revoke("purge-wording-revocation", target)
        self.assertEqual([(candidate["candidate_id"], "SUPERSEDED")], self.rows(
            "SELECT candidate_id, status FROM preference_candidates"
        ))

        self.assertEqual("complete", ops_recovery.purge_pref(pref_id=target["pref_id"], confirm=True)["status"])
        self.assertEqual([], self.rows("SELECT candidate_id FROM preference_candidates"))
        self.assertEqual(other, self.upsert("keep-different-wording", "Independent preference on a different subject"))
        self.assert_pref_error("REQUEST_PURGED", self.append, "purge-wording-candidate", marker,
                               related_pref_id=other["pref_id"])
        for path in self.fixture.state.glob("preferences.sqlite*"):
            self.assertNotIn(marker.encode(), path.read_bytes(), path.name)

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
