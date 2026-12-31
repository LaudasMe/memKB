"""Vault classification, search, synchronization and live reading acceptance tests."""

import json
import os
import sqlite3
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path
from threading import Event
from unittest.mock import patch
from uuid import UUID

from helpers import REPO, isolated_workspace, snapshot_paths
from memkb import db, kb_draft, kb_store
from memkb.kb_draft import DRAFT_DATABASE, kb_write_draft
from memkb.kb_parser import classify_note, inspect_relationships, parse_frontmatter
from memkb.kb_store import (
    INDEX_DATABASE, diagnose_index, diagnose_vault, kb_map, kb_read, kb_search, read_note,
    reindex, scan_vault,
)
from memkb.runtime import MemKBError, resolve_runtime_paths


class FrontmatterTests(unittest.TestCase):
    def test_supported_yaml_subset(self):
        parsed = parse_frontmatter(
            "---\r\n"
            "title: 'It''s a # title' # comment\r\n"
            'tags: [alpha, "with, comma", "with # sign",]\r\n'
            'quoted: "first\\nsecond \\u8bb0"\r\n'
            "enabled: true\r\n"
            "updated_at: 2026-12-22\r\n"
            "url: https://example.invalid/page#anchor # comment\r\n"
            "sources:\r\n"
            "  # list comment\r\n"
            "  - 'source 1'\r\n"
            '  - "source 2" # comment\r\n'
            "plain_list:\r\n"
            "- one\r\n"
            "- two\r\n"
            "literal: |\r\n"
            "  first\r\n"
            "  # literal, not a comment\r\n"
            "literal_strip: |-\r\n"
            "  first\r\n"
            "  second\r\n\r\n"
            "folded: >\r\n"
            "  first\r\n"
            "  second\r\n\r\n"
            "  another paragraph\r\n"
            "    more indented\r\n"
            "  ordinary line\r\n"
            "folded_strip: >-\r\n"
            "  first\r\n"
            "  second\r\n"
            "...\r\n"
            "# Heading\r\n\r\nBody\r\n"
        )
        self.assertIsNone(parsed.parse_error)
        self.assertEqual(parsed.fields, {
            "title": "It's a # title",
            "tags": ("alpha", "with, comma", "with # sign"),
            "quoted": "first\nsecond 记",
            "enabled": True,
            "updated_at": "2026-12-22",
            "url": "https://example.invalid/page#anchor",
            "sources": ("source 1", "source 2"),
            "plain_list": ("one", "two"),
            "literal": "first\n# literal, not a comment\n",
            "literal_strip": "first\nsecond",
            "folded": "first second\nanother paragraph\n  more indented\nordinary line\n",
            "folded_strip": "first second",
        })
        self.assertEqual(parsed.body, "# Heading\r\n\r\nBody\r\n")
        body = "# No metadata\n\n---\nstatus: verified\n---\n"
        self.assertEqual(parse_frontmatter(body).body, body)
        self.assertFalse(parse_frontmatter(body).fields)

    def test_unsupported_or_damaged_yaml_produces_diagnostics(self):
        examples = (
            "title: &anchor text",
            "title: *anchor",
            "title: !Custom text",
            "title: { nested: mapping }",
            "title:\n  nested: mapping",
            "title: plain: mapping",
            "title: 'unterminated",
            'title: "unterminated',
            'title: "unknown \\q"',
            'title: "closed" trailing',
            "title: one\ntitle: duplicate",
            "  title: unexpected indentation",
            "tags:\n  - first\n - misaligned",
            "tags:\n  - child: mapping",
            "tags: [first, [nested]]",
            "tags: [first, , second]",
            "tags: [first",
            "summary: |2\n  unsupported indentation indicator",
            "summary: |\n    initial indentation\n  too little indentation",
            "summary: |-\n    \n  leading blank line is over-indented",
        )
        for example in examples:
            with self.subTest(example=example):
                parsed = parse_frontmatter(f"---\n{example}\n---\nBody text.")
                self.assertTrue(parsed.parse_error)
                self.assertFalse(parsed.fields)
                self.assertEqual(parsed.body, "Body text.")
        unclosed = "---\ntitle: no closing delimiter"
        parsed = parse_frontmatter(unclosed)
        self.assertTrue(parsed.parse_error)
        self.assertEqual(parsed.body, unclosed)

    def test_typed_invalid_fields_are_distinct_from_missing(self):
        parsed = parse_frontmatter(
            "---\nstatus: []\ntitle: false\ntags: one\nupdated_at: 2026-02-30\n---\n"
        )
        note = classify_note("40-concepts/fallback.md", parsed, mtime_ns=0)
        self.assertEqual(note.effective_status, "invalid")
        self.assertEqual(note.raw_status, ())
        self.assertIsNone(note.parse_error)
        self.assertEqual(note.title, "fallback")
        self.assertEqual(note.tags, ())
        self.assertEqual(note.updated_at, "1970-01-01")
        self.assertEqual(set(note.invalid_fields), {"status", "title", "tags", "updated_at"})
        self.assertEqual(set(note.missing_fields), {"id", "type", "summary"})

    def test_null_status_tokens_are_invalid_and_empty_status_is_unmarked(self):
        for token in ("null", "~"):
            with self.subTest(token=token):
                parsed = parse_frontmatter(f"---\nstatus: {token} # a literal token\n---\n")
                note = classify_note("10-research/example.md", parsed, mtime_ns=0)
                self.assertEqual(note.raw_status, token)
                self.assertEqual(note.effective_status, "invalid")
                self.assertFalse(note.default_visible)
                self.assertIn("INVALID_STATUS", note.anomalies)
                self.assertNotIn("status", note.missing_fields)
        for status in ("status:", "status: # blank", 'status: ""', ""):
            with self.subTest(status=status):
                parsed = parse_frontmatter(f"---\n{status}\n---\n")
                note = classify_note("10-research/example.md", parsed, mtime_ns=0)
                self.assertEqual(note.effective_status, "unmarked_formal")
                self.assertTrue(note.default_visible)
                self.assertIn("status", note.missing_fields)

    def test_frontmatter_accepts_cr_lf_and_crlf_with_original_body(self):
        for newline in ("\r", "\n", "\r\n"):
            with self.subTest(newline=newline):
                body = newline.join(("# Heading", "", "Body", ""))
                text = newline.join(("---", "status: deprecated", "...", "")) + body
                parsed = parse_frontmatter(text)
                note = classify_note("10-research/example.md", parsed, mtime_ns=0)
                self.assertIsNone(parsed.parse_error)
                self.assertEqual(note.effective_status, "deprecated")
                self.assertFalse(note.default_visible)
                self.assertEqual(note.body_text, body)

    def test_relationship_diagnostics_recompute_after_target_changes(self):
        with_id = parse_frontmatter("---\nid: duplicate\nstatus: verified\n---\n")
        first = classify_note("10-research/first.md", with_id, mtime_ns=0)
        copy = classify_note("10-research/copy.md", with_id, mtime_ns=0)
        replacement = classify_note(
            "20-decisions/replacement.md",
            parse_frontmatter("---\nsupersedes: duplicate\n---\n"),
            mtime_ns=0,
        )
        checked = inspect_relationships((first, copy, replacement))
        self.assertEqual(inspect_relationships(checked), checked)
        recomputed, newer = inspect_relationships((checked[0], checked[2]))
        self.assertFalse(recomputed.has_duplicate_id)
        self.assertEqual(recomputed.anomalies, ())
        self.assertEqual(newer.anomalies, ("SUPERSEDES_TARGET_STILL_ACTIVE",))


