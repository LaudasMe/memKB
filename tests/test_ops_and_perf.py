"""Workspace initialization, Vault assets and the foundations of AT-15 isolation."""

import io
import json
import os
import re
import selectors
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import unittest
from contextlib import ExitStack, closing, contextmanager, redirect_stdout
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch
from unicodedata import normalize
from uuid import UUID

from helpers import REPO, WorkspaceFixture, isolated_workspace, snapshot_paths
from memkb import cli as memkb_cli
from memkb import db, kb_draft, kb_store, ops, pref_store, runtime


KNOWLEDGE_DIRECTORIES = ("00-inbox", "10-research", "20-decisions", "30-playbooks", "40-concepts", "50-kits")
NOTE_TYPES = ("research", "decision", "playbook", "concept", "kit")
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
                self.assertEqual("", first_line)
                self.assertEqual(expected_props, set(properties))
                self.assertEqual('""', properties["id"])
                self.assertEqual("draft", properties["status"])
                self.assertEqual(kind, properties["type"])
                self.assertIn("# {{title}}", body)

    def test_base_declares_markdown_only_and_the_four_view_contracts(self):
        base = (REPO / "assets/vault/治理看板.base").read_text(encoding="utf-8")
        header, drafts, missing, archived, kits = base.split("  - type: table\n")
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
        self.assertEqual("1.1.0", config["template_version"])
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
        before = snapshot_paths(fixture.vault)
        self.assert_cli_success(fixture.init())
        self.assertEqual(before, snapshot_paths(fixture.vault))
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


class SearchPerformanceTests(unittest.TestCase):
    def test_at_18_initial_single_edit_and_rebuild_500_notes(self):
        with isolated_workspace() as workspace, patch.dict(os.environ, workspace.env, clear=True):
            ops.init_workspace()
            research = workspace.vault / "10-research"
            sample = (
                "SQLite research describes how to serialize a derived index. "
                "记忆检索可通过主题、标题、标签和摘要定位文档。\n"
            )
            for index in range(500):
                path = research / f"note-{index:03}.md"
                content = (
                    f"---\nid: fixture-{index:03}\ntitle: SQLite 记忆 {index:03}\n"
                    f"status: verified\ntags: [SQLite, 检索]\nsummary: Archive {index:03}\n---\n"
                    f"# Note {index:03}\n\n" + sample * (9 + index % 22)
                )
                size = len(content.encode("utf-8"))
                self.assertGreaterEqual(size, 1024)
                self.assertLessEqual(size, 5120)
                path.write_text(content, encoding="utf-8")

            def measure(action, **arguments):
                started = perf_counter()
                result = action(**arguments)
                return perf_counter() - started, result

            cold, cold_result = measure(kb_store.kb_search, query="SQLite 记忆")
            self.assertEqual(10, len(cold_result["results"]))
            changed = research / "note-499.md"
            changed.write_text(
                changed.read_text(encoding="utf-8").replace("Archive 499", "Correction 499"),
                encoding="utf-8",
            )
            incremental, updated = measure(kb_store.kb_search, query="Correction 记忆")
            self.assertEqual("fixture-499", updated["results"][0]["target"])
            rebuild, rebuilt = measure(kb_store.reindex)
            self.assertEqual(500, rebuilt["note_count"])
            self.assertEqual(updated, kb_store.kb_search(query="Correction 记忆"))
            apfs = sys.platform == "darwin" and workspace.run(
                ["/bin/df", "-T", "apfs", str(workspace.vault)]
            ).returncode == 0
            print(
                f"AT-18 500 notes, macOS APFS={apfs}: initial={cold:.3f}s, "
                f"single-edit search={incremental:.3f}s, rebuild={rebuild:.3f}s"
            )
            if apfs:
                self.assertLessEqual(cold, 3)
                self.assertLessEqual(incremental, 0.300)
                self.assertLessEqual(rebuild, 3)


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

        with patch("memkb.ops._VAULT_ASSETS_ROOT", release), patch("memkb.ops.TEMPLATE_VERSION", "1.2.0"):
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
            references = list(custom_file.parent.glob("research.memkb-1.2.0-*.md"))
            self.assertEqual(1, len(references))
            self.assertEqual((release / "_templates/research.md").read_bytes(), references[0].read_bytes())
            config = json.loads((ws.state / "config.json").read_text())
            self.assertEqual(baseline["vault_id"], config["vault_id"])
            self.assertEqual(baseline["vault_path"], config["vault_path"])
            self.assertEqual("1.2.0", config["template_version"])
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
        self.assertEqual(["mcp"], ops._codex_server_legacy(generated)["args"])
        for tail in ('[unclosed\n', '[unrelated]\nstray text\n', '[unrelated]\nnote = """unfinished\n'):
            with self.subTest(tail=tail):
                ws.hosts["Codex"].write_text(generated + tail, encoding="utf-8")
                before = snapshot_paths(ws.root)
                with self.assertRaises(ValueError):
                    ops._codex_server_legacy(generated + tail)
                self.assertEqual("invalid", json.loads(self.cli("doctor"))["hosts"]["codex"]["status"])
                self.assertEqual(before, snapshot_paths(ws.root))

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

        with patch("memkb.ops._VAULT_ASSETS_ROOT", release):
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
        original = config.read_bytes()

        def interrupt_replace(*args, **kwargs):
            self.assertEqual(original, config.read_bytes())
            raise OSError("interrupted publication")

        with patch("memkb.ops.TEMPLATE_VERSION", "1.2.0"):
            with patch("memkb.runtime.os.replace", side_effect=interrupt_replace):
                with self.assertRaises(runtime.MemKBError):
                    ops.install_workspace(upgrade_templates=True)
            self.assertEqual(original, config.read_bytes())
            ops.install_workspace(upgrade_templates=True)

        binding = json.loads(config.read_bytes())
        self.assertEqual(json.loads(original)["vault_id"], binding["vault_id"])
        self.assertEqual("1.2.0", binding["template_version"])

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

        with patch("memkb.ops._VAULT_ASSETS_ROOT", release):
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
            connection.execute(kb_draft._SCHEMA)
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
            view_pending = ops.purge_pref(pref_id=target, confirm=True)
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
                wal_pending = ops.purge_pref(pref_id=target, confirm=True)
            before_busy_retry = snapshot_paths(self.ws.state)
            with self.assertRaisesRegex(runtime.MemKBError, "previous committed deletion remains") as blocked:
                ops.purge_pref(pref_id=target, confirm=True)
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
            result = ops.purge_pref(pref_id=target, confirm=True)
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
            connection.execute("UPDATE view_sync_meta SET last_commit_seq = 42")
            connection.commit()
        self.view.unlink()
        result = self.output("restore", "--from", self.manifest, "--confirm")
        self.assertEqual("damaged", result["pre_backup_databases"][self.preference.name]["status"])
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
                ops.restore(source=self.manifest, confirm=True)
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
from memkb import ops
lock = ops.lock_directory
def wait_for_state(*args, **kwargs):
    print("WAITING_FOR_STATE", flush=True)
    return lock(*args, **kwargs)
