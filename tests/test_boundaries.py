"""Static module boundary checks and refactoring equivalence baselines."""

import ast
import json
import os
import shutil
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import REPO, isolated_workspace
from memkb import contracts, ops

PACKAGE_ROOT = REPO / "memkb"
EXPECTED_TOOLS = (
    "candidate_adjudicate",
    "candidate_append",
    "candidate_list",
    "kb_map",
    "kb_read",
    "kb_search",
    "kb_write_draft",
    "pref_read",
    "pref_revoke",
    "pref_upsert_direct",
)
# Exact current direct dependencies (excluding __init__ package constants).
ALLOWED_DEPENDENCIES = {
    "__init__": set(),
    "__main__": {"cli"},
    "cli": {"contracts", "kb_store", "mcp_server", "ops", "runtime"},
    "contracts": {"runtime", "pref_store", "kb_store", "kb_draft"},
    "db": {"runtime"},
    "kb_draft": {"db", "kb_parser", "kb_store", "runtime"},
    "kb_parser": set(),
    "kb_store": {"db", "kb_parser", "runtime"},
    "mcp_server": {"contracts", "pref_store", "runtime"},
    "ops": {"db", "kb_draft", "kb_parser", "kb_store", "pref_store", "runtime"},
    "pref_store": {"db", "runtime"},
    "runtime": set(),
}
# Baseline allowlist of cross-module private accesses to drain to empty.
KNOWN_PRIVATE_ACCESSES = {
    ("cli", "ops._PURGE_BACKUP_WARNING"),
    ("cli", "ops._RESTORE_WARNING"),
    ("kb_draft", "runtime._contains"),
    ("kb_draft", "runtime._real_path"),
    ("kb_draft", "runtime._same_path"),
    ("kb_store", "kb_parser._file_extension"),
    ("kb_store", "runtime._contains"),
    ("kb_store", "runtime._real_path"),
    ("kb_store", "runtime._same_path"),
    ("ops", "db._database_files"),
    ("ops", "kb_draft._SCHEMA"),
    ("ops", "kb_draft._draft_lock"),
    ("ops", "kb_store._IGNORED_ASSET_ENTRIES"),
    ("ops", "kb_store._resolve_assets_root"),
    ("ops", "pref_store._PURGE_TABLES"),
    ("ops", "pref_store._VIEW_META_SQL"),
    ("ops", "pref_store._check_text"),
    ("ops", "pref_store._parse_timestamp"),
    ("ops", "pref_store._view_sequence"),
    ("pref_store", "db._database_files"),
}
EXPECTED_CLI_COMMANDS = {
    "init", "print-config", "doctor", "install", "mcp",
    "backup", "restore", "purge-pref", "reindex", "vault-snapshot",
    "pref", "candidate", "kb",
}
INCOMPLETE_WARNING = (
    "Orphan asset scan is incomplete because one or more notes could not be parsed; "
    "verify manually before removing any asset."
)


def _package_modules():
    return {path.stem: path for path in sorted(PACKAGE_ROOT.glob("*.py"))}


def _parse_module_graph():
    modules = _package_modules()
    graph = {}
    private_accesses = set()

    for mod_name, path in modules.items():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        deps = set()
        aliases = {}

        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.level == 1:
                    if node.module:
                        target = node.module.split(".")[0]
                        if target in modules and target != "__init__" and target != mod_name:
                            deps.add(target)
                        for alias in node.names:
                            if (
                                target in modules
                                and target != "__init__"
                                and target != mod_name
                                and alias.name.startswith("_")
                                and not alias.name.startswith("__")
                            ):
                                private_accesses.add((mod_name, f"{target}.{alias.name}"))
                    else:
                        for alias in node.names:
                            if alias.name in modules and alias.name != "__init__" and alias.name != mod_name:
                                deps.add(alias.name)
                                aliases[alias.asname or alias.name] = alias.name
                elif node.module and node.module.startswith("memkb."):
                    target = node.module.split(".")[1]
                    if target in modules and target != "__init__" and target != mod_name:
                        deps.add(target)
                    for alias in node.names:
                        if (
                            target in modules
                            and target != "__init__"
                            and target != mod_name
                            and alias.name.startswith("_")
                            and not alias.name.startswith("__")
                        ):
                            private_accesses.add((mod_name, f"{target}.{alias.name}"))
                elif node.module == "memkb":
                    for alias in node.names:
                        if alias.name in modules and alias.name != "__init__" and alias.name != mod_name:
                            deps.add(alias.name)
                            aliases[alias.asname or alias.name] = alias.name
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("memkb."):
                        target = alias.name.split(".")[1]
                        if target in modules and target != "__init__" and target != mod_name:
                            deps.add(target)
                            aliases[alias.asname or alias.name] = target
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "import_module"
                and node.args
            ):
                for const in ast.walk(node.args[0]):
                    if isinstance(const, ast.Constant) and isinstance(const.value, str):
                        if const.value.startswith("."):
                            target = const.value.lstrip(".").split(".")[0]
                            if target in modules and target != "__init__" and target != mod_name:
                                deps.add(target)

        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id in aliases
                and node.attr.startswith("_")
                and not node.attr.startswith("__")
            ):
                private_accesses.add((mod_name, f"{aliases[node.value.id]}.{node.attr}"))

        graph[mod_name] = deps
    return graph, private_accesses


