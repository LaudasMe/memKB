"""Knowledge map and read-only diagnostics acceptance tests (AT-07 and AT-09)."""

import os
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from helpers import isolated_workspace, snapshot_paths
from memkb.kb_parser import classify_note, inspect_relationships, parse_frontmatter
from memkb.kb_store import diagnose_vault, kb_map, read_note, scan_vault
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
        roots = (fixture, self.workspace.vault, self.workspace.state, *self.workspace.external_paths)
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
        visible, = kb_map()["types"]["research"]["recent"]
        self.assertEqual((visible["target"], visible["title"]), ("at07-obsidian-yaml", "Complex # YAML"))
        self.assertEqual(diagnose_vault()["notes"], [])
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
        for name in ("kb-index.sqlite", "kb-index.sqlite-wal", "kb-index.sqlite-shm", "draft_state.sqlite"):
            (self.workspace.state / name).write_bytes(b"prior snapshot")

        roots = (self.workspace.vault, self.workspace.state, *self.workspace.external_paths)
        before = snapshot_paths(*roots)
        scan = {entry.note.rel_path: entry for entry in scan_vault().notes}
        default_map = kb_map(max_recent_per_type=1)
        full_map = kb_map(include_drafts=True, max_recent_per_type=1)
        health = diagnose_vault()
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

        self.assertEqual(set(default_map["types"]), {"research", "decision", "playbook", "concept"})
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
        broken, = full_map["untyped_drafts"]["recent"]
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
        self.assertEqual(before, snapshot_paths(self.workspace.vault, self.workspace.state))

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
        ignored = read_note(paths, "30-playbooks/template-link.md").note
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
