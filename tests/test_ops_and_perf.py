"""Story 1.1 operations and the foundations of AT-15 path isolation."""

import json
import os
import selectors
import subprocess
import sys
import unittest
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from unicodedata import normalize
from uuid import UUID

from helpers import REPO, isolated_workspace, snapshot_paths
from memkb import ops, runtime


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
            patch("memkb.ops.publish_workspace_config") as publish,
        ):
            with self.assertRaises(runtime.MemKBError) as raised:
                ops.init_workspace()
            self.assertEqual(code, raised.exception.code)
            mkdir.assert_not_called()
            connect.assert_not_called()
            run.assert_not_called()
            publish.assert_not_called()
        result = fixture.init(env=dict(os.environ))
        self.assertNotEqual(0, result.returncode)
        self.assertEqual("", result.stdout)
        self.assertTrue(result.stderr.startswith(f"{code}:"), result.stderr)
        self.assertEqual(before, snapshot_paths(fixture.root))

    def read_config(self):
        return json.loads((self.fixture.state / "config.json").read_text(encoding="utf-8"))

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
        self.assertEqual("1.0.0", config["template_version"])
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
        self.assertEqual(
            {".git", ".gitignore"}, {child.name for child in fixture.vault.iterdir()}
        )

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

        def fail_config(source, destination):
            if destination.name == "config.json":
                raise OSError("fixture publication failure")
            return real_link(source, destination)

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
        modules = sorted(
            "memkb" if path.stem == "__init__" else f"memkb.{path.stem}"
            for path in (REPO / "memkb").glob("*.py")
        )
        self.assertEqual(12, len(modules))
        result = fixture.run([sys.executable, "-I", "-B", "-c", script, str(REPO), *modules])
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(before, snapshot_paths(fixture.root, REPO / "memkb"))