def _find_cycle(graph):
    visiting = set()
    visited = set()

    def visit(node, stack):
        if node in visiting:
            idx = stack.index(node)
            return stack[idx:] + [node]
        if node in visited:
            return None
        visiting.add(node)
        for neighbor in sorted(graph.get(node, ())):
            cycle = visit(neighbor, stack + [neighbor])
            if cycle is not None:
                return cycle
        visiting.remove(node)
        visited.add(node)
        return None

    for name in sorted(graph):
        found = visit(name, [name])
        if found is not None:
            return found
    return None


class ModuleBoundaryTests(unittest.TestCase):
    def test_flat_package_without_nested_python_modules(self):
        nested = [
            path.relative_to(PACKAGE_ROOT).as_posix()
            for path in PACKAGE_ROOT.rglob("*.py")
            if path.parent != PACKAGE_ROOT
        ]
        self.assertEqual([], nested)

    def test_dependency_rules_and_acyclic_graph(self):
        graph, _ = _parse_module_graph()
        self.assertEqual(set(ALLOWED_DEPENDENCIES), set(graph))
        for module, deps in sorted(graph.items()):
            with self.subTest(module=module):
                unexpected = sorted(deps - ALLOWED_DEPENDENCIES[module])
                self.assertEqual([], unexpected, f"{module} added unexpected deps: {unexpected}")

        # B2: pref_store never depends on kb_* and vice versa
        if "pref_store" in graph:
            self.assertEqual(set(), {dep for dep in graph["pref_store"] if dep.startswith("kb_")})
        for mod, deps in graph.items():
            if mod.startswith("kb_"):
                self.assertNotIn("pref_store", deps)

        # B3: kb_store never depends on kb_draft
        self.assertNotIn("kb_draft", graph["kb_store"])

        # B4: core business modules never depend on ops*, contracts, cli, mcp_server
        forbidden_for_core = {
            name for name in graph if name.startswith("ops")
        } | {"contracts", "cli", "mcp_server"}
        for mod in ("pref_store", "kb_parser", "kb_resources", "kb_store", "kb_draft"):
            if mod in graph:
                self.assertEqual(set(), graph[mod] & forbidden_for_core, mod)

        # B5: mcp_server never depends on cli
        self.assertNotIn("cli", graph["mcp_server"])

        # B6: ops never depends on sibling ops_* modules
        self.assertEqual(set(), {dep for dep in graph["ops"] if dep.startswith("ops_")})

        # B7: kb_resources never depends on kb_store or kb_draft
        if "kb_resources" in graph:
            self.assertEqual(set(), graph["kb_resources"] & {"kb_store", "kb_draft"})

        # B9: acyclic module graph
        self.assertIsNone(_find_cycle(graph))

    def test_cross_module_private_accesses_do_not_grow(self):
        _, private_accesses = _parse_module_graph()
        unexpected = sorted(private_accesses - KNOWN_PRIVATE_ACCESSES)
        stale = sorted(KNOWN_PRIVATE_ACCESSES - private_accesses)
        self.assertEqual([], unexpected, f"New cross-module private accesses: {unexpected}")
        self.assertEqual([], stale, f"Remove cleared entries from KNOWN_PRIVATE_ACCESSES: {stale}")


