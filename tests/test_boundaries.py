"""Static module boundary checks and refactoring equivalence baselines."""

import ast
import hashlib
import json
import os
import re
import shutil
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from helpers import REPO, isolated_workspace
from memkb import contracts, ops, ops_doctor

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
    "cli": {"contracts", "kb_store", "mcp_server", "ops", "ops_doctor", "ops_hosts", "ops_recovery", "runtime", "stats_report"},
    "contracts": {"kb_parser", "runtime", "pref_store", "kb_store", "kb_draft"},
    "db": {"runtime"},
    "kb_draft": {"db", "kb_parser", "kb_resources", "kb_store", "runtime"},
    "kb_parser": {"runtime"},
    "kb_resources": {"kb_parser", "runtime"},
    "kb_store": {"db", "kb_parser", "kb_resources", "runtime", "usage_stats"},
    "mcp_server": {"contracts", "pref_store", "runtime"},
    "ops": {"kb_draft", "db", "kb_parser", "runtime"},
    "ops_doctor": {
        "db", "kb_draft", "kb_parser", "kb_resources", "kb_store",
        "ops", "ops_hosts", "pref_store", "runtime", "usage_stats",
    },
    "ops_hosts": {"kb_parser", "ops", "runtime"},
    "ops_recovery": {"db", "kb_draft", "ops", "pref_store", "runtime"},
    "pref_store": {"db", "runtime"},
    "runtime": set(),
    "stats_report": {"kb_store", "runtime", "usage_stats"},
    "usage_stats": {"db", "kb_parser", "runtime"},
}
# Production code now has zero cross-module private accesses.
KNOWN_PRIVATE_ACCESSES = set()
EXPECTED_CLI_COMMANDS = {
    "init", "print-config", "doctor", "install", "mcp",
    "backup", "restore", "purge-pref", "reindex", "vault-snapshot",
    "pref", "candidate", "kb", "stats",
}
INCOMPLETE_WARNING = (
    "Orphan asset scan is incomplete because one or more notes could not be parsed; "
    "verify manually before removing any asset."
)


def _package_modules():
    return {path.stem: path for path in sorted(PACKAGE_ROOT.glob("*.py"))}


ALLOWED_DUNDER_IMPORTS = frozenset(("__version__",))


def _is_private_symbol(name):
    if name in ALLOWED_DUNDER_IMPORTS:
        return False
    return name.startswith("_")


def _dotted_name(node):
    parts = []
    current = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
        return ".".join(reversed(parts))
    return None


def _resolve_dynamic_target(spec, modules, mod_name):
    if not isinstance(spec, str):
        return None
    if spec.startswith("."):
        target = spec.lstrip(".").split(".")[0]
    elif spec.startswith("memkb."):
        target = spec.split(".")[1]
    else:
        return None
    if target in modules and target != "__init__" and target != mod_name:
        return target
    return None


