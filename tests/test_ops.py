"""Workspace initialization, Vault assets, installation and AT-15 foundations."""

import io
import json
import os
import re
import selectors
import shlex
import shutil
import sqlite3
import subprocess
import sys
import unittest
from contextlib import ExitStack, closing, contextmanager, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from unicodedata import normalize
from uuid import UUID

from helpers import REPO, WorkspaceFixture, isolated_workspace, snapshot_paths
from memkb import cli as memkb_cli
from memkb import kb_draft, ops, ops_hosts, runtime


KNOWLEDGE_DIRECTORIES = ("00-inbox", "10-research", "20-decisions", "30-playbooks", "40-concepts", "50-kits", "60-cases")
NOTE_TYPES = ("research", "decision", "playbook", "concept", "kit", "case")
REQUIRED_PROPERTIES = ("id", "title", "type", "status", "tags", "updated_at", "summary")
KIT_PROPERTIES = ("template_files", "file_format", "template_version")
VAULT_ASSETS = ("INDEX.md", "治理看板.base", *(f"_templates/{kind}.md" for kind in NOTE_TYPES))


def _v10_asset(name):
    return (REPO / "tests/fixtures" / f"v1.0.0-{name}").read_bytes()


class VaultAssetTests(unittest.TestCase):
    def test_templates_have_blank_ids_and_matching_draft_metadata(self):
        for kind in NOTE_TYPES:
            with self.subTest(kind=kind):
                template = (REPO / f"assets/vault/_templates/{kind}.md").read_text(encoding="utf-8")
                first_line, metadata, body = template.split("---\n", 2)
                properties = dict(line.split(": ", 1) for line in metadata.splitlines())
                expected_props = set(REQUIRED_PROPERTIES) | (set(KIT_PROPERTIES) if kind == "kit" else set())
                if kind == "case":
                    expected_props.add("sources")
                    self.assertEqual("[]", properties["sources"])
                    self.assertEqual(["背景与目标", "具体做法", "结果与证据", "经验与启示"],
                                     re.findall(r"^## (.+)$", body, re.M))
                self.assertNotIn("invocation_mode", properties)
                self.assertEqual("", first_line)
                self.assertEqual(expected_props, set(properties))
                self.assertEqual('""', properties["id"])
                self.assertEqual("draft", properties["status"])
                self.assertEqual(kind, properties["type"])
                self.assertIn("# {{title}}", body)

    def test_base_declares_markdown_only_and_the_five_view_contracts(self):
        base = (REPO / "assets/vault/治理看板.base").read_text(encoding="utf-8")
        header, *blocks = base.split("  - type: table\n")
        views = {re.search(r"^    name: (.+)$", block, re.M)[1]: block for block in blocks}
        self.assertEqual(5, len(blocks))
        self.assertEqual({"待审草稿", "缺元数据待整理", "已废弃归档", "复用模板", "案例库"}, set(views))
        drafts, missing = views["待审草稿"], views["缺元数据待整理"]
        archived, kits, cases = views["已废弃归档"], views["复用模板"], views["案例库"]
        self.assertEqual(["60-cases"], re.findall(r'file.inFolder\("([^"]+)"\)', cases))
        self.assertIn("name: 案例库", cases)
        self.assertIn('note.status == "verified"', cases)
        self.assertIn('if(note.status.isType("boolean"), "boolean", note.status).isEmpty()', cases)
        self.assertNotIn("deprecated", cases)
        self.assertNotIn("60-cases", kits)
        self.assertNotIn("invocation_mode", base)
        self.assertIn("sort:\n      - property: note.updated_at\n        direction: DESC", cases)
        self.assertEqual(["file.name", "note.title", "note.status", "note.tags", "note.updated_at", "note.summary"],
                         re.findall(r"^      - ([\w.]+)$", cases, re.M))
        self.assertIn("""filters: 'file.ext == "md"'""", header)
        self.assertIn("name: 待审草稿", drafts)
        self.assertIn("name: 缺元数据待整理", missing)
        self.assertIn("name: 已废弃归档", archived)
        self.assertIn("name: 复用模板", kits)
        for view in (drafts, missing, archived):
            for directory in KNOWLEDGE_DIRECTORIES[1:]:
                self.assertIn(f'file.inFolder("{directory}")', view)
            self.assertNotIn("_templates", view)
        self.assertIn('file.inFolder("00-inbox")', drafts)
        self.assertIn('note.status == "draft"', drafts)
        self.assertIn("sort:\n      - property: note.updated_at\n        direction: DESC", drafts)
        self.assertNotIn("00-inbox", missing)
        self.assertIn('note.status != "deprecated"', missing)
        for field in REQUIRED_PROPERTIES:
            self.assertIn(
                f'if(note.{field}.isType("boolean"), "boolean", note.{field}).isEmpty()', missing
            )
            self.assertIn(f"      - note.{field}\n", missing)
        self.assertIn('if(note.template_files.isType("boolean"), "boolean", note.template_files).isEmpty()', missing)
        self.assertIn("      - note.template_files\n", missing)
        self.assertNotIn("00-inbox", archived)
        self.assertIn('note.status == "deprecated"', archived)
        self.assertIn('file.inFolder("50-kits")', kits)
        self.assertIn('note.status != "deprecated"', kits)
        self.assertNotIn("00-inbox", kits)
        self.assertIn("sort:\n      - property: note.updated_at\n        direction: DESC", kits)


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.fixture = self.enter_workspace()
        self.external_before = snapshot_paths(*self.fixture.external_paths)
        self.addCleanup(self.assert_external_untouched)

    def enter_workspace(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        workspace = stack.enter_context(isolated_workspace())
        stack.enter_context(patch.dict(os.environ, workspace.env, clear=True))
        return workspace

    def assert_external_untouched(self):
        for path in self.fixture.external_paths:
            self.assertIn(self.fixture.root, path.resolve().parents)
        self.assertEqual(self.external_before, snapshot_paths(*self.fixture.external_paths))

    def assert_cli_success(self, result):
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("Vault ready:", result.stdout)

    def assert_rejected(self, code):
        fixture = self.fixture
        before = snapshot_paths(fixture.root)
        with (
            patch("pathlib.Path.mkdir") as mkdir,
            patch("sqlite3.connect") as connect,
            patch("subprocess.run") as run,
            patch("memkb.ops.atomic_create_text") as create,
            patch("memkb.ops.publish_workspace_config") as publish,
        ):
            with self.assertRaises(runtime.MemKBError) as raised:
                ops.init_workspace()
            self.assertEqual(code, raised.exception.code)
            mkdir.assert_not_called()
            connect.assert_not_called()
            run.assert_not_called()
            create.assert_not_called()
            publish.assert_not_called()
        result = fixture.init(env=dict(os.environ))
        self.assertNotEqual(0, result.returncode)
        self.assertEqual("", result.stdout)
        self.assertTrue(result.stderr.startswith(f"{code}:"), result.stderr)
        self.assertEqual(before, snapshot_paths(fixture.root))

    def read_config(self):
        return json.loads((self.fixture.state / "config.json").read_text(encoding="utf-8"))

    def assert_vault_skeleton(self):
        vault = self.fixture.vault
        self.assertEqual(
            {".git", ".gitignore", "_assets", "_templates", "INDEX.md", "治理看板.base", *KNOWLEDGE_DIRECTORIES},
            {child.name for child in vault.iterdir()},
        )
        for directory in KNOWLEDGE_DIRECTORIES:
            self.assertEqual([".gitkeep"], [path.name for path in (vault / directory).iterdir()])
            self.assertEqual(b"", (vault / directory / ".gitkeep").read_bytes())
        self.assertEqual(["kits"], [path.name for path in (vault / "_assets").iterdir()])
        self.assertEqual([".gitkeep"], [path.name for path in (vault / "_assets/kits").iterdir()])
        self.assertEqual(b"", (vault / "_assets/kits/.gitkeep").read_bytes())
        self.assertEqual({f"{kind}.md" for kind in NOTE_TYPES},
                         {path.name for path in (vault / "_templates").iterdir()})
        for name in VAULT_ASSETS:
            self.assertEqual((REPO / "assets/vault" / name).read_bytes(), (vault / name).read_bytes())

    def test_state_and_vault_precedence_and_legacy_variable(self):
        fixture = self.fixture
        legacy = fixture.root / "legacy"
        legacy.mkdir()
        (legacy / "keep").write_text("untouched", encoding="utf-8")
        before = snapshot_paths(fixture.root)
        paths = runtime.resolve_runtime_paths()
        self.assertEqual((fixture.state, fixture.vault), (paths.state_root, paths.vault_root))

        with patch.dict(os.environ, {"PA_SHARED_PREF_ROOT": str(legacy)}):
            del os.environ["MEMKB_ROOT"]
            del os.environ["MEMKB_VAULT"]
            paths = runtime.resolve_runtime_paths()
            self.assertEqual(fixture.home / ".memkb", paths.state_root)
            self.assertEqual(fixture.home / "Documents/AgentKB", paths.vault_root)
        self.assertEqual(before, snapshot_paths(fixture.root))

        self.assert_cli_success(fixture.init())
        before = snapshot_paths(fixture.root)
        del os.environ["MEMKB_VAULT"]
        paths = runtime.resolve_runtime_paths()
        self.assertEqual(fixture.vault, paths.vault_root)
        self.assertEqual(before, snapshot_paths(fixture.root))

    def test_cli_default_roots_with_only_legacy_variable(self):
        fixture = self.fixture
        legacy = fixture.root / "legacy"
        legacy.mkdir()
        (legacy / "keep").write_text("untouched", encoding="utf-8")
        before = snapshot_paths(legacy)
        env = dict(fixture.env, PA_SHARED_PREF_ROOT=str(legacy))
        del env["MEMKB_ROOT"]
        del env["MEMKB_VAULT"]
        self.assert_cli_success(fixture.init(env=env))
        self.assertTrue((fixture.home / ".memkb/config.json").is_file())
        self.assertTrue((fixture.home / "Documents/AgentKB/.git").is_dir())
        self.assertEqual(before, snapshot_paths(legacy))

    def test_vault_availability_is_not_required_for_path_resolution(self):
        fixture = self.fixture
        self.assert_cli_success(fixture.init())
        del os.environ["MEMKB_VAULT"]
        moved = fixture.root / "moved-vault"
        fixture.vault.rename(moved)
        paths = runtime.resolve_runtime_paths()
        self.assertFalse(paths.vault_root.exists())
        self.assertEqual(fixture.state, paths.state_root)
        self.assertIsNotNone(paths.config)
        moved.rename(fixture.vault)
        try:
            fixture.vault.chmod(0)
            self.assertEqual(fixture.state, runtime.resolve_runtime_paths().state_root)
        finally:
            fixture.vault.chmod(0o700)

    def test_conflicting_binding_with_existing_and_missing_vault(self):
        fixture = self.fixture
        self.assert_cli_success(fixture.init())
        config = self.read_config()
        other = fixture.root / "other"
        os.environ["MEMKB_VAULT"] = str(other)
        for exists in (False, True):
            with self.subTest(exists=exists):
                if exists:
                    other.mkdir()
                    (other / "owner.md").write_text("preserved", encoding="utf-8")
                with self.assertRaises(runtime.MemKBError) as raised:
                    runtime.resolve_runtime_paths()
                self.assertEqual("CONFIG_CONFLICT", raised.exception.code)
                self.assert_rejected("CONFIG_CONFLICT")
                self.assertEqual(config, self.read_config())

    def test_unsupported_schema_and_malformed_config_have_no_writes(self):
        fixture = self.fixture
        self.assert_cli_success(fixture.init())
        config = self.read_config()
        path = fixture.state / "config.json"
        path.write_text(json.dumps(dict(config, schema_version=2)), encoding="utf-8")
        self.assert_rejected("UNSUPPORTED_SCHEMA_VERSION")
        malformed = (
            "{broken",
            json.dumps(dict(config, schema_version=True)),
            json.dumps(dict(config, vault_path="relative")),
            json.dumps(dict(config, vault_id="unknown")),
            "[" * 5000 + "]" * 5000,
        )
        for index, value in enumerate(malformed):
            with self.subTest(case=index):
                path.write_text(value, encoding="utf-8")
                self.assert_rejected("INVALID_CONFIG")

    def test_overlapping_roots_and_directory_symbolic_link_are_rejected(self):
        fixture = self.fixture
        for state, vault in (
            (fixture.state, fixture.state),
            (fixture.state, fixture.state / "inside"),
            (fixture.vault / "inside", fixture.vault),
        ):
            with self.subTest(state=state, vault=vault):
                os.environ.update(MEMKB_ROOT=str(state), MEMKB_VAULT=str(vault))
                self.assert_rejected("PATH_BOUNDARY_VIOLATION")
        fixture.vault.mkdir()
        alias = fixture.root / "alias"
        alias.symlink_to(fixture.vault)
        os.environ.update(MEMKB_ROOT=str(alias / "inside"), MEMKB_VAULT=str(fixture.vault))
        self.assert_rejected("PATH_BOUNDARY_VIOLATION")

    def test_sibling_directory_with_shared_prefix_is_allowed(self):
        fixture = self.fixture
        vault = fixture.root / "state-vault"
        os.environ["MEMKB_VAULT"] = str(vault)
        self.assert_cli_success(fixture.init(env=dict(os.environ)))
        self.assertEqual(str(vault), self.read_config()["vault_path"])

    def test_case_aliases_follow_volume_behavior_before_writes(self):
        fixture = self.fixture
        probe = fixture.root / "CaseProbe"
        probe.mkdir()
        os.environ.update(
            MEMKB_ROOT=str(fixture.root / "CaseState"),
            MEMKB_VAULT=str(fixture.root / "casestate"),
        )
        if probe.with_name("caseprobe").exists():
            self.assert_rejected("PATH_BOUNDARY_VIOLATION")
            os.environ["MEMKB_VAULT"] += "/inside"
            self.assert_rejected("PATH_BOUNDARY_VIOLATION")
        else:
            paths = runtime.resolve_runtime_paths()
            self.assertNotEqual(paths.state_root, paths.vault_root)

    def test_normalization_aliases_follow_volume_behavior_before_writes(self):
        fixture = self.fixture
        probe = fixture.root / "probecafé"
        probe.mkdir()
        composed = "café"
        decomposed = normalize("NFD", composed)
        os.environ.update(
            MEMKB_ROOT=str(fixture.root / composed),
            MEMKB_VAULT=str(fixture.root / decomposed),
        )
        if probe.with_name(normalize("NFD", probe.name)).exists():
            self.assert_rejected("PATH_BOUNDARY_VIOLATION")
        else:
            paths = runtime.resolve_runtime_paths()
            self.assertNotEqual(paths.state_root, paths.vault_root)

    def test_state_and_git_target_symbolic_links_cannot_escape(self):
        fixture = self.fixture
        fixture.state.mkdir()
        fixture.vault.mkdir()
        outside = fixture.root / "outside"
        outside.mkdir()
        (outside / "secret").write_text("fixture content", encoding="utf-8")

        for path in (
            fixture.state / "config.json",
            fixture.vault / ".gitignore",
            fixture.vault / ".git",
        ):
            for target in (outside / "secret", outside / "missing", outside):
                with self.subTest(path=path, target=target):
                    path.symlink_to(target)
                    self.assert_rejected("PATH_BOUNDARY_VIOLATION")
                    path.unlink()

        git_pointer = fixture.vault / ".git"
        git_pointer.write_text(f"gitdir: {outside}\n", encoding="utf-8")
        self.assert_rejected("PATH_BOUNDARY_VIOLATION")

    def test_empty_git_markers_are_rejected_before_writes(self):
        fixture = self.fixture
        fixture.vault.mkdir()
        git = fixture.vault / ".git"
        git.mkdir()
        self.assert_rejected("INVALID_CONFIG")
        head = git / "HEAD"
        head.write_text("ref: refs/heads/main\n", encoding="utf-8")
        objects = git / "objects"
        objects.mkdir()
        self.assert_rejected("INVALID_CONFIG")
        objects.rmdir()
        head.unlink()
        git.rmdir()
        (fixture.vault / "empty-metadata").mkdir()
        git.write_text("gitdir: empty-metadata\n", encoding="utf-8")
        self.assert_rejected("INVALID_CONFIG")
        git.write_text("gitdir: " + "a" * 4096 + "\n", encoding="utf-8")
        self.assert_rejected("INVALID_CONFIG")

    def test_vault_reads_and_draft_targets_cannot_escape(self):
        fixture = self.fixture
        fixture.vault.mkdir()
        paths = runtime.resolve_runtime_paths()
        outside = fixture.root / "outside"
        outside.mkdir()
        (outside / "note.md").write_text("fixture", encoding="utf-8")
        (fixture.vault / "escape").symlink_to(outside)
        before = snapshot_paths(fixture.root)
        for path in ("escape/note.md", "../outside/note.md", "."):
            with self.subTest(path=path), self.assertRaises(runtime.MemKBError) as raised:
                runtime.resolve_vault_path(paths, path)
            self.assertEqual("PATH_BOUNDARY_VIOLATION", raised.exception.code)
        self.assertEqual(
            fixture.vault / "00-inbox/new.md",
            runtime.resolve_vault_path(paths, "00-inbox/new.md", within_inbox=True),
        )
        with self.assertRaises(runtime.MemKBError) as raised:
            runtime.resolve_vault_path(paths, "10-research/new.md", within_inbox=True)
        self.assertEqual("PATH_BOUNDARY_VIOLATION", raised.exception.code)
        self.assertEqual(before, snapshot_paths(fixture.root))

        (fixture.vault / "00-inbox").symlink_to(outside)
        with self.assertRaises(runtime.MemKBError) as raised:
            runtime.resolve_vault_path(paths, "00-inbox/note.md", within_inbox=True)
        self.assertEqual("PATH_BOUNDARY_VIOLATION", raised.exception.code)

    def test_module_first_init_and_soft_link_rerun_preserve_workspace(self):
        fixture = self.fixture
        module = fixture.run([sys.executable, "-B", "-m", "memkb", "init"], cwd=REPO)
        self.assert_cli_success(module)
        config = self.read_config()
        self.assertEqual(
            {"schema_version", "vault_id", "vault_path", "template_version", "created_at", "updated_at"},
            set(config),
        )
        self.assertEqual(1, config["schema_version"])
        self.assertEqual("1.4.0", config["template_version"])
        self.assertEqual(str(fixture.vault), config["vault_path"])
        self.assertTrue(config["vault_id"].startswith("vault-"))
        self.assertEqual(4, UUID(config["vault_id"][6:]).version)
        self.assertEqual(config["created_at"], config["updated_at"])
        stamp = datetime.fromisoformat(config["created_at"].replace("Z", "+00:00"))
        self.assertEqual(timezone.utc.utcoffset(stamp), stamp.utcoffset())
        self.assertEqual(["config.json"], sorted(path.name for path in fixture.state.iterdir()))
        self.assertTrue((fixture.vault / ".git").is_dir())
        ignored = fixture.vault / ".gitignore"
        self.assertIn(".obsidian/workspace.json", ignored.read_text(encoding="utf-8"))
        commits = fixture.git("rev-list", "--all")
        self.assertEqual((0, ""), (commits.returncode, commits.stdout), commits.stderr)
        self.assert_vault_skeleton()

        ignored.write_text("private.md\n", encoding="utf-8")
        note = fixture.vault / "owner.md"
        note.write_text("preserve note", encoding="utf-8")
        for args in (("add", "owner.md", ".gitignore"), ("commit", "-m", "User history")):
            finished = fixture.git(*args)
            self.assertEqual(0, finished.returncode, finished.stderr)
        alias = fixture.root / "vault-alias"
        alias.symlink_to(fixture.vault)
        foreign = fixture.root / "foreign"
        foreign.mkdir()
        (foreign / "memkb.py").write_text("raise RuntimeError('foreign module')\n", encoding="utf-8")
        (foreign / "sitecustomize.py").write_text(
            f"open({str(foreign / 'loaded')!r}, 'w').close()\n", encoding="utf-8"
        )
        before = snapshot_paths(fixture.root)
        self.assert_cli_success(
            fixture.init(env=dict(fixture.env, MEMKB_VAULT=str(alias), PYTHONPATH=str(foreign)))
        )
        self.assertEqual(before, snapshot_paths(fixture.root))
        self.assertEqual(config, self.read_config())

    def test_soft_link_also_delivers_the_full_skeleton_on_first_init(self):
        self.assert_cli_success(self.fixture.init())
        self.assert_vault_skeleton()
        commits = self.fixture.git("rev-list", "--all")
        self.assertEqual((0, ""), (commits.returncode, commits.stdout), commits.stderr)

    def test_existing_story_1_1_layout_only_gets_missing_files(self):
        fixture = self.fixture
        fixture.state.mkdir()
        fixture.vault.mkdir()
        self.assertEqual(0, fixture.git("init", "--quiet", "--template=").returncode)
        runtime.publish_workspace_config(runtime.resolve_runtime_paths())
        preserved = [fixture.state / "config.json", fixture.vault / ".git"]
        for name in (".gitignore", "INDEX.md", "治理看板.base", "_templates/research.md",
                     "00-inbox/.gitkeep", "20-decisions/owner.md"):
            path = fixture.vault / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(f"用户内容 {name}", encoding="utf-8")
            preserved.append(path)
        for args in (("add", "."), ("commit", "-m", "Original Vault history")):
            finished = fixture.git(*args)
            self.assertEqual(0, finished.returncode, finished.stderr)
        before = snapshot_paths(*preserved)
        self.assert_cli_success(fixture.init())
        self.assertEqual(before, snapshot_paths(*preserved))
        for name in ("_templates/decision.md", "_templates/playbook.md", "_templates/concept.md"):
            self.assertEqual((REPO / "assets/vault" / name).read_bytes(),
                             (fixture.vault / name).read_bytes())
        for name in KNOWLEDGE_DIRECTORIES[1:]:
            self.assertEqual(b"", (fixture.vault / name / ".gitkeep").read_bytes())

        delivered = fixture.vault / "_templates/decision.md"
        original = delivered.read_bytes()
        delivered.unlink()
        self.assert_cli_success(fixture.init())
        self.assertEqual(original, delivered.read_bytes())
        self.assertEqual(before, snapshot_paths(*preserved))

        before = snapshot_paths(fixture.root)
        self.assert_cli_success(fixture.init())
        self.assertEqual(before, snapshot_paths(fixture.root))

    def test_vault_scaffold_escapes_are_rejected_before_any_write(self):
        fixture = self.fixture
        fixture.vault.mkdir()
        outside = fixture.root / "outside"
        outside.mkdir()
        external_file = outside / "external.md"
        external_file.write_text("preserve external content", encoding="utf-8")
        targets = (
            *((directory, outside) for directory in (*KNOWLEDGE_DIRECTORIES, "_templates")),
            *((f"{directory}/.gitkeep", external_file) for directory in KNOWLEDGE_DIRECTORIES),
            *((asset, outside / "missing") for asset in VAULT_ASSETS),
        )
        for name, destination in targets:
            with self.subTest(name=name):
                target = fixture.vault / name
                target.parent.mkdir(exist_ok=True)
                target.symlink_to(destination)
                self.assert_rejected("PATH_BOUNDARY_VIOLATION")
                target.unlink()

    def test_vault_scaffold_bad_file_types_are_rejected_before_any_write(self):
        vault = self.fixture.vault
        vault.mkdir()
        (vault / "_templates").write_text("not a directory", encoding="utf-8")
        self.assert_rejected("PATH_BOUNDARY_VIOLATION")
        (vault / "_templates").unlink()
        (vault / "治理看板.base").mkdir()
        self.assert_rejected("PATH_BOUNDARY_VIOLATION")

    def test_vault_scaffold_refuses_managed_directory_aliases_inside_vault(self):
        fixture = self.fixture
        fixture.vault.mkdir()
        self.assertEqual(0, fixture.git("init", "--quiet", "--template=").returncode)
        (fixture.vault / "10-research").mkdir()
        for name, target in (("00-inbox", "10-research"), ("_templates", ".git")):
            with self.subTest(name=name):
                path = fixture.vault / name
                path.symlink_to(fixture.vault / target)
                self.assert_rejected("PATH_BOUNDARY_VIOLATION")
                path.unlink()

    def test_vault_scaffold_is_rechecked_after_lock(self):
        fixture = self.fixture
        fixture.state.mkdir()
        fixture.vault.mkdir()
        outside = fixture.root / "outside.md"
        outside.write_text("external", encoding="utf-8")
        expected = {}

        @contextmanager
        def change_vault_after_lock(path):
            with runtime.lock_directory(path) as descriptor:
                (fixture.vault / "治理看板.base").symlink_to(outside)
                expected.update(snapshot_paths(fixture.root))
                yield descriptor

        with patch("memkb.ops.lock_directory", change_vault_after_lock):
            with self.assertRaises(runtime.MemKBError) as raised:
                ops.init_workspace()
        self.assertEqual("PATH_BOUNDARY_VIOLATION", raised.exception.code)
        self.assertEqual(expected, snapshot_paths(fixture.root))

    def test_failed_template_publication_can_be_retried(self):
        fixture = self.fixture
        real_link = os.link

        def fail_one_template(source, destination, **options):
            if destination == "decision.md":
                raise OSError("fixture publication failure")
            return real_link(source, destination, **options)

        with patch("memkb.runtime.os.link", side_effect=fail_one_template):
            with self.assertRaises(runtime.MemKBError) as raised:
                ops.init_workspace()
        self.assertEqual("INIT_FAILED", raised.exception.code)
        self.assertFalse((fixture.state / "config.json").exists())
        templates = fixture.vault / "_templates"
        self.assertEqual(["research.md"], [path.name for path in templates.iterdir()])
        before = snapshot_paths(templates / "research.md", fixture.vault / ".git")
        self.assert_cli_success(fixture.init())
        self.assert_vault_skeleton()
        self.assertEqual(before, snapshot_paths(templates / "research.md", fixture.vault / ".git"))

    def test_template_parent_replaced_after_preflight_cannot_redirect_writes(self):
        fixture = self.fixture
        self.assert_cli_success(fixture.init())
        templates = fixture.vault / "_templates"
        (templates / "research.md").unlink()
        outside = fixture.root / "outside"
        outside.mkdir()
        (outside / "user.md").write_text("external", encoding="utf-8")
        expected = {}
        real_open = os.open

        def replace_before_open(path, flags, mode=0o777, *, dir_fd=None):
            if path == "_templates" and dir_fd is not None:
                templates.rename(fixture.vault / "original-templates")
                templates.symlink_to(outside)
                expected.update(snapshot_paths(fixture.root))
            return real_open(path, flags, mode, dir_fd=dir_fd)

        with patch("memkb.runtime.os.open", side_effect=replace_before_open):
            with self.assertRaises(runtime.MemKBError) as raised:
                ops.init_workspace()
        self.assertEqual("PATH_BOUNDARY_VIOLATION", raised.exception.code)
        self.assertEqual(expected, snapshot_paths(fixture.root))

    def test_git_initialization_ignores_external_git_settings_and_template(self):
        fixture = self.fixture
        outside = fixture.root / "outside"
        template = outside / "template"
        template.mkdir(parents=True)
        (template / "foreign-file").write_text("fixture", encoding="utf-8")
        config = outside / "gitconfig"
        config.write_text(f"[init]\n  templateDir = {template}\n", encoding="utf-8")
        before = snapshot_paths(outside)
        env = dict(
            fixture.env,
            GIT_DIR=str(outside / "redirected"),
            GIT_WORK_TREE=str(outside),
            GIT_COMMON_DIR=str(outside / "common"),
            GIT_TEMPLATE_DIR=str(template),
            GIT_CONFIG_GLOBAL=str(config),
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="core.bare",
            GIT_CONFIG_VALUE_0="true",
        )
        self.assert_cli_success(fixture.init(env=env))
        self.assertTrue((fixture.vault / ".git/config").is_file())
        self.assertFalse((fixture.vault / ".git/foreign-file").exists())
        self.assertEqual(before, snapshot_paths(outside))
        result = fixture.git("rev-parse", "--is-bare-repository")
        self.assertEqual((0, "false"), (result.returncode, result.stdout.strip()), result.stderr)

    def test_git_and_config_publication_failure_allow_retry(self):
        fixture = self.fixture
        fixture.vault.mkdir()
        note = fixture.vault / "owner.md"
        note.write_text("preserve note", encoding="utf-8")

        def fail_git(arguments, **kwargs):
            (Path(kwargs["cwd"]) / ".git").mkdir()
            raise subprocess.CalledProcessError(1, arguments, stderr="fixture Git failure")

        with patch("memkb.ops.subprocess.run", side_effect=fail_git):
            with self.assertRaises(runtime.MemKBError) as raised:
                ops.init_workspace()
        self.assertEqual("GIT_INIT_FAILED", raised.exception.code)
        self.assertEqual([note], list(fixture.vault.iterdir()))
        self.assertFalse((fixture.state / "config.json").exists())

        real_link = os.link

        def fail_config(source, destination, **options):
            if destination == "config.json":
                raise OSError("fixture publication failure")
            return real_link(source, destination, **options)

        with patch("memkb.runtime.os.link", side_effect=fail_config):
            with self.assertRaises(runtime.MemKBError) as raised:
                ops.init_workspace()
        self.assertEqual("INIT_FAILED", raised.exception.code)
        self.assertEqual([], list(fixture.state.iterdir()))
        displays = {fixture.vault / "INDEX.md", fixture.vault / "治理看板.base"}
        for asset in displays:
            self.assertFalse(asset.exists())
        before = snapshot_paths(fixture.vault)
        self.assert_cli_success(fixture.init())
        after = snapshot_paths(fixture.vault)
        self.assertEqual(displays, after.keys() - before.keys())
        for asset in displays:
            self.assertEqual((REPO / "assets/vault" / asset.name).read_bytes(), asset.read_bytes())
            after.pop(asset)
        # Publishing the two displays updates the Vault directory mtime only.
        mode, _, inode, contents = before.pop(fixture.vault)
        post_mode, _, post_inode, post_contents = after.pop(fixture.vault)
        self.assertEqual((mode, inode, contents), (post_mode, post_inode, post_contents))
        self.assertEqual(before, after)
        self.assertEqual(str(fixture.vault), self.read_config()["vault_path"])

    def test_competing_init_does_not_create_the_losing_vault(self):
        fixture = self.fixture
        fixture.state.mkdir()
        other = fixture.root / "other"
        script = """
import sys
from contextlib import contextmanager

sys.path.insert(0, sys.argv[1])
from memkb import ops
from memkb.cli import main

lock_directory = ops.lock_directory

@contextmanager
def report_preflight(path):
    print("preflight complete", flush=True)
    with lock_directory(path) as descriptor:
        yield descriptor

ops.lock_directory = report_preflight
raise SystemExit(main(["init"]))
"""
        processes = []
        try:
            with runtime.lock_directory(fixture.state), selectors.DefaultSelector() as ready:
                for vault in (fixture.vault, other):
                    process = subprocess.Popen(
                        [sys.executable, "-I", "-B", "-c", script, str(REPO)],
                        cwd=fixture.working_directory,
                        env=dict(fixture.env, MEMKB_VAULT=str(vault)),
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    processes.append((vault, process))
                    ready.register(process.stdout, selectors.EVENT_READ)
                while ready.get_map():
                    events = ready.select(timeout=10)
                    self.assertTrue(events, "Both init processes must reach the state lock")
                    for key, _ in events:
                        self.assertEqual("preflight complete", key.fileobj.readline().strip())
                        ready.unregister(key.fileobj)
            outcomes = {}
            for vault, process in processes:
                output, errors = process.communicate(timeout=20)
                self.assertIn(process.returncode, (0, 1), errors)
                if process.returncode == 1:
                    self.assertIn("CONFIG_CONFLICT:", errors)
                    self.assertFalse(vault.exists())
                else:
                    self.assertIn("Vault ready:", output)
                    self.assertTrue((vault / ".git").is_dir())
                    self.assertEqual(str(vault), self.read_config()["vault_path"])
                outcomes[vault] = process.returncode
            self.assertEqual([0, 1], sorted(outcomes.values()))
        finally:
            for _, process in processes:
                if process.poll() is None:
                    process.kill()
                process.communicate()

    def test_state_symlink_retarget_under_lock_rejects_before_vault_writes(self):
        fixture = self.fixture
        fixture.state.mkdir()
        other = fixture.root / "other-state"
        other.mkdir()
        alias = fixture.root / "state-alias"
        alias.symlink_to(fixture.state)
        os.environ["MEMKB_ROOT"] = str(alias)
        expected = {}

        @contextmanager
        def retarget_after_lock(path):
            with runtime.lock_directory(path) as descriptor:
                alias.unlink()
                alias.symlink_to(other)
                expected.update(snapshot_paths(fixture.root))
                yield descriptor

        with patch("memkb.ops.lock_directory", retarget_after_lock):
            with self.assertRaises(runtime.MemKBError) as raised:
                ops.init_workspace()
        self.assertEqual("PATH_BOUNDARY_VIOLATION", raised.exception.code)
        self.assertEqual(expected, snapshot_paths(fixture.root))

    def test_invalid_cli_command_returns_nonzero_without_writes(self):
        fixture = self.fixture
        before = snapshot_paths(fixture.root)
        result = fixture.run([str(fixture.entry), "unknown"])
        self.assertNotEqual(0, result.returncode)
        self.assertIn("invalid choice", result.stderr)
        self.assertEqual(before, snapshot_paths(fixture.root))

    def test_imports_do_not_touch_workspace_or_start_commands(self):
        fixture = self.fixture
        fixture.vault.mkdir()
        before = snapshot_paths(fixture.root, REPO / "memkb")
        script = """
import importlib
import os
import sys

vault = os.path.realpath(os.environ["MEMKB_VAULT"])
forbidden = {
    "os.mkdir", "os.remove", "os.rename", "os.link", "os.symlink",
    "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "sqlite3.connect",
}

def check(event, args):
    if event in forbidden:
        raise AssertionError((event, args))
    if event == "open" and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC):
        raise AssertionError((event, args))
    if event in {"open", "os.listdir", "os.scandir"} and isinstance(args[0], (str, bytes)):
        given = os.path.realpath(os.fsdecode(args[0]))
        if given == vault or given.startswith(vault + os.sep):
            raise AssertionError((event, args))

sys.addaudithook(check)
sys.path.insert(0, sys.argv[1])
for module in sys.argv[2:]:
    importlib.import_module(module)
"""
        nested_modules = [
            path.relative_to(REPO / "memkb").as_posix()
            for path in (REPO / "memkb").rglob("*.py")
            if path.parent != REPO / "memkb"
        ]
        self.assertEqual([], nested_modules)
        modules = sorted(
            "memkb" if path.stem == "__init__" else f"memkb.{path.stem}"
            for path in (REPO / "memkb").glob("*.py")
        )
        required = {
            "memkb", "memkb.__main__", "memkb.cli", "memkb.contracts",
            "memkb.db", "memkb.kb_draft", "memkb.kb_parser", "memkb.kb_store",
            "memkb.mcp_server", "memkb.ops", "memkb.pref_store", "memkb.runtime",
        }
        self.assertTrue(required.issubset(modules), sorted(required - set(modules)))
        result = fixture.run([sys.executable, "-I", "-B", "-c", script, str(REPO), *modules])
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(before, snapshot_paths(fixture.root, REPO / "memkb"))


class InstallationTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        tmp = stack.enter_context(TemporaryDirectory(prefix="memkb-install-"))
        self.fixture = WorkspaceFixture(Path(tmp) / "paths with spaces")
        stack.enter_context(patch.dict(os.environ, self.fixture.env, clear=True))
        self.fixture.entry.unlink()
        self.fixture.skill.unlink()

    def install(self, *arguments, env=None):
        return self.fixture.run([str(REPO / "scripts/install.sh"), *arguments], env=env)

    def cli(self, *arguments, env=None):
        command = self.fixture.entry if self.fixture.entry.exists() else REPO / "bin/memkb"
        result = self.fixture.run([str(command), *arguments], env=env)
        self.assertEqual(0, result.returncode, result.stderr)
        return result.stdout

    def config_sections(self):
        printed = self.cli("print-config")
        _, command, toml, agy, generic, cordis = re.split(
            r"(?m)^(?:Codex command|Codex TOML|Antigravity JSON|DeepSeek Harness [^\n]*)\n", printed,
        )
        fragments = {
            "Codex": toml, "Antigravity": agy, "DeepSeek Harness": cordis,
        }
        return shlex.split(command), fragments, generic

    def test_at_14_first_install_rerun_print_config_and_three_hosts_are_read_only(self):
        ws = self.fixture
        before = snapshot_paths(ws.root, REPO / "memkb")
        hosts_before = snapshot_paths(*ws.hosts.values())
        preview = self.install("--dry-run")
        self.assertEqual(0, preview.returncode, preview.stderr)
        self.assertIn(f"link    {ws.entry}", preview.stdout)
        self.assertIn(f"create  {ws.skill}", preview.stdout)
        self.assertIn(f"create  {ws.state / 'config.json'}", preview.stdout)
        self.assertEqual(before, snapshot_paths(ws.root, REPO / "memkb"))
        installed = self.install()
        self.assertEqual(0, installed.returncode, installed.stderr)
        self.assertTrue(installed.stdout.startswith(preview.stdout))
        self.assertTrue(ws.entry.is_symlink())
        self.assertEqual(REPO / "bin/memkb", ws.entry.resolve())
        self.assertIn("name: memory-kb", ws.skill.read_text())
        self.assertEqual(hosts_before, snapshot_paths(*ws.hosts.values()))

        note = ws.vault / "10-research" / "owner.md"
        note.write_text("# User content\n", encoding="utf-8")
        template = ws.vault / "_templates/research.md"
        template.write_text("# A custom template\n", encoding="utf-8")
        command, fragments, generic = self.config_sections()
        expected_env = {"MEMKB_ROOT": str(ws.state), "MEMKB_VAULT": str(ws.vault)}
        self.assertEqual(
            ["codex", "mcp", "add", "memkb",
             "--env", f"MEMKB_ROOT={ws.state}", "--env", f"MEMKB_VAULT={ws.vault}", "--", str(ws.entry), "mcp"],
            command,
        )
        agy = json.loads(fragments["Antigravity"])["mcpServers"]["memkb"]
        self.assertEqual({"command": str(ws.entry), "args": ["mcp"], "env": expected_env}, agy)
        for host, fragment in fragments.items():
            ws.hosts[host].write_text(fragment.strip() + "\n", encoding="utf-8")

        before = snapshot_paths(ws.root, REPO / "memkb")
        rerun_preview = self.install("--dry-run")
        self.assertEqual(0, rerun_preview.returncode, rerun_preview.stderr)
        self.assertIn("SQLite FTS5 trigram: available", rerun_preview.stdout)
        self.assertTrue(all(line.startswith("skip ") for line in rerun_preview.stdout.splitlines()[1:]))
        rerun = self.install()
        self.assertEqual(0, rerun.returncode, rerun.stderr)
        self.assertIn("Codex TOML", self.cli("init"))
        report = json.loads(self.cli("doctor"))
        self.assertEqual("initialized", report["workspace"]["status"])
        self.assertEqual("ready", report["command"]["status"])
        self.assertEqual("ready", report["skill"]["status"])
        self.assertEqual({"configured"}, {host["status"] for host in report["hosts"].values()})
        self.assertEqual(before, snapshot_paths(ws.root, REPO / "memkb"))
        protected = snapshot_paths(note, template, *ws.hosts.values())
        upgrade = self.install("--upgrade-templates")
        self.assertEqual(0, upgrade.returncode, upgrade.stderr)
        self.assertIn("reference for customized asset", upgrade.stdout)
        self.assertEqual(protected, snapshot_paths(note, template, *ws.hosts.values()))

        generic_config = ws.root / "generic config.yml"
        generic_config.write_text(generic, encoding="utf-8")
        report = json.loads(self.cli("doctor", "--dsh-config", str(generic_config)))
        self.assertEqual("compatibility_only", report["hosts"]["dsh"]["status"])
        self.assertIn("native Cordis requires", report["hosts"]["dsh"]["reason"])

    def test_at_14_host_configs_remain_missing_and_doctor_identifies_broken_entry(self):
        ws = self.fixture
        for config in ws.hosts.values():
            config.unlink()
        before = snapshot_paths(*(config.parent for config in ws.hosts.values()))
        self.assertEqual(0, self.install().returncode)
        self.cli("init")
        self.assertEqual({"missing"}, {host["status"] for host in json.loads(self.cli("doctor"))["hosts"].values()})
        ws.entry.unlink()
        ws.entry.symlink_to(ws.root / "missing executable")
        snapshot = snapshot_paths(ws.root)
        report = json.loads(self.cli("doctor"))
        self.assertEqual("broken", report["command"]["status"])
        self.assertEqual("initialized", report["workspace"]["status"])
        self.assertEqual(snapshot, snapshot_paths(ws.root))
        self.assertEqual(before, snapshot_paths(*(config.parent for config in ws.hosts.values())))

    def test_at_14_upgrade_backs_up_only_exact_system_originals(self):
        ws = self.fixture
        self.assertEqual(0, self.install().returncode)
        before_hosts = snapshot_paths(*ws.hosts.values())
        baseline = json.loads((ws.state / "config.json").read_text())
        baseline["template_version"] = "1.1.0"
        (ws.state / "config.json").write_text(json.dumps(baseline))
        release = ws.root / "updated assets"
        shutil.copytree(REPO / "assets/vault", release)
        index = ws.vault / "INDEX.md"
        old_bytes = _v10_asset("INDEX.md")
        index.write_bytes(old_bytes)
        next_index = old_bytes + b"\nCurrent release update.\n"
        (release / "INDEX.md").write_bytes(next_index)
        custom_file = ws.vault / "_templates/research.md"
        custom_file.write_text("# user-edited template\n", encoding="utf-8")
        original_custom = snapshot_paths(custom_file)
        body = ws.vault / "10-research" / "body.md"
        body.write_text("# User content\n", encoding="utf-8")
        original_body = snapshot_paths(body)

        with patch("memkb.ops.VAULT_ASSETS_ROOT", release):
            before = snapshot_paths(ws.root)
            preview = ops.install_workspace(dry_run=True, upgrade_templates=True).steps
            self.assertEqual(before, snapshot_paths(ws.root))
            self.assertTrue(any(step.path == index and step.action == "replace" for step in preview))
            self.assertIn("backup of original system asset", {step.reason for step in preview})
            ops.install_workspace(upgrade_templates=True)
            self.assertEqual(next_index, index.read_bytes())
            backups = list((ws.state / "backups/template-assets").iterdir())
            self.assertEqual(1, len(backups))
            self.assertEqual(old_bytes, backups[0].read_bytes())
            references = list(custom_file.parent.glob("research.memkb-1.4.0-*.md"))
            self.assertEqual(1, len(references))
            self.assertEqual((release / "_templates/research.md").read_bytes(), references[0].read_bytes())
            config = json.loads((ws.state / "config.json").read_text())
            self.assertEqual(baseline["vault_id"], config["vault_id"])
            self.assertEqual(baseline["vault_path"], config["vault_path"])
            self.assertEqual("1.4.0", config["template_version"])
            before_repeat = snapshot_paths(ws.root)
            ops.install_workspace(upgrade_templates=True)
            self.assertEqual(before_repeat, snapshot_paths(ws.root))

        self.assertEqual(original_custom, snapshot_paths(custom_file))
        self.assertEqual(original_body, snapshot_paths(body))
        self.assertEqual(before_hosts, snapshot_paths(*ws.hosts.values()))

    def test_install_preview_and_execution_refuse_a_conflict_without_changes(self):
        ws = self.fixture
        ws.entry.write_text("foreign executable\n", encoding="utf-8")
        for flags in ((), ("--dry-run",)):
            with self.subTest(flags=flags):
                before = snapshot_paths(ws.root)
                result = self.install(*flags)
                self.assertNotEqual(0, result.returncode)
                self.assertIn("INSTALL_CONFLICT", result.stderr)
                self.assertEqual(before, snapshot_paths(ws.root))
        ws.entry.unlink()
        ws.skill.parent.rmdir()
        outside = ws.root / "external skill"
        outside.mkdir()
        ws.skill.parent.symlink_to(outside)
        before = snapshot_paths(ws.root)
        for flags in ((), ("--dry-run",)):
            result = self.install(*flags)
            self.assertIn("PATH_BOUNDARY_VIOLATION", result.stderr)
            self.assertEqual(before, snapshot_paths(ws.root))

        env = dict(ws.env, MEMKB_ROOT=str(ws.hosts["Codex"].parent))
        result = self.install("--dry-run", env=env)
        self.assertIn("PATH_BOUNDARY_VIOLATION", result.stderr)
        self.assertEqual(before, snapshot_paths(ws.root))

    def test_doctor_reports_legacy_vault_and_domain_failures_without_writing(self):
        ws = self.fixture
        self.assertEqual(0, self.install().returncode)
        self.cli(
            "pref", "upsert", "--request-id", "diagnostic-preference", "--statement", "Keep a test preference",
            "--source-quote", "Keep a test preference", "--source-client", "cli",
        )
        (ws.state / "views/USER.md").write_text("stale view", encoding="utf-8")
        (ws.state / "draft_state.sqlite").write_bytes(b"invalid draft database")
        (ws.state / "kb-index.sqlite").write_bytes(b"invalid index database")
        (ws.vault / "INDEX.md").write_text("Run kb promote", encoding="utf-8")
        (ws.vault / "治理看板.base").write_text("views: []", encoding="utf-8")
        (ws.vault / "_templates/concept.md").write_text("---\nid: fixed-slug\n---\n", encoding="utf-8")
        for name in ("one", "two"):
            (ws.vault / "10-research" / (name + ".md")).write_text(
                f"---\nid: collision\nstatus: verified\ntitle: {name}\n---\n", encoding="utf-8",
            )
        (ws.vault / "10-research/broken.md").write_text('---\nstatus: "invalid\n---\n', encoding="utf-8")
        _, fragments, _ = self.config_sections()
        ws.hosts["Codex"].write_text(fragments["Codex"] + "[unclosed\n", encoding="utf-8")
        ws.hosts["Antigravity"].write_text("{invalid", encoding="utf-8")
        ws.hosts["DeepSeek Harness"].write_text(
            fragments["DeepSeek Harness"].replace("args: [mcp]", "args: [mcp"),
            encoding="utf-8",
        )

        before = snapshot_paths(ws.root)
        report = json.loads(self.cli("doctor"))
        self.assertEqual({"INDEX.md", "治理看板.base", "_templates/concept.md"}, set(report["vault"]["old_skeleton"]))
        self.assertEqual(1, report["vault"]["anomaly_counts"]["YAML_PARSE_ERROR"])
        self.assertEqual(2, report["vault"]["anomaly_counts"]["DUPLICATE_ID"])
        self.assertFalse(report["databases"]["preferences"]["view_sync_status"]["up_to_date"])
        self.assertEqual(1, report["databases"]["preferences"]["active_preference_count"])
        self.assertEqual("error", report["databases"]["draft_state"]["status"])
        self.assertEqual("KB_DEGRADED", report["databases"]["kb_index"]["code"])
        self.assertEqual({"invalid"}, {host["status"] for host in report["hosts"].values()})
        self.assertEqual(before, snapshot_paths(ws.root))

    def test_doctor_accepts_default_paths_without_redundant_host_environment(self):
        ws = self.fixture
        env = {key: value for key, value in ws.env.items() if key not in ("MEMKB_ROOT", "MEMKB_VAULT")}
        ws.hosts["Codex"].write_text(
            f'[mcp_servers.memkb]\ncommand = {json.dumps(str(REPO / "bin/memkb"))}\nargs = ["mcp"]\n',
            encoding="utf-8",
        )
        self.assertEqual(
            "configured", json.loads(self.cli("doctor", env=env))["hosts"]["codex"]["status"]
        )
        bound = dict(env, MEMKB_VAULT=str(ws.vault))
        self.assertEqual(
            ["MEMKB_VAULT"], json.loads(self.cli("doctor", env=bound))["hosts"]["codex"]["fields"]
        )
        self.cli("init", env=bound)
        before = snapshot_paths(ws.root)
        report = json.loads(self.cli("doctor", env=env))
        self.assertEqual("config.json", report["workspace"]["vault_source"])
        self.assertEqual(str(ws.vault), report["workspace"]["vault_root"])
        self.assertEqual("configured", report["hosts"]["codex"]["status"])
        self.assertEqual(before, snapshot_paths(ws.root))
        custom = json.loads(self.cli("doctor"))
        self.assertEqual(["MEMKB_ROOT", "MEMKB_VAULT"], custom["hosts"]["codex"]["fields"])

    def test_legacy_toml_rejects_malformed_text_around_valid_memkb_settings(self):
        ws = self.fixture
        self.assertEqual(0, self.install().returncode)
        _, fragments, _ = self.config_sections()
        generated = fragments["Codex"]
        self.assertEqual(["mcp"], ops_hosts._codex_server_legacy(generated)["args"])
        base_lines = len(generated.splitlines())
        for tail, expected_line in (
            ('[unclosed\n', base_lines + 1),
            ('[unrelated]\nstray text\n', base_lines + 2),
            ('[unrelated]\nnote = """unfinished\n', base_lines + 2),
        ):
            with self.subTest(tail=tail):
                ws.hosts["Codex"].write_text(generated + tail, encoding="utf-8")
                before = snapshot_paths(ws.root)
                with self.assertRaises(ValueError) as raised:
                    ops_hosts._codex_server_legacy(generated + tail)
                self.assertEqual("invalid_toml", raised.exception.reason_code)
                self.assertEqual(expected_line, raised.exception.line)
                codex = json.loads(self.cli("doctor"))["hosts"]["codex"]
                self.assertEqual("invalid", codex["status"])
                self.assertEqual("invalid_toml", codex["reason_code"])
                if sys.version_info < (3, 11):
                    self.assertEqual(expected_line, codex["line"])
                self.assertEqual(before, snapshot_paths(ws.root))

    def test_legacy_toml_reports_unverified_with_line_and_redacted_details(self):
        ws = self.fixture
        self.assertEqual(0, self.install().returncode)
        _, fragments, _ = self.config_sections()
        generated = fragments["Codex"]
        secret_key = "secret-marker-bracket"
        secret_val = "super-secret-token-xyz"
        content = generated + f'\n[section."name[{secret_key}]"]\ntoken = "{secret_val}"\n'
        expected_line = len(generated.splitlines()) + 2
        with self.assertRaises(ValueError) as raised:
            ops_hosts._codex_server_legacy(content)
        self.assertEqual("legacy_toml_unsupported", raised.exception.reason_code)
        self.assertEqual("unverified", raised.exception.status)
        self.assertEqual(expected_line, raised.exception.line)
        self.assertNotIn(secret_key, str(raised.exception))
        self.assertNotIn(secret_val, str(raised.exception))

        ws.hosts["Codex"].write_text(content, encoding="utf-8")
        res = ws.run([str(ws.entry), "doctor"])
        self.assertEqual(0, res.returncode, res.stderr)
        self.assertNotIn(secret_key, res.stdout + res.stderr)
        self.assertNotIn(secret_val, res.stdout + res.stderr)
        self.assertNotIn("name[", res.stdout + res.stderr)
        codex = json.loads(res.stdout)["hosts"]["codex"]
        if sys.version_info < (3, 11):
            self.assertEqual("unverified", codex["status"])
            self.assertEqual("legacy_toml_unsupported", codex["reason_code"])
            self.assertEqual(expected_line, codex["line"])
        else:
            self.assertEqual("configured", codex["status"])

        # Non-UTF-8 and unreadable/oversized host configs produce fixed reason_codes.
        ws.hosts["Codex"].write_bytes(b"\xff\xfeinvalid")
        utf8_codex = json.loads(self.cli("doctor"))["hosts"]["codex"]
        self.assertEqual("invalid", utf8_codex["status"])
        self.assertEqual("invalid_utf8", utf8_codex["reason_code"])

        ws.hosts["Codex"].write_bytes(b"a" * (4 * 1024 * 1024 + 1))
        big_codex = json.loads(self.cli("doctor"))["hosts"]["codex"]
        self.assertEqual("invalid", big_codex["status"])
        self.assertEqual("read_failed", big_codex["reason_code"])

    def test_upgrade_preserves_edit_captured_between_plan_and_publication(self):
        ws = self.fixture
        self.assertEqual(0, self.install().returncode)
        index = ws.vault / "INDEX.md"
        original = _v10_asset("INDEX.md")
        index.write_bytes(original)
        release = ws.root / "new templates"
        shutil.copytree(REPO / "assets/vault", release)
        updated = original + b"\nRevised by a later release.\n"
        (release / index.name).write_bytes(updated)
        new_edit = b"# Changed while the upgrade was starting.\n"
        real_rename = os.rename

        def edit_before_capture(source, destination, **kwargs):
            if source == destination == index.name:
                index.write_bytes(new_edit)
            return real_rename(source, destination, **kwargs)

        with patch("memkb.ops.VAULT_ASSETS_ROOT", release):
            with patch("memkb.ops.os.rename", side_effect=edit_before_capture):
                with self.assertRaises(runtime.MemKBError) as raised:
                    ops.install_workspace(upgrade_templates=True)
            self.assertEqual("INSTALL_CONFLICT", raised.exception.code)
            self.assertEqual(new_edit, index.read_bytes())
            self.assertEqual([], list(ws.vault.glob(".memkb-preserved-*")))
            self.assertEqual(original, next((ws.state / "backups/template-assets").iterdir()).read_bytes())
            ops.install_workspace(upgrade_templates=True)
            self.assertEqual(new_edit, index.read_bytes())
            self.assertEqual(updated, next(ws.vault.glob("INDEX.memkb-*.md")).read_bytes())

    def test_interrupted_version_update_retains_vault_binding(self):
        ws = self.fixture
        self.assertEqual(0, self.install().returncode)
        config = ws.state / "config.json"
        binding = json.loads(config.read_bytes())
        binding["template_version"] = "1.1.0"
        config.write_text(json.dumps(binding))
        original = config.read_bytes()

        def interrupt_replace(*args, **kwargs):
            self.assertEqual(original, config.read_bytes())
            raise OSError("interrupted publication")

        with patch("memkb.runtime.os.replace", side_effect=interrupt_replace):
            with self.assertRaises(runtime.MemKBError):
                ops.install_workspace(upgrade_templates=True)
        self.assertEqual(original, config.read_bytes())
        ops.install_workspace(upgrade_templates=True)

        binding = json.loads(config.read_bytes())
        self.assertEqual(json.loads(original)["vault_id"], binding["vault_id"])
        self.assertEqual("1.4.0", binding["template_version"])

    def test_upgrade_preserves_both_files_when_a_target_reappears(self):
        ws = self.fixture
        self.assertEqual(0, self.install().returncode)
        index = ws.vault / "INDEX.md"
        original = _v10_asset("INDEX.md")
        index.write_bytes(original)
        release = ws.root / "new templates"
        shutil.copytree(REPO / "assets/vault", release)
        (release / index.name).write_bytes(original + b"\nRevised by a later release.\n")
        actual_create = ops.atomic_create_text
        new_edit = b"# Editor created a new target after capture.\n"

        def create_new_target(root, name, contents):
            if root == ws.vault and name == index.name:
                index.write_bytes(new_edit)
            return actual_create(root, name, contents)

        with patch("memkb.ops.VAULT_ASSETS_ROOT", release):
            with patch("memkb.ops.atomic_create_text", side_effect=create_new_target):
                with self.assertRaises(runtime.MemKBError) as raised:
                    ops.install_workspace(upgrade_templates=True)
            self.assertEqual("INSTALL_CONFLICT", raised.exception.code)
            preserved = Path(raised.exception.details["preserved_path"])
            self.assertEqual(original, preserved.read_bytes())
            self.assertEqual(new_edit, index.read_bytes())
            ops.install_workspace(upgrade_templates=True)
            self.assertEqual(original, preserved.read_bytes())
            self.assertEqual(new_edit, index.read_bytes())
            self.assertEqual((release / index.name).read_bytes(), next(ws.vault.glob("INDEX.memkb-*.md")).read_bytes())

    def test_missing_trigram_is_reported_before_install_writes_and_allows_preferences(self):
        ws = self.fixture
        before = snapshot_paths(ws.root, REPO / "memkb")

        probes = []

        def missing_trigram():
            probes.append((ws.state.exists(), ws.vault.exists()))
            raise sqlite3.OperationalError("no such tokenizer: trigram")

        with patch("memkb.ops._check_trigram", side_effect=missing_trigram):
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(0, memkb_cli.main(["install", "--dry-run"]))
            self.assertEqual(before, snapshot_paths(ws.root, REPO / "memkb"))
            self.assertIn("SQLite FTS5 trigram: unavailable", output.getvalue())
            self.assertIn("Preference tools remain available", output.getvalue())
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(0, memkb_cli.main(["install"]))
            self.assertIn("SQLite FTS5 trigram: unavailable", output.getvalue())
        self.assertEqual([(False, False), (False, False), (True, True)], probes)
        self.assertTrue(ws.entry.is_symlink())
        self.assertEqual([], json.loads(self.cli("pref", "read"))["preferences"])

    def test_doctor_rejects_wrong_draft_schema_and_keeps_database_read_only(self):
        ws = self.fixture
        self.assertEqual(0, self.install().returncode)
        database = ws.state / kb_draft.DRAFT_DATABASE
        with closing(sqlite3.connect(database)) as connection:
            connection.execute("CREATE TABLE draft_idempotency(dummy INTEGER)")
        before = snapshot_paths(ws.root)
        draft = json.loads(self.cli("doctor"))["databases"]["draft_state"]
        self.assertEqual("error", draft["status"])
        self.assertIn("schema check failed", draft["message"])
        self.assertEqual(before, snapshot_paths(ws.root))
        with closing(sqlite3.connect(database)) as connection:
            connection.execute("DROP TABLE draft_idempotency")
            kb_draft.initialize_schema(connection)
        before = snapshot_paths(ws.root)
        self.assertEqual("ready", json.loads(self.cli("doctor"))["databases"]["draft_state"]["status"])
        self.assertEqual(before, snapshot_paths(ws.root))

    def test_us_04_unmarked_formal_note_is_searchable_and_doctor_reports_missing_fields(self):
        ws = self.fixture
        self.assertEqual(0, self.install().returncode)
        relative = "10-research/untagged.md"
        chapter = "# Draft diagnostics\n\nA distinctive subject for the unmarked fixture.\n"
        (ws.vault / relative).write_text(chapter, encoding="utf-8")
        searched = json.loads(self.cli("kb", "search", "--query", "distinctive subject"))["results"]
        self.assertEqual(1, len(searched))
        result = searched[0]
        self.assertEqual(("path", relative, "unmarked_formal", "状态未填写"), (
            result["target_kind"], result["target"], result["effective_status"], result["status_label"],
        ))
        read = json.loads(self.cli("kb", "read", "--target-kind", "path", "--target", relative))
        self.assertEqual(chapter, read["body_md"])
        before = snapshot_paths(ws.root)
        doctor = json.loads(self.cli("doctor"))
        note = next(note for note in doctor["vault"]["notes"] if note["rel_path"] == relative)
        self.assertEqual("unmarked_formal", note["effective_status"])
        self.assertTrue({"id", "status"}.issubset(note["missing_fields"]))
        self.assertEqual(before, snapshot_paths(ws.root))

    def test_installed_skill_documents_revocation_confirmation_and_redaction(self):
        self.assertEqual(0, self.install().returncode)
        skill = self.fixture.skill.read_text(encoding="utf-8")
        for text in (
            "REVOKED_MATCH_REQUIRES_CONFIRMATION", "暂停写入", "revoked_matches", "再次明确确认",
            "confirm_revoked_pref_id", "confirm_revoked_version",
            "`source_quote`、`confirmation_note`、`user_confirmation_note` 脱敏",
            "最少片段", "实际措辞和来源", "不能写作用户原话或伪造用户确认",
        ):
            self.assertIn(text, skill)