class ContractBaselineTests(unittest.TestCase):
    def test_ten_mcp_tools_and_cli_surface(self):
        self.assertEqual(EXPECTED_TOOLS, tuple(sorted(contracts.TOOLS)))
        with isolated_workspace() as ws:
            help_res = ws.run([str(ws.entry), "--help"])
            self.assertEqual(0, help_res.returncode, help_res.stderr)
            for name in EXPECTED_CLI_COMMANDS:
                self.assertIn(name, help_res.stdout)

            cfg_res = ws.run([str(ws.entry), "print-config"])
            self.assertEqual(0, cfg_res.returncode, cfg_res.stderr)
            for marker in ("Codex", "Antigravity", "DeepSeek Harness", "MEMKB_ROOT", "MEMKB_VAULT"):
                self.assertIn(marker, cfg_res.stdout)

            init_res = ws.run([str(ws.entry), "init"])
            self.assertEqual(0, init_res.returncode, init_res.stderr)

            ws.skill.unlink()
            dry_res = ws.run([str(ws.entry), "install", "--dry-run"])
            self.assertEqual(0, dry_res.returncode, dry_res.stderr)
            self.assertIn("SQLite FTS5 trigram:", dry_res.stdout)

            doc_res = ws.run([str(ws.entry), "doctor"])
            self.assertEqual(0, doc_res.returncode, doc_res.stderr)
            report = json.loads(doc_res.stdout)
            self.assertEqual(
                {
                    "python", "sqlite", "command", "skill", "workspace",
                    "vault", "vault_templates", "kit_assets", "databases", "hosts",
                },
                set(report),
            )

            backup_dir = ws.root / "backups"
            bak_res = ws.run([str(ws.entry), "backup", "--out", str(backup_dir)])
            self.assertEqual(0, bak_res.returncode, bak_res.stderr)
            bak_payload = json.loads(bak_res.stdout)
            self.assertEqual(1, bak_payload["version"])
            self.assertTrue(bak_payload["restorable"])
            manifest = json.loads(Path(bak_payload["manifest"]).read_text(encoding="utf-8"))
            self.assertEqual(["preferences.sqlite", "draft_state.sqlite"], list(manifest["databases"]))

            restore_res = ws.run([str(ws.entry), "restore", "--from", bak_payload["manifest"]])
            self.assertEqual(1, restore_res.returncode)
            self.assertIn("CONFIRMATION_REQUIRED", restore_res.stderr)

            purge_res = ws.run([str(ws.entry), "purge-pref", "--pref-id", "pref_missing", "--confirm"])
            self.assertEqual(0, purge_res.returncode, purge_res.stderr)
            self.assertEqual("not_found", json.loads(purge_res.stdout)["status"])