def _analyze_module_source(mod_name, source, modules):
    tree = ast.parse(source, filename=f"{mod_name}.py")
    deps = set()
    private_accesses = set()

    def _lookup_alias(env_stack, key):
        for scope in reversed(env_stack):
            if key in scope:
                return scope[key]
        return None

    def _bind(env_stack, name, target):
        env_stack[-1][name] = target

    def _record_target(target):
        if target in modules and target != "__init__" and target != mod_name:
            deps.add(target)
            return True
        return False

    def _visit_node(node, env_stack):
        if isinstance(node, ast.ImportFrom):
            if node.level == 1:
                if node.module:
                    target = node.module.split(".")[0]
                    if _record_target(target):
                        for alias in node.names:
                            if _is_private_symbol(alias.name):
                                private_accesses.add((mod_name, f"{target}.{alias.name}"))
                            _bind(env_stack, alias.asname or alias.name, None)
                    else:
                        for alias in node.names:
                            _bind(env_stack, alias.asname or alias.name, None)
                else:
                    for alias in node.names:
                        if _record_target(alias.name):
                            _bind(env_stack, alias.asname or alias.name, ("module", alias.name))
                        else:
                            _bind(env_stack, alias.asname or alias.name, None)
            elif node.module == "importlib":
                for alias in node.names:
                    bound = ("import_module",) if alias.name == "import_module" else None
                    _bind(env_stack, alias.asname or alias.name, bound)
            elif node.module and node.module.startswith("memkb."):
                target = node.module.split(".")[1]
                if _record_target(target):
                    for alias in node.names:
                        if _is_private_symbol(alias.name):
                            private_accesses.add((mod_name, f"{target}.{alias.name}"))
                        _bind(env_stack, alias.asname or alias.name, None)
                else:
                    for alias in node.names:
                        _bind(env_stack, alias.asname or alias.name, None)
            elif node.module == "memkb":
                for alias in node.names:
                    if _record_target(alias.name):
                        _bind(env_stack, alias.asname or alias.name, ("module", alias.name))
                    else:
                        _bind(env_stack, alias.asname or alias.name, None)
            else:
                for alias in node.names:
                    _bind(env_stack, alias.asname or alias.name, None)
            return

        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "importlib":
                    _bind(env_stack, alias.asname or "importlib", ("importlib",))
                elif alias.name == "memkb":
                    _bind(env_stack, alias.asname or "memkb", ("pkg",))
                elif alias.name.startswith("memkb."):
                    target = alias.name.split(".")[1]
                    if _record_target(target):
                        if alias.asname:
                            _bind(env_stack, alias.asname, ("module", target))
                        else:
                            _bind(env_stack, f"memkb.{target}", ("module", target))
                else:
                    _bind(env_stack, alias.asname or alias.name.split(".")[0], None)
            return

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            for dec in getattr(node, "decorator_list", ()):
                _visit_node(dec, env_stack)
            for default in (*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)):
                _visit_node(default, env_stack)
            new_scope = {}
            for arg in (
                *node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs,
                *([node.args.vararg] if node.args.vararg else []),
                *([node.args.kwarg] if node.args.kwarg else []),
            ):
                new_scope[arg.arg] = None
            env_stack.append(new_scope)
            if isinstance(node, ast.Lambda):
                _visit_node(node.body, env_stack)
            else:
                for stmt in node.body:
                    _visit_node(stmt, env_stack)
            env_stack.pop()
            return

        if isinstance(node, ast.Assign):
            _visit_node(node.value, env_stack)
            value_ref = None
            if isinstance(node.value, ast.Name):
                value_ref = _lookup_alias(env_stack, node.value.id)
            elif isinstance(node.value, ast.Attribute):
                dotted = _dotted_name(node.value)
                if dotted is not None:
                    value_ref = _lookup_alias(env_stack, dotted)
            for target in node.targets:
                if isinstance(target, ast.Name):
                    _bind(env_stack, target.id, value_ref)
                else:
                    _visit_node(target, env_stack)
            return

        if isinstance(node, ast.Call):
            is_dyn_import = False
            if isinstance(node.func, ast.Name) and _lookup_alias(env_stack, node.func.id) == ("import_module",):
                is_dyn_import = True
            elif isinstance(node.func, ast.Attribute) and node.func.attr == "import_module":
                if isinstance(node.func.value, ast.Name) and _lookup_alias(env_stack, node.func.value.id) == ("importlib",):
                    is_dyn_import = True
            if is_dyn_import and node.args:
                for const in ast.walk(node.args[0]):
                    if isinstance(const, ast.Constant):
                        resolved = _resolve_dynamic_target(const.value, modules, mod_name)
                        if resolved is not None:
                            deps.add(resolved)
            elif (
                isinstance(node.func, ast.Name)
                and node.func.id == "getattr"
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
                and _is_private_symbol(node.args[1].value)
            ):
                base_ref = None
                if isinstance(node.args[0], ast.Name):
                    base_ref = _lookup_alias(env_stack, node.args[0].id)
                elif isinstance(node.args[0], ast.Attribute):
                    dotted = _dotted_name(node.args[0])
                    if dotted is not None:
                        base_ref = _lookup_alias(env_stack, dotted)
                if base_ref is not None and base_ref[0] == "module":
                    private_accesses.add((mod_name, f"{base_ref[1]}.{node.args[1].value}"))
            _visit_node(node.func, env_stack)
            for arg in node.args:
                _visit_node(arg, env_stack)
            for kw in node.keywords:
                _visit_node(kw.value, env_stack)
            return

        if isinstance(node, ast.Attribute):
            if _is_private_symbol(node.attr):
                owner = node.value
                owner_ref = None
                if isinstance(owner, ast.Name):
                    owner_ref = _lookup_alias(env_stack, owner.id)
                else:
                    dotted = _dotted_name(owner)
                    if dotted is not None:
                        owner_ref = _lookup_alias(env_stack, dotted)
                if owner_ref is not None and owner_ref[0] == "module":
                    private_accesses.add((mod_name, f"{owner_ref[1]}.{node.attr}"))
            _visit_node(node.value, env_stack)
            return

        for child in ast.iter_child_nodes(node):
            _visit_node(child, env_stack)

    _visit_node(tree, [{}])
    return deps, private_accesses