ops.lock_directory = wait_for_state
ops.backup(out=sys.argv[2])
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
                ops.restore(source=self.manifest, confirm=True)
        self.assertFalse((self.ws.state / runtime.RESTORE_MARKER).exists())
        self.assertEqual(live, snapshot_paths(self.preference, self.view))

    def test_view_written_but_status_not_committed_can_be_retried(self):
        self.set_preference("Before the restore", "before")
        self.output("backup", "--out", self.manifest.parent)
        self.set_preference("Later preference", "later")
        write_status = ops.pref_store._record_view_status

        def interrupt(connection, sequence, warning=None):
            if warning is None:
                raise OSError("injected failure after view publication")
            return write_status(connection, sequence, warning)

        with patch("memkb.pref_store._record_view_status", side_effect=interrupt):
            with self.assertRaisesRegex(runtime.MemKBError, "injected failure after view publication"):
                ops.restore(source=self.manifest, confirm=True)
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
from memkb import ops
rename = ops.os.rename
def interrupt(source, target, **options):
    if source.startswith(".memkb-backup-"):
        os.kill(os.getpid(), signal.SIGKILL)
    return rename(source, target, **options)
ops.os.rename = interrupt
ops.backup(out=sys.argv[2])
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
        transfer = ops._transfer

        def move_parent(*args, **kwargs):
            if parent.exists() and not moved.exists():
                parent.rename(moved)
                parent.mkdir()
                (parent / "keep").write_text("replacement parent")
            return transfer(*args, **kwargs)

        with patch("memkb.ops._transfer", side_effect=move_parent):
            with self.assertRaisesRegex(runtime.MemKBError, "Directory changed"):
                ops.backup(out=destination)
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
original = kb_draft._draft_lock
def waiting(*args, **kwargs):
    print("RESTORE_WAITING", flush=True)
    return original(*args, **kwargs)
kb_draft._draft_lock = waiting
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
        real_replace = ops._replace_live_database

        def replace_one(root, stage, name):
            if name == self.drafts.name:
                raise OSError("injected exception replacing the second database")
            return real_replace(root, stage, name)

        with patch("memkb.ops._replace_live_database", side_effect=replace_one):
            with self.assertRaisesRegex(runtime.MemKBError, "injected exception replacing the second database"):
                ops.restore(source=self.manifest, confirm=True)
        marker = json.loads((self.ws.state / runtime.RESTORE_MARKER).read_text())
        self.assertIn("RESTORE_IN_PROGRESS", self.result("pref", "read").stderr)
        result = self.output("restore", "--from", self.manifest, "--confirm")
        self.assertEqual(marker["sequence"], result["view_sequence"])