class KitDiagnosticBaselineTests(unittest.TestCase):
    def setUp(self):
        self.ctx = isolated_workspace()
        self.ws = self.ctx.__enter__()
        self.env_patch = patch.dict(os.environ, self.ws.env, clear=True)
        self.env_patch.start()
        ops.init_workspace()

    def tearDown(self):
        self.env_patch.stop()
        self.ctx.__exit__(None, None, None)

    def _write(self, rel_path, content):
        target = self.ws.vault / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def test_pending_draft_and_historical_only_stay_ready(self):
        kits = self.ws.vault / "_assets/kits"
        (kits / "hist.docx").write_bytes(b"h")
        self._write(
            "00-inbox/draft.md",
            "---\nid: d1\ntitle: D\ntype: kit\nstatus: draft\ntags: [t]\n"
            "updated_at: 2026-12-23\nsummary: s\ntemplate_files: [_assets/kits/later.docx]\n---\nbody\n",
        )
        self._write(
            "50-kits/old.md",
            "---\nid: o1\ntitle: O\ntype: kit\nstatus: deprecated\ntags: [t]\n"
            "updated_at: 2026-12-23\nsummary: s\ntemplate_files: [_assets/kits/hist.docx]\n---\nbody\n",
        )
        self.assertEqual(
            {
                "status": "ready",
                "broken_formal_kits": [],
                "invalid_kit_metadata": [],
                "pending_draft_kits": [{
                    "rel_path": "00-inbox/draft.md",
                    "effective_status": "draft",
                    "severity": "info",
                    "blocked_asset_count": 0,
                    "missing_assets": ["_assets/kits/later.docx"],
                }],
                "historical_only_assets": ["_assets/kits/hist.docx"],
                "orphan_assets": [],
                "orphan_scan_incomplete": False,
                "unreadable_notes": [],
            },
            ops.doctor()["kit_assets"],
        )

    def test_invalid_kit_metadata_vs_invalid_template_files(self):
        self._write(
            "50-kits/meta-only.md",
            "---\nid: m1\ntitle: M\ntype: kit\nstatus: verified\ntags: [t]\n"
            "updated_at: 2026-12-23\nsummary: s\ntemplate_files: [_assets/kits/a.docx]\n"
            "file_format: [docx]\n---\nbody\n",
        )
        (self.ws.vault / "_assets/kits/a.docx").write_bytes(b"a")
        report = ops.doctor()["kit_assets"]
        self.assertEqual("attention", report["status"])
        self.assertFalse(report["orphan_scan_incomplete"])
        self.assertNotIn("warning", report)
        self.assertEqual(["50-kits/meta-only.md"], [x["rel_path"] for x in report["invalid_kit_metadata"]])

        self._write(
            "50-kits/bad-files.md",
            "---\nid: m2\ntitle: M2\ntype: kit\nstatus: verified\ntags: [t]\n"
            "updated_at: 2026-12-23\nsummary: s\ntemplate_files: scalar-bad\n---\nbody\n",
        )
        report2 = ops.doctor()["kit_assets"]
        self.assertTrue(report2["orphan_scan_incomplete"])
        self.assertEqual(INCOMPLETE_WARNING, report2["warning"])

    def test_non_utf8_and_symlinks_preserve_partial_scan(self):
        kits = self.ws.vault / "_assets/kits"
        (kits / "orphan.docx").write_bytes(b"o")
        (kits / "empty-dir").mkdir()
        (kits / "ignored-only").mkdir()
        (kits / "ignored-only/.gitkeep").write_text("", encoding="utf-8")
        (kits / "ignored-only/.DS_Store").write_text("", encoding="utf-8")

        bad_utf8 = self.ws.vault / "10-research/bad-utf8.md"
        bad_utf8.write_bytes(b"\xff\xfeinvalid")
        self._write("10-research/bad-yaml.md", '---\ntitle: "unclosed\n---\n')

        outside = self.ws.root / "outside"
        outside.mkdir()
        (self.ws.vault / "20-decisions/sym-sub").symlink_to(outside)

        report = ops.doctor()["kit_assets"]
        self.assertEqual("attention", report["status"])
        self.assertTrue(report["orphan_scan_incomplete"])
        self.assertEqual(INCOMPLETE_WARNING, report["warning"])
        self.assertEqual(
            [
                "_assets/kits/empty-dir",
                "_assets/kits/ignored-only",
                "_assets/kits/orphan.docx",
            ],
            report["orphan_assets"],
        )
        self.assertEqual(
            {
                ("10-research/bad-utf8.md", "YAML_PARSE_ERROR"),
                ("10-research/bad-yaml.md", "YAML_PARSE_ERROR"),
                ("20-decisions/sym-sub", "PATH_BOUNDARY_VIOLATION"),
            },
            {(item["rel_path"], item["code"]) for item in report["unreadable_notes"]},
        )

    def test_top_level_and_kits_root_symlinks_mark_incomplete(self):
        outside = self.ws.root / "outside-top"
        outside.mkdir()
        top_dir = self.ws.vault / "40-concepts"
        shutil.rmtree(top_dir)
        top_dir.symlink_to(outside)

        kits_dir = self.ws.vault / "_assets/kits"
        shutil.rmtree(kits_dir)
        kits_outside = self.ws.root / "outside-kits"
        kits_outside.mkdir()
        kits_dir.symlink_to(kits_outside)

        report = ops.doctor()["kit_assets"]
        self.assertEqual("attention", report["status"])
        self.assertTrue(report["orphan_scan_incomplete"])
        self.assertEqual(INCOMPLETE_WARNING, report["warning"])
        self.assertIn(
            ("40-concepts", "PATH_BOUNDARY_VIOLATION"),
            [(item["rel_path"], item["code"]) for item in report["unreadable_notes"]],
        )

    def test_assets_root_boundary_violation_marks_incomplete(self):
        outside = self.ws.root / "outside-assets"
        outside.mkdir()
        assets_dir = self.ws.vault / "_assets"
        shutil.rmtree(assets_dir)
        assets_dir.symlink_to(outside)

        report = ops.doctor()["kit_assets"]
        self.assertEqual("attention", report["status"])
        self.assertTrue(report["orphan_scan_incomplete"])
        self.assertEqual(INCOMPLETE_WARNING, report["warning"])

    def test_multiple_formal_kit_reasons_order_and_mixed_history(self):
        kits = self.ws.vault / "_assets/kits"
        (kits / "empty").mkdir()
        (kits / "file-not-dir").write_bytes(b"x")
        (kits / "hist-parent/sub").mkdir(parents=True)
        (kits / "hist-parent/sub/active.docx").write_bytes(b"a")
        (kits / "hist-parent/sub/legacy.txt").write_text("l", encoding="utf-8")

        outside = self.ws.root / "outside-asset.docx"
        outside.write_bytes(b"out")
        bundle = kits / "sym-bundle"
        bundle.mkdir()
        (bundle / "escape.docx").symlink_to(outside)

        self._write(
            "50-kits/multi-broken.md",
            "---\nid: mb1\ntitle: Multi\ntype: kit\nstatus: verified\ntags: [t]\n"
            "updated_at: 2026-12-23\nsummary: s\n"
            "template_files: [_assets/escape.docx, ../outside.docx, _assets/kits/sym-bundle/, "
            "_assets/kits/file-not-dir/, _assets/kits/missing.docx, _assets/kits/empty/]\n---\nbody\n",
        )
        self._write(
            "50-kits/deep-hist.md",
            "---\nid: dh1\ntitle: DH\ntype: kit\nstatus: deprecated\ntags: [t]\n"
            "updated_at: 2026-12-20\nsummary: s\ntemplate_files: [_assets/kits/hist-parent/]\n---\nbody\n",
        )
        self._write(
            "50-kits/deep-active.md",
            "---\nid: da1\ntitle: DA\ntype: kit\nstatus: verified\ntags: [t]\n"
            "updated_at: 2026-12-23\nsummary: s\n"
            "template_files: [_assets/kits/hist-parent/sub/active.docx]\n---\nbody\n",
        )

        report = ops.doctor()["kit_assets"]
        self.assertEqual("attention", report["status"])
        self.assertEqual([], report["historical_only_assets"])
        self.assertEqual([], report["orphan_assets"])
        self.assertEqual(
            [{
                "rel_path": "50-kits/multi-broken.md",
                "effective_status": "verified",
                "reasons": [
                    "boundary_violation",
                    "symlink_outside_assets",
                    "type_mismatch",
                    "asset_missing",
                    "empty_dir",
                ],
                "blocked_asset_count": 1,
                "missing_assets": [
                    "_assets/escape.docx",
                    "_assets/kits/sym-bundle/",
                    "_assets/kits/missing.docx",
                    "_assets/kits/empty/",
                ],
            }],
            report["broken_formal_kits"],
        )

    def test_stat_lstat_and_listdir_failures_preserve_degradation(self):
        kits = self.ws.vault / "_assets/kits"
        target_dir = kits / "unreadable-dir"
        target_dir.mkdir()
        target_file = kits / "stat-fail.docx"
        target_file.write_bytes(b"s")
        self._write(
            "50-kits/stat-kit.md",
            "---\nid: sf1\ntitle: SF\ntype: kit\nstatus: verified\ntags: [t]\n"
            "updated_at: 2026-12-23\nsummary: s\ntemplate_files: [_assets/kits/stat-fail.docx]\n---\nbody\n",
        )

        real_listdir = os.listdir

        def fake_listdir(path):
            if Path(path) == target_dir:
                raise PermissionError(13, "Permission denied", str(path))
            return real_listdir(path)

        with patch("os.listdir", side_effect=fake_listdir):
            report = ops.doctor()["kit_assets"]
        self.assertTrue(report["orphan_scan_incomplete"])
        self.assertEqual(INCOMPLETE_WARNING, report["warning"])
        self.assertNotIn("_assets/kits/unreadable-dir", report["orphan_assets"])

        real_stat = os.stat

        def fake_stat(path, *args, **kwargs):
            if isinstance(path, (str, bytes, os.PathLike)) and Path(os.fsdecode(path)) == target_file:
                raise OSError("stat failed")
            return real_stat(path, *args, **kwargs)

        with patch("memkb.ops.os.stat", side_effect=fake_stat):
            stat_report = ops.doctor()["kit_assets"]
        self.assertNotIn("_assets/kits/stat-fail.docx", stat_report["orphan_assets"])

        real_lstat = Path.lstat

        def fake_lstat(self_path, *args, **kwargs):
            if self_path == target_file:
                raise OSError("lstat failed")
            return real_lstat(self_path, *args, **kwargs)

        with patch.object(Path, "lstat", fake_lstat):
            lstat_report = ops.doctor()["kit_assets"]
        self.assertNotIn("_assets/kits/stat-fail.docx", lstat_report["orphan_assets"])


if __name__ == "__main__":
    unittest.main()