def _parse_module_graph():
    modules = _package_modules()
    graph = {}
    private_accesses = set()
    for mod_name, path in modules.items():
        deps, priv = _analyze_module_source(mod_name, path.read_text(encoding="utf-8"), modules)
        graph[mod_name] = deps
        private_accesses.update(priv)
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

    def test_boundary_checker_catches_common_bypass_patterns(self):
        modules = {"__init__", "db", "ops", "mcp_server"}
        cases = (
            ("alias_import", "import memkb.db as d\nd._raw()\n", {"db"}, {("ops", "db._raw")}),
            ("func_local", "def f():\n    from . import db as d\n    d._raw()\n", {"db"}, {("ops", "db._raw")}),
            ("from_private", "from .db import _raw as run\n", {"db"}, {("ops", "db._raw")}),
            ("dotted_attr", "import memkb.db\nmemkb.db._raw()\n", {"db"}, {("ops", "db._raw")}),
            ("dunder_secret", "from .db import __secret\n", {"db"}, {("ops", "db.__secret")}),
            ("dunder_version", "from . import __version__\n", set(), set()),
            ("importlib_rel", "import importlib\nimportlib.import_module('.db', __package__)\n", {"db"}, set()),
            ("importlib_abs", "from importlib import import_module\nimport_module('memkb.db')\n", {"db"}, set()),
            ("importlib_alias", "from importlib import import_module as load\nload('.db')\n", {"db"}, set()),
            ("getattr_priv", "from . import db as d\ngetattr(d, '_raw')()\n", {"db"}, {("ops", "db._raw")}),
            ("var_alias", "from . import db\na = db\na._raw()\n", {"db"}, {("ops", "db._raw")}),
            ("param_shadow", "from . import db as d\ndef f(d):\n    return d._raw()\n", {"db"}, set()),
        )
        for label, src, expected_deps, expected_priv in cases:
            with self.subTest(case=label):
                deps, priv = _analyze_module_source("ops", src, modules)
                self.assertEqual(expected_deps, deps)
                self.assertEqual(expected_priv, priv)


EXPECTED_DESCRIPTOR_SHA256 = "b72bd20fa78fd078b87ad181d7f2af7cdf26a1aa86f561b1589abc257f067115"