class VaultTests(unittest.TestCase):
    def setUp(self):
        workspace = isolated_workspace()
        self.workspace = workspace.__enter__()
        self.addCleanup(workspace.__exit__, None, None, None)
        init = self.workspace.init()
        self.assertEqual(init.returncode, 0, init.stderr)
        environment = patch.dict(os.environ, self.workspace.env, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def note(self, relative, fields="", body="Body paragraph.\n"):
        path = self.workspace.vault / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((f"---\n{fields}\n---\n{body}" if fields else body).encode("utf-8"))
        return path

    def test_obsidian_1_11_5_gui_sample_is_read_without_changing_saved_bytes(self):
        fixture = Path(__file__).with_name("fixtures") / "obsidian-1.11.5-complex-frontmatter.md"
        raw = fixture.read_bytes()
        expected_sha = "a0073278b70911cf939d95e32f054a9d6c2b8351ecd8802088d5c4be28eb2eb5"
        self.assertEqual(sha256(raw).hexdigest(), expected_sha)
        target = self.workspace.vault / "10-research" / fixture.name
        target.write_bytes(raw)
        roots = (fixture, self.workspace.vault, *self.workspace.external_paths)
        before = snapshot_paths(*roots)

        parsed = parse_frontmatter(target.read_bytes().decode("utf-8"))
        self.assertIsNone(parsed.parse_error)
        self.assertEqual(parsed.fields, {
            "id": "at07-obsidian-yaml",
            "title": "Complex # YAML",
            "type": "research",
            "status": "verified",
            "updated_at": "2026-12-22",
            "tags": ("a", "b", "c, d"),
            "enabled": True,
            "disabled": False,
            "plain": "literal scalar",
            "double_quoted": "Preserve # inside quotes",
            "sources": ("alpha", "beta, gamma"),
            "summary": "First line.\nSecond line.",
            "literal_keep_default": "Literal first.\nLiteral second.\n",
            "folded_keep_default": "Folded first. Folded second.\n",
            "folded_strip": "Strip first. Strip second.",
        })
        entry, = scan_vault().notes
        self.assertEqual(entry.content_sha256, expected_sha)
        self.assertEqual(entry.note.body_text, parsed.body)
        self.assertEqual(entry.note.anomalies, ())
        state_before = snapshot_paths(self.workspace.state)
        self.assertEqual(diagnose_vault()["notes"], [])
        self.assertEqual(diagnose_index(), {"status": "missing"})
        self.assertEqual(snapshot_paths(self.workspace.state), state_before)
        visible, = kb_map()["types"]["research"]["recent"]
        self.assertEqual((visible["target"], visible["title"]), ("at07-obsidian-yaml", "Complex # YAML"))
        self.assertEqual(sha256(target.read_bytes()).hexdigest(), expected_sha)
        self.assertEqual(snapshot_paths(*roots), before)

    def test_state_matrix_and_map_visibility(self):
        cases = (
            ("_templates/extra.md", "status: verified", "ignored"),
            ("outside/note.md", "status: verified", "ignored"),
            ("root.md", "status: verified", "ignored"),
            ("00-inbox/claimed.md", "id: claimed\nstatus: verified\ntype: research\nupdated_at: 2026-12-23", "draft"),
            ("00-inbox/broken.md", "status: [broken", "draft"),
            ("10-research/broken.md", "status: [broken", "invalid"),
            ("10-research/scoped.md", "scope: project:alpha\nstatus: verified", "invalid"),
            ("10-research/unmarked.md", "id: unmarked\ntype: decision\nupdated_at: 2026-12-22", "unmarked_formal"),
            ("10-research/bad-status.md", "status: future", "invalid"),
            ("20-decisions/formal-draft.md", "status: draft", "draft"),
            ("30-playbooks/retired.md", "status: deprecated", "deprecated"),
            ("40-concepts/nested/verified.md", "status: verified", "verified"),
            ("10-research/older.md", 'status: verified\nid: old\nupdated_at: 2026-01-01', "verified"),
            ("20-decisions/status-blank.md", 'status: ""', "unmarked_formal"),
        )
        for relative, fields, _ in cases:
            path = self.note(relative, fields, "# Heading\n\n" + "句" * 205 + "\n\nLater paragraph.")
            os.utime(path, (86400, 86400))
        self.note("40-concepts/unencoded.md").write_bytes(b"---\ntitle: \xff\n---\n")
        draft_db = self.workspace.state / "draft_state.sqlite"
        draft_db.write_bytes(b"prior snapshot")
        roots = (self.workspace.vault, draft_db, *self.workspace.external_paths)
        before = snapshot_paths(*roots)
        scan = {entry.note.rel_path: entry for entry in scan_vault().notes}
        default_map = kb_map(max_recent_per_type=1)
        full_map = kb_map(include_drafts=True, max_recent_per_type=1)
        state_before = snapshot_paths(self.workspace.state)
        health = diagnose_vault()
        self.assertEqual(diagnose_index()["status"], "ready")
        self.assertEqual(snapshot_paths(self.workspace.state), state_before)
        self.assertEqual(snapshot_paths(*roots), before)

        for relative, fields, status in cases:
            with self.subTest(relative=relative):
                if status == "ignored":
                    self.assertNotIn(relative, scan)
                    self.assertEqual(classify_note(relative, parse_frontmatter(f"---\n{fields}\n---\n"), mtime_ns=0).effective_status, "ignored")
                else:
                    entry = scan[relative]
                    self.assertEqual(entry.note.effective_status, status)
                    self.assertEqual(entry.note.default_visible, status in ("verified", "unmarked_formal"))
                    self.assertEqual(entry.size, (self.workspace.vault / relative).stat().st_size)

        unmarked = scan["10-research/unmarked.md"].note
        self.assertEqual(unmarked.title, "unmarked")
        self.assertEqual(unmarked.summary, "句" * 200)
        self.assertEqual(unmarked.doc_type, "research")
        self.assertEqual(unmarked.raw_type, "decision")
        self.assertIn("TYPE_DIR_MISMATCH", unmarked.anomalies)
        self.assertIn("status", unmarked.missing_fields)
        self.assertEqual(scan["40-concepts/nested/verified.md"].note.updated_at, "1970-01-02")
        self.assertEqual(scan["10-research/broken.md"].note.missing_fields, ())
        self.assertIn("invalid UTF-8", scan["40-concepts/unencoded.md"].note.parse_error)

        self.assertEqual(set(default_map["types"]), {"research", "decision", "playbook", "concept", "kit", "case"})
        self.assertNotIn("untyped_drafts", default_map)
        research = default_map["types"]["research"]
        self.assertEqual(research["verified_count"], 1)
        self.assertEqual(research["unmarked_formal_count"], 1)
        item, = research["recent"]
        self.assertEqual((item["target_kind"], item["target"], item["status_label"]), ("id", "unmarked", "状态未填写"))
        self.assertNotIn("summary", item)
        concept, = default_map["types"]["concept"]["recent"]
        self.assertEqual((concept["target_kind"], concept["target"]), ("path", "40-concepts/nested/verified.md"))
        self.assertEqual(default_map["invalid_count"], 4)
        self.assertEqual(full_map["types"]["research"]["draft_count"], 1)
        claimed, = full_map["types"]["research"]["recent"]
        self.assertEqual((claimed["target"], claimed["status_label"]), ("claimed", "草稿-未审核"))
        self.assertEqual(full_map["untyped_drafts"], {"count": 1, "recent": []})
        broken = kb_read(target="00-inbox/broken.md", target_kind="path", allow_draft=True)
        self.assertEqual(broken["target"], "00-inbox/broken.md")
        self.assertIsNone(broken["invocation_mode"])
        self.assertEqual(broken["labels"], ["草稿-未审核", "格式错误"])
        self.assertEqual(broken["anomalies"], ["YAML_PARSE_ERROR"])
        self.assertTrue(broken["parse_error"])
        self.assertEqual(health["invalid_count"], default_map["invalid_count"])
        self.assertEqual(health["anomaly_counts"]["YAML_PARSE_ERROR"], 3)
        self.assertEqual(health["anomaly_counts"]["LEGACY_PROJECT_SCOPE"], 1)
        self.assertEqual(health["anomaly_counts"]["INVALID_STATUS"], 1)
        self.assertEqual(health["missing_directories"], [])

    def test_duplicate_ids_and_supersedes_are_diagnosed_without_writes(self):
        cases = (
            ("missing", "absent", "verified"),
            ("self", "self", "verified"),
            ("cycle-1", "cycle-2", "deprecated"),
            ("cycle-2", "cycle-3", "deprecated"),
            ("cycle-3", "cycle-1", "deprecated"),
            ("leads-to-cycle", "cycle-1", "verified"),
            ("old-active", "", "verified"),
            ("old-unmarked", "", ""),
            ("old-retired", "", "deprecated"),
            ("half-1", "old-active", "verified"),
            ("half-2", "old-unmarked", "verified"),
            ("done", "old-retired", "verified"),
            ("ambiguous", "duplicate", "verified"),
        )
        for doc_id, supersedes, status in cases:
            self.note(f"20-decisions/{doc_id}.md", f"id: {doc_id}\nsupersedes: {supersedes}\nstatus: {status}")
        self.note("10-research/first.md", "id: duplicate\nstatus: verified")
        self.note("40-concepts/second.md", "id: duplicate\nstatus: verified")
        before = snapshot_paths(self.workspace.vault, self.workspace.state)
        health = diagnose_vault()
        self.assertEqual(before, snapshot_paths(self.workspace.vault, self.workspace.state))
        before_vault = snapshot_paths(self.workspace.vault)
        by_path = {item["rel_path"]: item["anomalies"] for item in health["notes"]}
        for doc_id, anomaly in (
            ("missing", "SUPERSEDES_MISSING"), ("self", "SUPERSEDES_SELF"),
            ("cycle-1", "SUPERSEDES_CYCLE"), ("cycle-2", "SUPERSEDES_CYCLE"),
            ("cycle-3", "SUPERSEDES_CYCLE"), ("half-1", "SUPERSEDES_TARGET_STILL_ACTIVE"),
            ("half-2", "SUPERSEDES_TARGET_STILL_ACTIVE"), ("ambiguous", "SUPERSEDES_AMBIGUOUS"),
        ):
            self.assertIn(anomaly, by_path[f"20-decisions/{doc_id}.md"])
        for doc_id in ("done", "leads-to-cycle"):
            self.assertEqual(by_path[f"20-decisions/{doc_id}.md"], [])
        for relative in ("10-research/first.md", "40-concepts/second.md"):
            self.assertEqual(by_path[relative], ["DUPLICATE_ID"])
        self.assertEqual(health["duplicate_id_count"], 2)
        self.assertEqual(health["anomaly_counts"]["SUPERSEDES_CYCLE"], 3)
        result = kb_map()
        self.assertEqual(result["duplicate_id_count"], 2)
        duplicate, = result["types"]["research"]["recent"]
        self.assertEqual((duplicate["target_kind"], duplicate["target"]), ("path", "10-research/first.md"))
        self.assertEqual(before_vault, snapshot_paths(self.workspace.vault))

    def test_unavailable_vault_and_missing_knowledge_directory(self):
        (self.workspace.vault / "10-research/.gitkeep").unlink()
        (self.workspace.vault / "10-research").rmdir()
        self.assertEqual(diagnose_vault()["missing_directories"], ["10-research"])
        self.workspace.vault.rename(self.workspace.root / "moved-vault")
        before = snapshot_paths(self.workspace.state)
        with self.assertRaises(MemKBError) as context:
            diagnose_vault()
        self.assertEqual(context.exception.code, "VAULT_UNAVAILABLE")
        self.assertEqual(before, snapshot_paths(self.workspace.state))

    def test_unreadable_note_returns_an_explicit_error(self):
        note = self.note("10-research/private.md", "status: verified")
        kb_map()
        before = snapshot_paths(self.workspace.state, self.workspace.vault)
        original_open = os.open

        def restricted_open(path, *args, **kwargs):
            if path == note.name:
                raise PermissionError("fixture denied permission")
            return original_open(path, *args, **kwargs)

        with patch("memkb.kb_store.os.open", side_effect=restricted_open):
            with self.assertRaises(MemKBError) as context:
                kb_map()
        self.assertEqual(context.exception.code, "VAULT_UNAVAILABLE")
        self.assertEqual(before, snapshot_paths(self.workspace.state, self.workspace.vault))

    def test_internal_links_keep_canonical_status_without_false_duplicate_ids(self):
        inbox = self.note("00-inbox/claimed.md", "id: claimed\nstatus: verified\ntype: research")
        formal = self.note("10-research/verified.md", "id: verified\nstatus: verified")
        template = self.note("_templates/ignored.md", "id: ignored\nstatus: verified")
        for relative, target in (
            ("10-research/claimed-link.md", inbox),
            ("20-decisions/verified-link.md", formal),
            ("30-playbooks/template-link.md", template),
            ("40-concepts/inbox-link", inbox.parent),
        ):
            (self.workspace.vault / relative).symlink_to(target)

        paths = resolve_runtime_paths()
        snapshot = scan_vault(paths)
        self.assertEqual([entry.note.rel_path for entry in snapshot.notes], [
            "00-inbox/claimed.md", "10-research/verified.md",
        ])
        default = kb_map(paths=paths)
        self.assertEqual(default["duplicate_id_count"], 0)
        visible, = default["types"]["research"]["recent"]
        self.assertEqual(visible["target"], "verified")
        self.assertEqual(diagnose_vault(paths)["duplicate_id_count"], 0)

        for relative in ("10-research/claimed-link.md", "40-concepts/inbox-link/claimed.md"):
            with self.subTest(relative=relative):
                note = read_note(paths, relative).note
                self.assertEqual(note.rel_path, "00-inbox/claimed.md")
                self.assertEqual(note.effective_status, "draft")
                self.assertFalse(note.default_visible)
        with self.assertRaises(MemKBError) as context:
            read_note(paths, "30-playbooks/template-link.md")
        self.assertEqual(context.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(context.exception.details["effective_status"], "ignored")
        ignored = classify_note(context.exception.details["rel_path"], parse_frontmatter(template.read_text()), mtime_ns=0)
        self.assertEqual(ignored.rel_path, "_templates/ignored.md")
        self.assertEqual(ignored.effective_status, "ignored")
        self.assertFalse(ignored.default_visible)

    def test_vault_root_case_alias_uses_physical_relative_path(self):
        path = self.note("00-inbox/draft.md", "id: draft\nstatus: verified")
        root = self.workspace.vault
        alias_root = root.with_name(root.name.swapcase())
        alias = root / "10-research/case-link.md"
        alias.symlink_to(alias_root / path.relative_to(root))
        paths = resolve_runtime_paths()
        if alias_root.exists() and alias_root.samefile(root):
            entry, = scan_vault(paths).notes
            linked = read_note(paths, "10-research/case-link.md")
            self.assertEqual(linked, entry)
            self.assertEqual(linked.note.rel_path, "00-inbox/draft.md")
            self.assertEqual(linked.note.effective_status, "draft")
        else:
            with self.assertRaises(MemKBError) as context:
                read_note(paths, "10-research/case-link.md")
            self.assertEqual(context.exception.code, "PATH_BOUNDARY_VIOLATION")

    def test_symlink_escape_rejected_for_root_nested_directory_and_note(self):
        external = self.workspace.root / "outside"
        external.mkdir()
        (external / "outside.md").write_text("Outside note", encoding="utf-8")
        kb_map()
        for relative, target in (
            ("10-research/leak.md", external / "outside.md"),
            ("10-research/linked-dir", external),
            ("10-research", external),
        ):
            with self.subTest(relative=relative):
                link = self.workspace.vault / relative
                if link.is_dir():
                    (link / ".gitkeep").unlink()
                    link.rmdir()
                link.symlink_to(target)
                roots = (external, self.workspace.vault, self.workspace.state)
                before = snapshot_paths(*roots)
                for check in (kb_map, diagnose_vault):
                    with self.assertRaises(MemKBError) as context:
                        check()
                    self.assertEqual(context.exception.code, "PATH_BOUNDARY_VIOLATION")
                self.assertEqual(before, snapshot_paths(*roots))
                link.unlink()

    def test_limits_require_integer_values_in_range(self):
        for limit in (False, 0, -1, 21, 1.25, "1"):
            with self.subTest(limit=limit), self.assertRaises(MemKBError) as context:
                kb_map(max_recent_per_type=limit)
            self.assertEqual(context.exception.code, "INVALID_ARGUMENT")
        with self.assertRaises(MemKBError) as context:
            kb_map(include_drafts="false")
        self.assertEqual(context.exception.code, "INVALID_ARGUMENT")

    def assert_kb_error(self, code, action, **arguments):
        with self.assertRaises(MemKBError) as context:
            action(**arguments)
        self.assertEqual(code, context.exception.code, str(context.exception))
        return context.exception.details

    def indexed_rows(self):
        return db.read_snapshot(
            self.workspace.state, INDEX_DATABASE,
            (("SELECT * FROM kb_docs ORDER BY rel_path", ()), ("SELECT * FROM kb_fts ORDER BY rel_path", ())),
        )

    def test_at_11_literal_mixed_terms_field_ranking_and_filters(self):
        self.note("10-research/one.md", "title: SQLite 记忆\ntags: [tagA, tagB]", "标识 one")
        self.note("10-research/two.md", "title: Tags\ntags: [SQLite, 记忆]\nupdated_at: 2026-12-24")
        self.note("20-decisions/three.md", "summary: SQLite 记忆\nupdated_at: 2026-12-25")
        self.note("30-playbooks/four.md", "summary: Long\nupdated_at: 2026-12-26", "SQLite 记忆")
        self.note("10-research/five.md", "title: SQLite")
        self.note("10-research/six.md", "title: 记忆")
        self.note("40-concepts/characters.md", "summary: symbols", 'code_"[ and 100% \\path')
        self.note("40-concepts/other.md", "summary: more", "another note")
        self.note("10-research/draft.md", "status: draft\ntitle: SQLite 记忆")
        self.note("10-research/deprecated.md", "status: deprecated\ntitle: SQLite 记忆")
        self.note("10-research/invalid.md", "scope: project:private\ntitle: SQLite 记忆")
        self.note("00-inbox/typed.md", "type: research\ntitle: SQLite 记忆")

        def targets(query, **filters):
            return [row["target"] for row in kb_search(query=query, **filters)["results"]]

        self.assertEqual(
            ["10-research/one.md", "10-research/two.md", "20-decisions/three.md", "30-playbooks/four.md"],
            targets("SQLite 记忆"),
        )
        self.assertEqual(["10-research/one.md"], targets("QLit 记", tags=["tagA", "tagB"], doc_type="research"))
        self.assertEqual(["10-research/one.md"], targets("识"))
        self.assertEqual([], targets("SQLite", tags=["tag"]))
        self.assertEqual(["10-research/one.md"], targets("SQLite 记忆", limit=1))
        for literal in ('%', '_', '[', '"', '\\', 'e_"[', '100%', '标识'):
            with self.subTest(literal=literal):
                expected = "10-research/one.md" if literal == "标识" else "40-concepts/characters.md"
                self.assertEqual([expected], targets(literal))
        expanded = targets("SQLite 记忆", include_drafts=True, include_deprecated=True)
        self.assertIn("00-inbox/typed.md", expanded)
        self.assertIn("10-research/draft.md", expanded)
        self.assertIn("10-research/deprecated.md", expanded)
        self.assertNotIn("10-research/invalid.md", expanded)

        for params in (
            {"query": "\0bad"}, {"query": ""}, {"query": []}, {"query": "x", "limit": True},
            {"query": "x", "doc_type": "other"}, {"query": "x", "tags": "tag"},
            {"query": "x", "tags": [1]}, {"query": "x", "include_deprecated": "false"},
        ):
            with self.subTest(params=params):
                self.assert_kb_error("INVALID_ARGUMENT", kb_search, **params)

    def test_at_12_same_length_and_timestamp_change_and_delete(self):
        note = self.note("10-research/change.md", "id: changing", "alpha scent")
        self.note("00-inbox/retained.md", "id: retained")
        self.assertEqual(1, len(kb_search(query="alpha")["results"]))
        previous, previous_fts = self.indexed_rows()
        original = note.stat()
        note.write_bytes(note.read_bytes().replace(b"alpha", b"bravo"))
        os.utime(note, ns=(original.st_atime_ns, original.st_mtime_ns))
        self.assertEqual(original.st_size, note.stat().st_size)
        self.assertEqual([], kb_search(query="alpha")["results"])
        changed, = kb_search(query="bravo")["results"]
        self.assertEqual(changed["target"], "changing")
        docs, fts = self.indexed_rows()
        self.assertNotEqual(previous[1]["content_sha256"], docs[1]["content_sha256"])
        self.assertNotEqual(previous_fts[1], fts[1])
        self.assertEqual(previous[0], docs[0])
        note.unlink()
        self.assertEqual([], kb_search(query="bravo")["results"])
        docs, fts = self.indexed_rows()
        self.assertEqual([previous[0]], docs)
        self.assertEqual([previous_fts[0]], fts)

    def test_at_12_partial_enumeration_and_missing_vault_preserve_both_tables(self):
        self.note("00-inbox/draft.md", "id: prior-draft")
        self.note("10-research/formal.md", "id: prior-formal")
        kb_map()
        before = self.indexed_rows()
        before_state = snapshot_paths(self.workspace.state)
        self.note("00-inbox/draft.md", "id: new-draft")
        research = self.workspace.vault / "10-research"
        scandir = os.scandir

        @contextmanager
        def fail_during_iteration(descriptor):
            with scandir(descriptor) as entries:
                if not os.path.samestat(os.fstat(descriptor), research.stat()):
                    yield entries
                    return

                def incomplete_entries():
                    yield next(entries)
                    raise FileNotFoundError("fixture directory disappeared during enumeration")

                yield incomplete_entries()

        with patch("memkb.kb_store.os.scandir", fail_during_iteration):
            self.assert_kb_error("VAULT_UNAVAILABLE", kb_map)
            self.assert_kb_error("VAULT_UNAVAILABLE", reindex)
        self.assertEqual(before, self.indexed_rows())
        self.assertEqual(before_state, snapshot_paths(self.workspace.state))
        self.workspace.vault.rename(self.workspace.root / "offline")
        self.assert_kb_error("VAULT_UNAVAILABLE", kb_search, query="formal")
        self.assertEqual(before, self.indexed_rows())

    def test_at_12_concurrent_scans_commit_in_order(self):
        self.note("10-research/change.md", "id: changing", "oldtext")
        scanned = Event()
        competing = Event()
        new_scanning = Event()
        release = Event()
        real_scan = scan_vault

        def pause_old_scan(paths):
            if scanned.is_set():
                new_scanning.set()
            snapshot = real_scan(paths)
            if snapshot.notes[0].note.body_text == "oldtext":
                scanned.set()
                if not release.wait(5):
                    raise AssertionError("Old scan was not released")
            return snapshot

        @contextmanager
        def watch_competitor(paths):
            if scanned.is_set():
                competing.set()
            with real_lock(paths):
                yield

        real_lock = kb_store._sync_lock
        with patch("memkb.kb_store.scan_vault", pause_old_scan), patch("memkb.kb_store._sync_lock", watch_competitor):
            with ThreadPoolExecutor(max_workers=2) as pool:
                old_search = pool.submit(kb_search, query="oldtext")
                try:
                    self.assertTrue(scanned.wait(5))
                    self.note("10-research/change.md", "id: changing", "newtext")
                    new_search = pool.submit(kb_search, query="newtext")
                    self.assertTrue(competing.wait(5))
                    self.assertFalse(new_scanning.wait(0.1), "Competing scan must wait for the old commit")
                finally:
                    release.set()
                self.assertEqual(1, len(old_search.result(timeout=5)["results"]))
                self.assertEqual(1, len(new_search.result(timeout=5)["results"]))
        docs, fts = self.indexed_rows()
        self.assertEqual("newtext", docs[0]["body_text"])
        self.assertEqual("newtext", fts[0]["body_text"])

    def test_at_12_read_current_markdown_and_named_sections(self):
        path = self.note("10-research/unmarked.md", "", "# Initial\nInitial")
        match, = kb_search(query="initial")["results"]
        self.assertEqual(("path", "状态未填写"), (match["target_kind"], match["status_label"]))
        self.assertEqual("# Initial\nInitial", kb_read(target=match["target"], target_kind="path")["body_md"])

        original = (
            "# Repeated ###\r\nfirst\r\n```md\r\n# Fake\r\n```\r\n"
            "<!--\r\n# Hidden\r\n-->\r\n"
            "## Nested\r\nnested\r\n\r\n"
            "Repeated\r\n========\r\nsecond\r\n"
            "# Other\r\nthird\r\n\r\n"
            "*Emphasized*\r\n------------\r\nemphasis section\r\n"
        )
        path.write_bytes(original.encode("utf-8"))
        arguments = {"target": match["target"], "target_kind": "path"}
        self.assertEqual(original, kb_read(**arguments)["body_md"])
        actual = kb_read(**arguments, section="Repeated")["sections"]
        self.assertEqual([
            "# Repeated ###\r\nfirst\r\n```md\r\n# Fake\r\n```\r\n"
            "<!--\r\n# Hidden\r\n-->\r\n## Nested\r\nnested\r\n\r\n",
            "Repeated\r\n========\r\nsecond\r\n",
        ], actual)
        emphasized = kb_read(**arguments, section="*Emphasized*")
        self.assertEqual(["*Emphasized*\r\n------------\r\nemphasis section\r\n"], emphasized["sections"])
        for absent in ("Fake", "Hidden"):
            missing = self.assert_kb_error("INVALID_ARGUMENT", kb_read, **arguments, section=absent)
            self.assertEqual(
                ["Repeated", "Nested", "Repeated", "Other", "*Emphasized*"],
                missing["available_headings"],
            )
        path.rename(path.with_name("moved.md"))
        self.assert_kb_error("PATH_NOT_FOUND_RESCAN", kb_read, **arguments)
        self.assert_kb_error("PATH_BOUNDARY_VIOLATION", kb_read, target="../other.md", target_kind="path")

    def test_at_12_identity_and_visibility_are_rechecked_after_lookup(self):
        original = "id: keep\nstatus: verified"
        self.note("10-research/identity.md", original, "Original.")
        self.note("20-decisions/replacement.md", "id: successor\nstatus: verified\nsupersedes: keep")
        for changed in ("id: other\nstatus: verified", "status: verified"):
            self.note("10-research/identity.md", original, "Original.")

            def swap_before_read(paths, rel_path, *, vault_fd=None):
                if vault_fd is None:
                    old = self.workspace.vault / rel_path
                    replacement = self.note("swap.md", changed, "Replacement body must not escape.")
                    replacement.replace(old)
                return read_note(paths, rel_path, vault_fd=vault_fd)

            with patch("memkb.kb_store.read_note", swap_before_read):
                details = self.assert_kb_error("PATH_NOT_FOUND_RESCAN", kb_read, target="keep")
            self.assertNotIn("Replacement", str(details))

        self.note("10-research/identity.md", original, "Original.")

        def deprecate_before_read(paths, rel_path, *, vault_fd=None):
            if vault_fd is None:
                self.note(rel_path, "id: keep\nstatus: deprecated", "Retired.")
            return read_note(paths, rel_path, vault_fd=vault_fd)

        with patch("memkb.kb_store.read_note", deprecate_before_read):
            details = self.assert_kb_error("INVALID_ARGUMENT", kb_read, target="keep")
        self.assertEqual("successor", details["superseded_by"]["target"])
        retired = kb_read(target="keep", allow_deprecated=True)
        self.assertEqual(("Retired.", "successor"), (retired["body_md"], retired["superseded_by"]["target"]))

        self.note("30-playbooks/duplicate.md", "id: keep\nstatus: draft")
        self.note("40-concepts/duplicate.md", "id: keep\nstatus: verified")
        details = self.assert_kb_error("DUPLICATE_NOTE_ID", kb_read, target="keep")
        self.assertEqual([
            "10-research/identity.md", "30-playbooks/duplicate.md", "40-concepts/duplicate.md",
        ], details["paths"])
        self.assert_kb_error("INVALID_ARGUMENT", kb_read, target="30-playbooks/duplicate.md", target_kind="path")
        self.assertEqual(
            "草稿-未审核",
            kb_read(target="30-playbooks/duplicate.md", target_kind="path", allow_draft=True)["status_label"],
        )

    def test_explicit_rebuild_recovers_bound_and_damaged_indexes_without_touching_other_state(self):
        self.note("10-research/reliable.md", "", "reliable")
        workspace = self.workspace
        cache = workspace.state / INDEX_DATABASE
        for name in ("preferences.sqlite", "draft_state.sqlite"):
            (workspace.state / name).write_bytes(name.encode())
        roots = (workspace.vault, workspace.state / "config.json", workspace.state / "preferences.sqlite",
                 workspace.state / "draft_state.sqlite", *workspace.external_paths)
        immutable = snapshot_paths(*roots)

        initial, = kb_search(query="reliable")["results"]
        with closing(sqlite3.connect(cache)) as connection:
            connection.execute("UPDATE index_meta SET value='no-match' WHERE key='vault_id'")
            connection.commit()
        for damage, expected in ((None, "CONFIG_CONFLICT"), (b"not a database", "KB_DEGRADED")):
            if damage:
                cache.write_bytes(damage)
            before = snapshot_paths(workspace.state)
            self.assertEqual(expected, diagnose_index()["code"])
            self.assertEqual(before, snapshot_paths(workspace.state))
            self.assert_kb_error(expected, kb_search, query="reliable")
            self.assertEqual(before, snapshot_paths(workspace.state))
            self.assertEqual({"note_count": 1}, reindex())
            self.assertEqual([initial], kb_search(query="reliable")["results"])
            self.assertEqual("ready", diagnose_index()["status"])
            self.assertEqual(immutable, snapshot_paths(*roots))

    def test_logically_damaged_index_requires_explicit_rebuild(self):
        self.note("10-research/reliable.md", "id: reliable", "Find this note.")
        initial = kb_search(query="Find")["results"]
        cache = self.workspace.state / INDEX_DATABASE
        with closing(sqlite3.connect(cache)) as connection:
            connection.execute("DELETE FROM kb_fts WHERE rel_path='10-research/reliable.md'")
            connection.commit()
        damaged = self.indexed_rows()
        before = snapshot_paths(cache, self.workspace.vault)
        self.assertEqual((1, 0), tuple(map(len, damaged)))
        self.assertEqual("KB_DEGRADED", diagnose_index()["code"])
        self.assert_kb_error("KB_DEGRADED", kb_search, query="Find")
        self.assert_kb_error("KB_DEGRADED", kb_map)
        self.assertEqual(damaged, self.indexed_rows())
        self.assertEqual(before, snapshot_paths(cache, self.workspace.vault))
        self.assertEqual({"note_count": 1}, reindex())
        self.assertEqual(initial, kb_search(query="Find")["results"])
        self.assertEqual("ready", diagnose_index()["status"])

    def test_at_12_unreadable_managed_subdirectory_preserves_both_tables(self):
        self.note("10-research/selected.md", "id: before")
        self.note("20-decisions/private.md", "id: hidden")
        kb_map()
        before = self.indexed_rows()
        before_state = snapshot_paths(self.workspace.state)
        self.note("10-research/selected.md", "id: changed")
        self.assertIn("20-decisions", os.listdir(self.workspace.vault))
        real_open = os.open

        def deny_directory(path, flags, *args, **kwargs):
            if path == "20-decisions" and kwargs.get("dir_fd") is not None:
                raise PermissionError("fixture cannot open a managed directory")
            return real_open(path, flags, *args, **kwargs)

        with patch("memkb.kb_store.os.open", deny_directory):
            self.assert_kb_error("VAULT_UNAVAILABLE", kb_search, query="selected")
            self.assert_kb_error("VAULT_UNAVAILABLE", reindex)
        self.assertEqual(before, self.indexed_rows())
        self.assertEqual(before_state, snapshot_paths(self.workspace.state))

    def test_at_12_changed_note_rechecks_new_duplicates_and_refuses_repeated_edits(self):
        rel_path = "10-research/changing.md"
        fields = "id: changing\nstatus: verified"
        self.note(rel_path, fields, "Original.")

        def edit_and_add_duplicate(paths, selected, *, vault_fd=None):
            if vault_fd is None:
                self.note(selected, fields, "Modified body.")
                self.note("40-concepts/duplicate.md", fields)
            return read_note(paths, selected, vault_fd=vault_fd)

        with patch("memkb.kb_store.read_note", edit_and_add_duplicate):
            details = self.assert_kb_error("DUPLICATE_NOTE_ID", kb_read, target="changing")
        self.assertEqual([rel_path, "40-concepts/duplicate.md"], details["paths"])
        (self.workspace.vault / "40-concepts/duplicate.md").unlink()

        reads = []

        def keep_editing(paths, selected, *, vault_fd=None):
            if vault_fd is None:
                reads.append(selected)
                self.note(selected, fields, f"Modified again, revision {len(reads)}.")
            return read_note(paths, selected, vault_fd=vault_fd)

        with patch("memkb.kb_store.read_note", keep_editing):
            self.assert_kb_error("VAULT_UNAVAILABLE", kb_read, target="changing")
        self.assertEqual([rel_path, rel_path], reads)

    def test_failed_index_replacement_preserves_committed_orphan_wal(self):
        note = self.note("10-research/stable.md", "id: stable\nsummary: Disk summary")
        workspace = self.workspace
        cache = workspace.state / INDEX_DATABASE
        kb_map()
        with_wal = """
import os
import sqlite3
import sys

connection = sqlite3.connect(sys.argv[1])
assert connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
connection.execute("PRAGMA wal_autocheckpoint=0")
connection.execute("UPDATE kb_docs SET summary='Committed in WAL'")
connection.execute("UPDATE kb_fts SET summary='Committed in WAL'")
connection.commit()
os._exit(0)
"""
        child = workspace.run([sys.executable, "-I", "-B", "-c", with_wal, str(cache)])
        self.assertEqual(0, child.returncode, child.stderr)
        wal = cache.with_name(cache.name + "-wal")
        self.assertGreater(wal.stat().st_size, 0)
        before = self.indexed_rows()
        self.assertEqual("Committed in WAL", before[0][0]["summary"])
        for name in ("preferences.sqlite", "draft_state.sqlite"):
            (workspace.state / name).write_bytes(name.encode())
        persistent = (note, workspace.state / "preferences.sqlite", workspace.state / "draft_state.sqlite")
        before_persistent = snapshot_paths(*persistent)

        replace = os.replace

        def fail_publication(source, destination, **kwargs):
            if destination == INDEX_DATABASE:
                raise OSError("fixture index publication failure")
            return replace(source, destination, **kwargs)

        with patch("memkb.kb_store.os.replace", fail_publication):
            self.assert_kb_error("KB_DEGRADED", reindex)
        self.assertEqual(before, self.indexed_rows())
        self.assertEqual(before_persistent, snapshot_paths(*persistent))
        self.assertEqual({"note_count": 1}, reindex())
        self.assertEqual("Disk summary", self.indexed_rows()[0][0]["summary"])
        self.assertEqual(before_persistent, snapshot_paths(*persistent))

    def test_date_order_compares_instants_and_uses_path_for_ties(self):
        self.note("10-research/retired.md", "id: retired\nstatus: deprecated", "Archived material.")
        dates = {
            "a": "2026-12-22T07:00:00+08:00",
            "b": "2026-12-21T18:00:00-06:00",
            "c": "2026-12-22T00:00:00Z",
            "z": "2026-12-22",
        }
        for nickname, date in dates.items():
            self.note(
                f"10-research/{nickname}.md",
                f"id: {nickname}\ntitle: Matching replacement\nsupersedes: retired\nupdated_at: {date}",
            )
        target_order = ["b", "c", "z", "a"]
        search = kb_search(query="replacement")["results"]
        self.assertEqual(target_order, [item["target"] for item in search])
        self.assertEqual([dates[target] for target in target_order], [item["updated_at"] for item in search])
        recent = kb_map()["types"]["research"]["recent"]
        self.assertEqual(target_order, [item["target"] for item in recent])
        old, = kb_search(query="Archived", include_deprecated=True)["results"]
        self.assertEqual("b", old["superseded_by"]["target"])
        self.assertEqual("b", kb_read(target="retired", allow_deprecated=True)["superseded_by"]["target"])

    def draft_args(self, request_id="draft-one", **changes):
        return {
            "request_id": request_id, "title": "并发草稿标题", "doc_type": "research",
            "summary": "Summary of the research",
            "body_md": (
                "## 调研问题\nVerify draft behavior.\n\n"
                "## 发现与证据\nOnly the complete draft appears.\n\n"
                "## 结论\nConfirmed.\n"
            ),
            "tags": ["SQLite", "记忆"], "source_note": "Based on a local experiment", **changes,
        }

    def draft_child(self, arguments, injection=""):
        script = """
import json
import os
import stat
import sys
sys.path.insert(0, sys.argv[1])
from memkb import kb_draft
""" + injection + """
print(json.dumps(kb_draft.kb_write_draft(**json.loads(sys.argv[2]))))
"""
        return self.workspace.run(
            [sys.executable, "-I", "-B", "-c", script, str(REPO), json.dumps(arguments)]
        )

    def draft_rows(self):
        rows, = db.read_snapshot(
            self.workspace.state, DRAFT_DATABASE,
            (("SELECT * FROM draft_idempotency ORDER BY request_id", ()),),
        )
        return rows

    def test_at_08_safe_draft_names_and_stable_ids(self):
        existing = self.note("40-concepts/other.md", "id: kb-20261222-111111")
        arguments = self.draft_args(
            title='../"标题" #, 🐈', summary="A: B\n---\n🔎", tags=['"quoted"', "comma, tag"],
            sources=["RFC 9110 — https://www.rfc-editor.org/rfc/rfc9110.html"], source_note=None,
        )
        uuids = [
            UUID("11111100-0000-4000-8000-000000000000"),
            UUID("22222200-0000-4000-8000-000000000000"),
        ]
        with patch.object(kb_draft, "_now", return_value="2026-12-22T12:00:00Z"), patch.object(
            kb_draft, "uuid4", side_effect=uuids
        ):
            first = kb_write_draft(**arguments)
        self.assertEqual("kb-20261222-222222", first["note_id"])
        path = self.workspace.vault / first["rel_path"]
        self.assertEqual(path, self.workspace.vault / "00-inbox/2026-12-22-标题.md")
        parsed = parse_frontmatter(path.read_text())
        self.assertIsNone(parsed.parse_error)
        self.assertEqual(arguments["title"], parsed.fields["title"])
        self.assertEqual(arguments["summary"], parsed.fields["summary"])
        self.assertEqual(tuple(arguments["tags"]), parsed.fields["tags"])
        self.assertEqual(tuple(arguments["sources"]), parsed.fields["sources"])
        self.assertEqual("draft", parsed.fields["status"])
        self.assertEqual(arguments["body_md"], parsed.body)
        self.assertTrue(first["saved"])
        self.assertTrue(first["indexed"])
        self.assertEqual([], kb_search(query="complete")["results"])
        draft, = kb_search(query="complete", include_drafts=True)["results"]
        self.assertEqual(first["note_id"], draft["target"])

        formal = path.rename(self.workspace.vault / "10-research/approved.md")
        formal.write_text(formal.read_text().replace('status: "draft"', 'status: "verified"'))
        before = snapshot_paths(existing, formal)
        with patch.object(kb_draft, "_now", return_value="2026-12-22T12:00:00Z"), patch.object(
            kb_draft, "uuid4", side_effect=[
                uuids[-1], UUID("33333300-0000-4000-8000-000000000000"),
            ]
        ):
            second = kb_write_draft(**dict(arguments, request_id="second"))
        self.assertNotEqual(first["note_id"], second["note_id"])
        self.assertEqual(first["rel_path"], second["rel_path"])
        self.assertEqual(first, kb_write_draft(**arguments))
        self.assertEqual(before, snapshot_paths(existing, formal))
        duplicate = self.note("10-research/copied.md", f"id: {first['note_id']}\nstatus: verified")
        details = self.assert_kb_error("DUPLICATE_NOTE_ID", kb_read, target=first["note_id"])
        self.assertEqual(["10-research/approved.md", "10-research/copied.md"], details["paths"])
        self.assertTrue(duplicate.exists())

    def test_draft_validation_rejects_missing_and_unredacted_values(self):
        before = snapshot_paths(self.workspace.state, self.workspace.vault, *self.workspace.external_paths)
        cases = (
            {"request_id": False}, {"title": " "}, {"title": "\ud800"}, {"doc_type": []},
            {"doc_type": "formal"}, {"summary": "\0"}, {"body_md": 4},
            {"tags": []}, {"tags": ["valid", False]}, {"tags": "tag"},
            {"source_note": None}, {"sources": "public"}, {"sources": [" "]},
            {"sources": ["https://public.example/?access_token=secret-value"]},
            {"sources": ["-----BEGIN OPENSSH PRIVATE KEY-----"]},
            {"sources": ["https://user:pass@public.example/manual"]},
            {"source_note": "A note from /Users/test/private.md"},
            {"source_note": "Copied from C:\\Users\\test\\private.md"},
            {"sources": ["[[/Users/sample/private/path]]"]},
            {"source_note": "See `~/sample/private/path`"},
            {"sources": ["file:///path/to/draft"]}, {"supersedes": 2},
        )
        for changes in cases:
            with self.subTest(changes=changes):
                self.assert_kb_error("INVALID_ARGUMENT", kb_write_draft, **dict(self.draft_args(), **changes))
        self.assertEqual(before, snapshot_paths(self.workspace.state, self.workspace.vault, *self.workspace.external_paths))
        receipt = kb_write_draft(**self.draft_args(source_note="Token: [redacted]"))
        self.assertTrue(receipt["saved"])

    def test_at_10_concurrent_processes_share_idempotency_and_suffix_collisions(self):
        arguments = [self.draft_args(f"request-{number}") for number in (1, 1, 2, 2, 3, 3)]
        external_before = snapshot_paths(*self.workspace.external_paths)
        with ThreadPoolExecutor(max_workers=len(arguments)) as pool:
            futures = [pool.submit(self.draft_child, arg) for arg in arguments]
            results = [future.result(timeout=30) for future in futures]
        for result in results:
            self.assertEqual(0, result.returncode, result.stderr)
        first, replay_first, second, replay_second, third, replay_third = [
            json.loads(result.stdout) for result in results
        ]
        self.assertEqual((first, second, third), (replay_first, replay_second, replay_third))
        self.assertEqual(3, len({entry["note_id"] for entry in (first, second, third)}))
        names = [Path(entry["rel_path"]).stem for entry in (first, second, third)]
        base = min(names, key=len)
        self.assertEqual({base, f"{base}-2", f"{base}-3"}, set(names))
        inbox = self.workspace.vault / "00-inbox"
        self.assertEqual(3, len(list(inbox.glob("*.md"))))
        self.assertEqual([], list(inbox.glob("*.tmp")))
        self.assertEqual(["WRITTEN"] * 3, [row["write_state"] for row in self.draft_rows()])
        self.assert_kb_error(
            "IDEMPOTENCY_CONFLICT", kb_write_draft, **dict(arguments[0], title="Changed title"),
        )
        self.assertEqual(external_before, snapshot_paths(*self.workspace.external_paths))

    def test_at_10_retries_after_crash_with_incomplete_temporary_file(self):
        arguments = self.draft_args()
        child = self.draft_child(arguments, """
def interrupt_fsync(descriptor):
    if stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.ftruncate(descriptor, 5)
        os._exit(61)
    raise AssertionError("Expected to interrupt writing the staging file")
os.fsync = interrupt_fsync
""")
        self.assertEqual(61, child.returncode, child.stderr)
        row, = self.draft_rows()
        self.assertEqual("PENDING_WRITE", row["write_state"])
        inbox = self.workspace.vault / "00-inbox"
        self.assertEqual([], list(inbox.glob("*.md")))
        temporary, = inbox.glob("*.tmp")
        self.assertEqual(5, temporary.stat().st_size)
        receipt = kb_write_draft(**arguments)
        self.assertEqual(row["note_id"], receipt["note_id"])
        self.assertEqual(row["initial_rel_path"], receipt["rel_path"])
        self.assertTrue(receipt["indexed"])
        self.assertFalse(temporary.exists())
        path, = inbox.glob("*.md")
        self.assertEqual(arguments["body_md"], parse_frontmatter(path.read_text()).body)

    def crash_draft_after_publish(self, arguments):
        child = self.draft_child(arguments, """
real_link = os.link
def crash_after_publish(*args, **kwargs):
    real_link(*args, **kwargs)
    os._exit(62)
os.link = crash_after_publish
""")
        self.assertEqual(62, child.returncode, child.stderr)
        row, = [row for row in self.draft_rows() if row["request_id"] == arguments["request_id"]]
        self.assertEqual("PENDING_WRITE", row["write_state"])
        return row

    def test_at_10_recovers_moved_draft_only_after_complete_scan(self):
        arguments = self.draft_args()
        row = self.crash_draft_after_publish(arguments)
        original = self.workspace.vault / row["initial_rel_path"]
        formal = original.rename(self.workspace.vault / "10-research/moved.md")
        # Obsidian can rewrite a note atomically as it changes Frontmatter and body.
        edited = formal.read_text().replace('status: "draft"', 'status: "verified"')
        edit = formal.with_name("edited.md")
        edit.write_text(edited.replace(arguments["body_md"], "Revised contents"))
        edit.replace(formal)

        real_scandir = os.scandir
        before = snapshot_paths(self.workspace.vault)
        for directory in ("00-inbox", "40-concepts"):
            blocked = (self.workspace.vault / directory).stat()

            def fail_scan(descriptor):
                if os.path.samestat(os.fstat(descriptor), blocked):
                    raise PermissionError("Enumeration failed")
                return real_scandir(descriptor)

            with self.subTest(directory=directory), patch.object(kb_store.os, "scandir", fail_scan):
                self.assert_kb_error("VAULT_UNAVAILABLE", kb_write_draft, **arguments)
            self.assertEqual(before, snapshot_paths(self.workspace.vault))
            self.assertEqual([row], self.draft_rows())

        receipt = kb_write_draft(**arguments)
        self.assertEqual(row["note_id"], receipt["note_id"])
        self.assertEqual("10-research/moved.md", receipt["rel_path"])
        self.assertTrue(receipt["indexed"])
        self.assertFalse(original.exists())
        self.assertEqual([], list(original.parent.glob("*.tmp")))
        self.assertEqual("Revised contents", parse_frontmatter(formal.read_text()).body)
        completed, = self.draft_rows()
        self.assertEqual("WRITTEN", completed["write_state"])
        self.assertEqual(receipt, json.loads(completed["response_json"]))
        self.assertEqual(row["initial_rel_path"], completed["initial_rel_path"])

    def test_at_10_published_receipt_replays_through_index_failure_and_rebuild(self):
        arguments = self.draft_args()
        with patch.object(kb_store, "sync_index", side_effect=MemKBError("KB_DEGRADED", "index failed")):
            receipt = kb_write_draft(**arguments)
        self.assertTrue(receipt["saved"])
        self.assertFalse(receipt["indexed"])
        self.assertIn("KB_DEGRADED", receipt["warning"])
        row, = self.draft_rows()
        self.assertEqual("WRITTEN", row["write_state"])
        self.assertEqual(0, row["indexed"])
        self.assertEqual(receipt, json.loads(row["response_json"]))
        cache = self.workspace.state / INDEX_DATABASE
        cache.write_bytes(b"corrupt index")
        self.assertEqual(receipt, kb_write_draft(**arguments))
        self.assert_kb_error("KB_DEGRADED", kb_write_draft, **dict(arguments, request_id="different"))
        self.assertEqual([row], self.draft_rows())
        self.assertEqual(1, len(list((self.workspace.vault / "00-inbox").glob("*.md"))))

        cache.unlink()
        self.assertEqual({"note_count": 1}, reindex())
        self.assertEqual(receipt, kb_write_draft(**arguments))
        self.assertEqual([row], self.draft_rows())
        self.workspace.vault.rename(self.workspace.root / "temporarily-offline")
        self.assertEqual(receipt, kb_write_draft(**arguments))
        self.assert_kb_error("VAULT_UNAVAILABLE", kb_write_draft, **dict(arguments, request_id="offline"))

    def test_draft_inbox_and_target_links_are_rejected(self):
        workspace = self.workspace
        inbox = workspace.vault / "00-inbox"
        original = inbox.rename(workspace.vault / "original-inbox")
        formal = self.note("10-research/untouched.md", "id: untouched")
        with patch.object(kb_draft, "_now", return_value="2026-12-22T12:00:00Z"):
            for destination in (formal.parent, workspace.home):
                inbox.symlink_to(destination, target_is_directory=True)
                before = snapshot_paths(formal, workspace.home)
                self.assert_kb_error("PATH_BOUNDARY_VIOLATION", kb_write_draft, **self.draft_args())
                self.assertEqual(before, snapshot_paths(formal, workspace.home))
                inbox.unlink()
            original.rename(inbox)
            linked_target = inbox / "2026-12-22-并发草稿标题.md"
            for destination in (formal, workspace.home / "untouched.md"):
                linked_target.symlink_to(destination)
                before = snapshot_paths(formal, linked_target, workspace.home)
                self.assert_kb_error("PATH_BOUNDARY_VIOLATION", kb_write_draft, **self.draft_args())
                self.assertEqual(before, snapshot_paths(formal, linked_target, workspace.home))
                linked_target.unlink()
        self.assertFalse((workspace.state / DRAFT_DATABASE).exists())

    def test_draft_rechecks_directory_inode_after_staging_write(self):
        inbox = self.workspace.vault / "00-inbox"
        relocated = self.workspace.vault / "relocated-inbox"
        formal = self.workspace.vault / "10-research"
        before = snapshot_paths(formal)
        fsync = os.fsync

        def swap_inbox(descriptor):
            fsync(descriptor)
            inbox.rename(relocated)
            inbox.symlink_to(formal, target_is_directory=True)

        with patch.object(kb_draft.os, "fsync", swap_inbox):
            self.assert_kb_error("PATH_BOUNDARY_VIOLATION", kb_write_draft, **self.draft_args())
        self.assertEqual(before, snapshot_paths(formal))
        self.assertEqual({".gitkeep"}, {entry.name for entry in relocated.iterdir()})
        row, = self.draft_rows()
        self.assertEqual("PENDING_WRITE", row["write_state"])
        inbox.unlink()
        relocated.rename(inbox)
        receipt = kb_write_draft(**self.draft_args())
        self.assertEqual(row["note_id"], receipt["note_id"])

    def test_draft_never_overwrites_a_racing_regular_file(self):
        inbox = self.workspace.vault / "00-inbox"
        real_link = os.link
        racing_path = None

        def race(*args, **kwargs):
            nonlocal racing_path
            if racing_path is None:
                racing_path = inbox / args[1]
                racing_path.write_text("User wrote this note while a draft was being staged.")
            return real_link(*args, **kwargs)

        with patch.object(kb_draft.os, "link", race):
            receipt = kb_write_draft(**self.draft_args())
        self.assertEqual("User wrote this note while a draft was being staged.", racing_path.read_text())
        self.assertEqual(f"00-inbox/{racing_path.stem}-2.md", receipt["rel_path"])
        row, = self.draft_rows()
        self.assertEqual(receipt["rel_path"], row["initial_rel_path"])

    def test_draft_recovery_rejects_notes_moved_behind_the_scan(self):
        vault = self.workspace.vault
        for directory in ("10-research", "20-decisions"):
            with self.subTest(directory=directory):
                arguments = self.draft_args(directory)
                row = self.crash_draft_after_publish(arguments)
                original = vault / row["initial_rel_path"]
                later = original.rename(vault / "40-concepts" / f"{directory}.md")
                earlier_dir = vault / directory
                formerly_absent = directory == "20-decisions"
                if formerly_absent:
                    earlier_dir.rename(self.workspace.root / "temporarily-absent-dir")
                moved = earlier_dir / f"{directory}.md"
                original_bytes = later.read_bytes()
                real_scandir = os.scandir
                later_directory = later.parent.stat()
                moved_during_scan = False

                def move_before_scanning_later(descriptor):
                    nonlocal moved_during_scan
                    if os.path.samestat(os.fstat(descriptor), later_directory):
                        earlier_dir.mkdir(exist_ok=True)
                        later.rename(moved)
                        moved_during_scan = True
                    return real_scandir(descriptor)

                rows = self.draft_rows()
                with patch.object(kb_store.os, "scandir", move_before_scanning_later):
                    self.assert_kb_error("VAULT_UNAVAILABLE", kb_write_draft, **arguments)
                self.assertTrue(moved_during_scan)
                self.assertEqual(original_bytes, moved.read_bytes())
                self.assertEqual(rows, self.draft_rows())
                self.assertEqual([], list(original.parent.glob("*.md")))

                receipt = kb_write_draft(**arguments)
                self.assertEqual(row["note_id"], receipt["note_id"])
                self.assertEqual(moved.relative_to(vault).as_posix(), receipt["rel_path"])

    def test_draft_recovery_of_moved_note_waits_for_missing_inbox(self):
        arguments = self.draft_args()
        row = self.crash_draft_after_publish(arguments)
        original = self.workspace.vault / row["initial_rel_path"]
        formal = original.rename(self.workspace.vault / "10-research/already-saved.md")
        offline = original.parent.rename(self.workspace.root / "temporarily-offline-inbox")
        rows = self.draft_rows()
        before = snapshot_paths(self.workspace.vault)
        self.assert_kb_error("VAULT_UNAVAILABLE", kb_write_draft, **arguments)
        self.assert_kb_error("VAULT_UNAVAILABLE", kb_write_draft, **dict(arguments, request_id="new"))
        self.assertEqual(rows, self.draft_rows())
        self.assertEqual(before, snapshot_paths(self.workspace.vault))
        offline.rename(original.parent)
        # Simulate restoration of the original files without the transient staging link.
        temporary, = original.parent.glob("*.tmp")
        temporary.rename(self.workspace.root / temporary.name)
        before = snapshot_paths(self.workspace.vault)

        receipt = kb_write_draft(**arguments)
        self.assertTrue(receipt["saved"])
        self.assertTrue(receipt["indexed"])
        self.assertEqual(row["note_id"], receipt["note_id"])
        self.assertEqual("10-research/already-saved.md", receipt["rel_path"])
        self.assertEqual(before, snapshot_paths(self.workspace.vault))
        self.assertTrue(formal.is_file())
        original.parent.rename(offline)
        self.assertEqual(receipt, kb_write_draft(**arguments))
        self.assert_kb_error("VAULT_UNAVAILABLE", kb_write_draft, **dict(arguments, request_id="new"))

    def test_draft_recovery_leaves_incomplete_matching_note_pending(self):
        arguments = self.draft_args()
        row = self.crash_draft_after_publish(arguments)
        original = self.workspace.vault / row["initial_rel_path"]
        formal = original.rename(self.workspace.vault / "10-research/incomplete.md")
        complete = formal.read_text()
        for incomplete in (
            f"---\nid: {row['note_id']}\n---\n",
            complete.removesuffix(arguments["body_md"]),
            f'---\nid: "{row["note_id"]}"\ntitle: "unterminated',
        ):
            with self.subTest(contents=incomplete):
                formal.write_text(incomplete)
                before = snapshot_paths(self.workspace.vault)
                self.assert_kb_error("VAULT_UNAVAILABLE", kb_write_draft, **arguments)
                self.assertEqual([row], self.draft_rows())
                self.assertEqual(before, snapshot_paths(self.workspace.vault))
        formal.write_text(complete)
        self.assertEqual(row["note_id"], kb_write_draft(**arguments)["note_id"])

    def test_draft_replacement_at_staging_path_is_preserved_on_failure_and_retry(self):
        inbox = self.workspace.vault / "00-inbox"
        fsync = os.fsync

        def replace_staging(descriptor):
            fsync(descriptor)
            staged, = inbox.glob("*.tmp")
            replacement = inbox / ".replacement"
            replacement.write_text("Unrelated file contents")
            replacement.replace(staged)

        arguments = self.draft_args()
        with patch.object(kb_draft.os, "fsync", replace_staging):
            self.assert_kb_error("PATH_BOUNDARY_VIOLATION", kb_write_draft, **arguments)
        row, = self.draft_rows()
        staging = json.loads(row["response_json"])["staging"]["name"]
        replacement = inbox / staging
        self.assertEqual("Unrelated file contents", replacement.read_text())
        self.assertEqual([], list(inbox.glob("*.md")))

        token = staging.removeprefix(".memkb-draft-").removesuffix(".tmp")
        before = snapshot_paths(replacement)
        with patch.object(kb_draft, "token_hex", side_effect=[token, "ab" * 16]):
            receipt = kb_write_draft(**arguments)
        self.assertEqual(row["note_id"], receipt["note_id"])
        self.assertEqual(before, snapshot_paths(replacement))
        draft, = inbox.glob("*.md")
        self.assertEqual(arguments["body_md"], parse_frontmatter(draft.read_text()).body)

    def test_draft_preflight_rejects_an_invalid_existing_sync_lock(self):
        arguments = self.draft_args()
        receipt = kb_write_draft(**arguments)
        lock = self.workspace.state / ".kb_sync.lock"
        lock.unlink()
        lock.mkdir()
        before = snapshot_paths(self.workspace.state, self.workspace.vault)

        self.assertEqual(receipt, kb_write_draft(**arguments))
        self.assert_kb_error("PATH_BOUNDARY_VIOLATION", kb_write_draft, **dict(arguments, request_id="new"))
        self.assertEqual(before, snapshot_paths(self.workspace.state, self.workspace.vault))

    def test_draft_conflict_precedes_source_business_validation(self):
        arguments = self.draft_args()
        receipt = kb_write_draft(**arguments)
        before = snapshot_paths(self.workspace.state, self.workspace.vault)

        self.assert_kb_error("IDEMPOTENCY_CONFLICT", kb_write_draft, **dict(arguments, source_note=None))
        self.assert_kb_error("INVALID_ARGUMENT", kb_write_draft, **dict(arguments, source_note=False))
        self.assertEqual(receipt, kb_write_draft(**arguments))
        self.assertEqual(before, snapshot_paths(self.workspace.state, self.workspace.vault))