class ContractBaselineTests(unittest.TestCase):
    def test_ten_mcp_tools_and_cli_surface(self):
        self.assertEqual(EXPECTED_TOOLS, tuple(sorted(contracts.TOOLS)))
        descriptors = [contracts.TOOLS[name].descriptor() for name in EXPECTED_TOOLS]
        digest = hashlib.sha256(
            json.dumps(descriptors, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        self.assertEqual(EXPECTED_DESCRIPTOR_SHA256, digest)

        with isolated_workspace() as ws:
            help_res = ws.run([str(ws.entry), "--help"])
            self.assertEqual(0, help_res.returncode, help_res.stderr)
            match = re.search(r"\{([^}]+)\}", help_res.stdout)
            self.assertIsNotNone(match, help_res.stdout)
            self.assertEqual(EXPECTED_CLI_COMMANDS, set(match.group(1).split(",")))

            cfg_res = ws.run([str(ws.entry), "print-config"])
            self.assertEqual(0, cfg_res.returncode, cfg_res.stderr)
            normalized_cfg = (
                cfg_res.stdout
                .replace(str(ws.entry), "<ENTRY>")
                .replace(str(ws.state), "<STATE>")
                .replace(str(ws.vault), "<VAULT>")
            )
            section_headers = [
                line for line in normalized_cfg.splitlines()
                if line.startswith(("Codex ", "Antigravity ", "DeepSeek Harness "))
            ]
            self.assertEqual(
                [
                    "Codex command",
                    "Codex TOML",
                    "Antigravity JSON",
                    "DeepSeek Harness YAML (mcpServers-compatible clients)",
                    "DeepSeek Harness native Cordis overlay (cordis.patch.yml)",
                ],
                section_headers,
            )
            self.assertLess(normalized_cfg.index("MEMKB_ROOT"), normalized_cfg.index("MEMKB_VAULT"))

            init_res = ws.run([str(ws.entry), "init"])
            self.assertEqual(0, init_res.returncode, init_res.stderr)

            ws.skill.unlink()
            dry_res = ws.run([str(ws.entry), "install", "--dry-run"])
            self.assertEqual(0, dry_res.returncode, dry_res.stderr)
            dry_lines = dry_res.stdout.splitlines()
            self.assertEqual("SQLite FTS5 trigram: available", dry_lines[0])
            self.assertTrue(any("SKILL.md" in line for line in dry_lines[1:]))

            doc_res = ws.run([str(ws.entry), "doctor"])
            self.assertEqual(0, doc_res.returncode, doc_res.stderr)
            report = json.loads(doc_res.stdout)
            self.assertEqual(
                {
                    "python", "sqlite", "command", "skill", "workspace",
                    "vault", "vault_templates", "kit_assets", "playbook_tools", "databases", "hosts",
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
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.ws = stack.enter_context(isolated_workspace())
        stack.enter_context(patch.dict(os.environ, self.ws.env, clear=True))
        ops.init_workspace()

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
            ops_doctor.doctor()["kit_assets"],
        )

    def test_invalid_kit_metadata_vs_invalid_template_files(self):
        self._write(
            "50-kits/meta-only.md",
            "---\nid: m1\ntitle: M\ntype: kit\nstatus: verified\ntags: [t]\n"
            "updated_at: 2026-12-23\nsummary: s\ntemplate_files: [_assets/kits/a.docx]\n"
            "file_format: [docx]\n---\nbody\n",
        )
        (self.ws.vault / "_assets/kits/a.docx").write_bytes(b"a")
        report = ops_doctor.doctor()["kit_assets"]
        self.assertEqual("attention", report["status"])
        self.assertFalse(report["orphan_scan_incomplete"])
        self.assertNotIn("warning", report)
        self.assertEqual(["50-kits/meta-only.md"], [x["rel_path"] for x in report["invalid_kit_metadata"]])

        self._write(
            "50-kits/bad-files.md",
            "---\nid: m2\ntitle: M2\ntype: kit\nstatus: verified\ntags: [t]\n"
            "updated_at: 2026-12-23\nsummary: s\ntemplate_files: scalar-bad\n---\nbody\n",
        )
        report2 = ops_doctor.doctor()["kit_assets"]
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

        report = ops_doctor.doctor()["kit_assets"]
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
        # 1. Only top-level knowledge dir is a symlink.
        outside_top = self.ws.root / "outside-top"
        outside_top.mkdir()
        top_dir = self.ws.vault / "40-concepts"
        shutil.rmtree(top_dir)
        top_dir.symlink_to(outside_top)
        top_report = ops_doctor.doctor()["kit_assets"]
        self.assertEqual("attention", top_report["status"])
        self.assertTrue(top_report["orphan_scan_incomplete"])
        self.assertEqual(INCOMPLETE_WARNING, top_report["warning"])
        self.assertEqual(
            [("40-concepts", "PATH_BOUNDARY_VIOLATION")],
            [(item["rel_path"], item["code"]) for item in top_report["unreadable_notes"]],
        )
        top_dir.unlink()
        top_dir.mkdir()

        # 2. Only _assets/kits pointing outside _assets/.
        kits_dir = self.ws.vault / "_assets/kits"
        shutil.rmtree(kits_dir)
        kits_outside = self.ws.root / "outside-kits"
        kits_outside.mkdir()
        (kits_outside / "unwalked.docx").write_bytes(b"out")
        kits_dir.symlink_to(kits_outside)
        ext_report = ops_doctor.doctor()["kit_assets"]
        self.assertEqual("attention", ext_report["status"])
        self.assertTrue(ext_report["orphan_scan_incomplete"])
        self.assertEqual(INCOMPLETE_WARNING, ext_report["warning"])
        self.assertEqual([], ext_report["unreadable_notes"])
        self.assertEqual([], ext_report["orphan_assets"])

        # 3. Only _assets/kits pointing to another real dir inside _assets/.
        kits_dir.unlink()
        internal_target = self.ws.vault / "_assets/internal-kits"
        internal_target.mkdir()
        (internal_target / "hidden.docx").write_bytes(b"in")
        kits_dir.symlink_to(internal_target)
        int_report = ops_doctor.doctor()["kit_assets"]
        self.assertEqual("attention", int_report["status"])
        self.assertTrue(int_report["orphan_scan_incomplete"])
        self.assertEqual(INCOMPLETE_WARNING, int_report["warning"])
        self.assertEqual([], int_report["unreadable_notes"])
        self.assertEqual([], int_report["orphan_assets"])

    def test_assets_root_boundary_violation_marks_incomplete(self):
        outside = self.ws.root / "outside-assets"
        outside.mkdir()
        assets_dir = self.ws.vault / "_assets"
        shutil.rmtree(assets_dir)
        assets_dir.symlink_to(outside)

        report = ops_doctor.doctor()["kit_assets"]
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

        report = ops_doctor.doctor()["kit_assets"]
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
        alias_dir = self.ws.vault / "_assets/shared"
        alias_dir.mkdir()
        alias_link = alias_dir / "alias-fail.docx"
        alias_link.symlink_to(target_file)
        self._write(
            "50-kits/stat-kit.md",
            "---\nid: sf1\ntitle: SF\ntype: kit\nstatus: verified\ntags: [t]\n"
            "updated_at: 2026-12-23\nsummary: s\ntemplate_files: [_assets/shared/alias-fail.docx]\n---\nbody\n",
        )

        # 1. os.listdir failure in orphan scan marks incomplete and skips dir.
        real_listdir = os.listdir
        listdir_hits = []

        def fake_listdir(path):
            if Path(path) == target_dir:
                listdir_hits.append(path)
                raise PermissionError(13, "Permission denied", str(path))
            return real_listdir(path)

        with patch("os.listdir", side_effect=fake_listdir):
            report = ops_doctor.doctor()["kit_assets"]
        self.assertTrue(listdir_hits)
        self.assertTrue(report["orphan_scan_incomplete"])
        self.assertEqual(INCOMPLETE_WARNING, report["warning"])
        self.assertNotIn("_assets/kits/unreadable-dir", report["orphan_assets"])

        # 2. Resource inspection stat failure degrades to asset_missing.
        real_stat = os.stat
        resource_stat_hits = []

        def fake_resource_stat(path, *args, **kwargs):
            if isinstance(path, (str, bytes, os.PathLike)) and Path(os.fsdecode(path)) == target_file:
                resource_stat_hits.append(path)
                raise OSError("stat failed")
            return real_stat(path, *args, **kwargs)

        with patch("memkb.kb_resources.os.stat", side_effect=fake_resource_stat):
            res_stat_report = ops_doctor.doctor()["kit_assets"]
        self.assertTrue(resource_stat_hits)
        self.assertEqual(["asset_missing"], res_stat_report["broken_formal_kits"][0]["reasons"])
        self.assertEqual(["_assets/shared/alias-fail.docx"], res_stat_report["broken_formal_kits"][0]["missing_assets"])

        # 3. Reference-collection stat failure only drops inode identity (no false broken kit).
        real_record_inodes = ops_doctor._record_reference_inodes
        ref_stat_hits = []

        def fake_record_inodes(state, asset, *, is_historical):
            def fail_ref_stat(path, *args, **kwargs):
                if isinstance(path, (str, bytes, os.PathLike)) and Path(os.fsdecode(path)) == target_file:
                    ref_stat_hits.append(path)
                    raise OSError("ref stat failed")
                return real_stat(path, *args, **kwargs)

            with patch.object(ops_doctor.os, "stat", side_effect=fail_ref_stat):
                return real_record_inodes(state, asset, is_historical=is_historical)

        with patch.object(ops_doctor, "_record_reference_inodes", side_effect=fake_record_inodes):
            ref_stat_report = ops_doctor.doctor()["kit_assets"]
        self.assertTrue(ref_stat_hits)
        self.assertEqual([], ref_stat_report["broken_formal_kits"])
        # Because alias path differs from target_file path, losing inode exposes target_file as orphan.
        self.assertIn("_assets/kits/stat-fail.docx", ref_stat_report["orphan_assets"])

        # 4. Orphan-scan lstat failure falls back to path matching (inode unavailable).
        real_lstat = Path.lstat
        lstat_hits = []

        def fake_lstat(self_path, *args, **kwargs):
            if self_path == target_file:
                lstat_hits.append(self_path)
                raise OSError("lstat failed")
            return real_lstat(self_path, *args, **kwargs)

        with patch.object(Path, "lstat", fake_lstat):
            lstat_report = ops_doctor.doctor()["kit_assets"]
        self.assertTrue(lstat_hits)
        self.assertEqual([], lstat_report["broken_formal_kits"])
        self.assertIn("_assets/kits/stat-fail.docx", lstat_report["orphan_assets"])


if __name__ == "__main__":
    unittest.main()
