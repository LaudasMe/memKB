"""V1.4 installation through the actual filesystem, process and lock boundaries."""

import json
import os
import selectors
import subprocess
import sys
import unittest
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from helpers import REPO, isolated_workspace, snapshot_paths
from memkb import ops, runtime


INSTALL = str(REPO / "scripts/install.sh")
UPGRADE = ["--upgrade-templates"]
OLD_BOARD = (REPO / "tests/fixtures/v1.0.0-治理看板.base").read_bytes()
NEW_BOARD = (REPO / "assets/vault/治理看板.base").read_bytes()


def legacy_fixture(ws):
    """Small interruption fixture. Released workspaces are tested separately."""
    result = ws.init()
    if result.returncode:
        raise AssertionError(result.stderr)
    config = ws.state / "config.json"
    data = json.loads(config.read_bytes())
    data.update(template_version="1.1.0", extension={"preserve": 7})
    config.write_text(json.dumps(data))
    (ws.vault / "60-cases/.gitkeep").unlink()
    (ws.vault / "60-cases").rmdir()
    (ws.vault / "_templates/case.md").unlink()
    (ws.vault / "治理看板.base").write_bytes(OLD_BOARD)
    (ws.vault / "INDEX.md").write_text("personal index")
    ws.entry.unlink()
    return data


def child_script(script, *args):
    return [sys.executable, "-I", "-B", "-c", """
import os, sys
sys.path.insert(0, sys.argv[1])
from memkb import cli, ops
""" + script + """
raise SystemExit(cli.main(["install", "--upgrade-templates"]))
""", str(REPO), *args]


class InstallV14Tests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.ws = stack.enter_context(isolated_workspace())
        stack.enter_context(patch.dict(os.environ, self.ws.env, clear=True))
        self.config = self.ws.state / "config.json"
        self.cases = self.ws.vault / "60-cases"
        self.board = self.ws.vault / "治理看板.base"
        self.adopt = ["--adopt-existing-cases", str(self.ws.vault)]

    def test_first_install_and_init_preserve_unapproved_existing_directory(self):
        ws = self.ws
        self.cases.mkdir(parents=True)
        (self.cases / "sub").mkdir()
        (self.cases / "sub/note.md").write_bytes(b"\xff")
        before = snapshot_paths(ws.root)
        result = ws.run([INSTALL, "--dry-run", *UPGRADE])
        self.assertEqual(0, result.returncode, result.stderr)
        for text in (str(self.cases), "1 direct", "subdirectories", "without status", "--adopt-existing-cases"):
            self.assertIn(text, result.stdout)
        for command in ([ws.entry, "init"], [INSTALL, *UPGRADE], [INSTALL, *self.adopt],
                        [INSTALL, *UPGRADE, "--adopt-existing-cases", str(ws.root)],
                        [INSTALL, *UPGRADE, "--adopt-existing-cases", "vault"]):
            result = ws.run(command)
            self.assertNotEqual(0, result.returncode)
            self.assertIn("INSTALL_CONFLICT", result.stderr)
            self.assertEqual(before, snapshot_paths(ws.root))
        result = ws.run([INSTALL, *UPGRADE, *self.adopt])
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("1.4.0", json.loads(self.config.read_bytes())["template_version"])
        self.assertEqual(NEW_BOARD, self.board.read_bytes())
        self.assertEqual(b"\xff", (self.cases / "sub/note.md").read_bytes())

    def test_reject_occupied_linked_and_late_arriving_files_even_after_preview(self):
        ws = self.ws
        legacy_fixture(ws)
        self.cases.write_text("occupied")
        for conflict in ("occupied", "link", "marker-link"):
            with self.subTest(conflict=conflict):
                if conflict == "link":
                    self.cases.unlink()
                    self.cases.symlink_to(ws.vault / "00-inbox")
                if conflict == "marker-link":
                    self.cases.unlink()
                    self.cases.mkdir()
                    (self.cases / ".gitkeep").symlink_to(ws.vault / "00-inbox/.gitkeep")
                before = snapshot_paths(ws.root)
                with self.assertRaises(runtime.MemKBError) as raised:
                    ops.install_workspace(upgrade_templates=True, adopt_existing_cases=str(ws.vault))
                self.assertEqual("PATH_BOUNDARY_VIOLATION", raised.exception.code)
                self.assertEqual(before, snapshot_paths(ws.root))

        marker = self.cases / ".gitkeep"
        marker.unlink()
        marker.touch()
        ops.install_workspace(dry_run=True, upgrade_templates=True)
        marker.write_text("not a placeholder")
        with self.assertRaises(runtime.MemKBError) as raised:
            ops.install_workspace(upgrade_templates=True)
        self.assertEqual("INSTALL_CONFLICT", raised.exception.code)
        marker.write_bytes(b"")
        publish = ops.atomic_create_text

        def add_note(root, name, content):
            publish(root, name, content)
            if name == "_templates/case.md":
                (self.cases / "late.md").write_text("not approved")

        with patch.object(ops, "atomic_create_text", side_effect=add_note):
            with self.assertRaises(runtime.MemKBError) as raised:
                ops.install_workspace(upgrade_templates=True)
        self.assertEqual("INSTALL_CONFLICT", raised.exception.code)
        self.assertTrue((self.cases / "late.md").exists())
        self.assertEqual("1.1.0", json.loads(self.config.read_bytes())["template_version"])
        self.assertEqual(OLD_BOARD, self.board.read_bytes())
        self.assertFalse(ws.entry.is_symlink())

    def test_replaced_case_directory_and_unknown_version_never_activate(self):
        ws = self.ws
        old = legacy_fixture(ws)
        self.cases.mkdir()
        (self.cases / "user.md").touch()
        create = ops.atomic_create_text

        def substitute(root, name, content):
            create(root, name, content)
            if name == "_templates/case.md":
                self.cases.rename(ws.root / "saved")
                self.cases.mkdir()

        with patch.object(ops, "atomic_create_text", side_effect=substitute):
            with self.assertRaises(runtime.MemKBError) as raised:
                ops.install_workspace(upgrade_templates=True, adopt_existing_cases=str(ws.vault))
        self.assertEqual("INSTALL_CONFLICT", raised.exception.code)
        self.assertEqual(old, json.loads(self.config.read_bytes()))
        self.assertEqual(OLD_BOARD, self.board.read_bytes())
        self.config.write_text(json.dumps(dict(old, template_version="9.9.9")))
        before = snapshot_paths(ws.root)
        with self.assertRaises(runtime.MemKBError) as raised:
            ops.install_workspace(upgrade_templates=True)
        self.assertEqual("INVALID_CONFIG", raised.exception.code)
        self.assertEqual(before, snapshot_paths(ws.root))

    def test_backup_and_reference_collisions_are_non_destructive(self):
        ws = self.ws
        legacy_fixture(ws)
        index = (REPO / "assets/vault/INDEX.md").read_bytes()
        for path in (
            ws.state / f"backups/template-assets/{sha256(OLD_BOARD).hexdigest()}-治理看板.base",
            ws.vault / f"INDEX.memkb-1.4.0-{sha256(index).hexdigest()[:12]}.md",
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"personal file")
            before = snapshot_paths(ws.root)
            for dry in (True, False):
                with self.assertRaises(runtime.MemKBError) as raised:
                    ops.install_workspace(dry_run=dry, upgrade_templates=True)
                self.assertEqual("INSTALL_CONFLICT", raised.exception.code)
                self.assertIn(str(path), str(raised.exception))
                self.assertEqual(before, snapshot_paths(ws.root))
            path.unlink()

        create = ops.atomic_create_text

        def edit_backup(root, name, content):
            create(root, name, content)
            if name.startswith("backups/template-assets/"):
                (root / name).write_bytes(b"changed backup")

        with patch.object(ops, "atomic_create_text", side_effect=edit_backup):
            with self.assertRaises(runtime.MemKBError) as raised:
                ops.install_workspace(upgrade_templates=True)
        self.assertEqual("INSTALL_CONFLICT", raised.exception.code)
        self.assertIn("Backup changed", str(raised.exception))
        self.assertEqual(OLD_BOARD, self.board.read_bytes())
        self.assertFalse(ws.entry.is_symlink())

    def test_interrupted_process_retries_from_actual_binding_and_files(self):
        script = """
apply = ops._apply_install_step
phase = sys.argv[2]
def interrupt(paths, home, step):
    if (phase == "binding" and step.path.name == "config.json" or
            phase == "display" and step.path.name == "治理看板.base"):
        os._exit(73)
    apply(paths, home, step)
    if phase == "backup" and step.path.parent.name == "template-assets":
        os._exit(73)
ops._apply_install_step = interrupt
"""
        for phase in ("backup", "binding", "display"):
            with self.subTest(phase=phase), isolated_workspace() as ws:
                original = legacy_fixture(ws)
                result = ws.run(child_script(script, phase))
                self.assertEqual(73, result.returncode, result.stderr)
                config = ws.state / "config.json"
                board = ws.vault / "治理看板.base"
                backups = ws.state / "backups/template-assets"
                self.assertEqual(OLD_BOARD, board.read_bytes())
                self.assertEqual([OLD_BOARD], [file.read_bytes() for file in backups.iterdir()])
                actual = json.loads(config.read_bytes())
                if phase == "display":
                    self.assertEqual("1.4.0", actual["template_version"])
                    (ws.vault / "60-cases/after.md").write_text("already enabled")
                else:
                    self.assertEqual(original, actual)
                self.assertFalse(ws.entry.is_symlink())
                with patch.dict(os.environ, ws.env, clear=True):
                    ops.install_workspace(upgrade_templates=True)
                    before = snapshot_paths(ws.root)
                    ops.install_workspace(upgrade_templates=True)
                    self.assertEqual(before, snapshot_paths(ws.root))
                actual = json.loads(config.read_bytes())
                for key in ("vault_id", "vault_path", "created_at", "extension"):
                    self.assertEqual(original[key], actual[key])
                self.assertEqual("1.4.0", actual["template_version"])
                self.assertEqual(NEW_BOARD, board.read_bytes())
                self.assertEqual("personal index", (ws.vault / "INDEX.md").read_text())
                self.assertEqual(1, len(list(ws.vault.glob("INDEX.memkb-1.4.0-*.md"))))
                self.assertEqual([OLD_BOARD], [file.read_bytes() for file in backups.iterdir()])
                self.assertEqual(REPO / "bin/memkb", ws.entry.resolve())

    def test_editor_holding_original_inode_keeps_edit_and_reports_active_binding(self):
        ws = self.ws
        legacy_fixture(ws)
        publish = ops.atomic_create_text
        with self.board.open("r+b") as editor:
            def edit(root, name, contents):
                publish(root, name, contents)
                if name == self.board.name:
                    editor.write(b"personal edit")
                    editor.truncate()
                    editor.flush()

            with patch.object(ops, "atomic_create_text", side_effect=edit):
                with self.assertRaises(runtime.MemKBError) as raised:
                    ops.install_workspace(upgrade_templates=True)
        self.assertEqual("INSTALL_CONFLICT", raised.exception.code)
        details = raised.exception.details
        preserved = Path(details["preserved_path"])
        self.assertEqual("1.4.0", details["template_version"])
        self.assertEqual(str(self.board), details["failed_path"])
        self.assertIn(str(self.config), details["completed"])
        self.assertEqual(b"personal edit", preserved.read_bytes())
        self.assertEqual(NEW_BOARD, self.board.read_bytes())
        self.assertFalse(ws.entry.is_symlink())
        ops.install_workspace(upgrade_templates=True)
        self.assertEqual(b"personal edit", preserved.read_bytes())
        self.assertTrue(ws.entry.is_symlink())

    def test_two_install_processes_serialize_and_second_cannot_publish_stale_plan(self):
        ws = self.ws
        legacy_fixture(ws)
        script = """
from contextlib import contextmanager
lock = ops.lock_directory
@contextmanager
def held(path):
    with lock(path) as descriptor:
        print("locked", flush=True)
        sys.stdin.readline()
        yield descriptor
ops.lock_directory = held
"""
        waiting = """
acquire = ops.kb_draft.draft_lock
def wait(paths):
    print("waiting", flush=True)
    return acquire(paths)
ops.kb_draft.draft_lock = wait
"""
        children = []

        def launch(code, expected):
            process = subprocess.Popen(child_script(code), cwd=ws.working_directory, env=ws.env,
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       text=True)
            children.append(process)
            with selectors.DefaultSelector() as ready:
                ready.register(process.stdout, selectors.EVENT_READ)
                self.assertTrue(ready.select(timeout=10))
                self.assertEqual(expected, process.stdout.readline().strip())
            return process

        try:
            first = launch(script, "locked")
            with self.assertRaises(BlockingIOError), runtime.lock_directory(ws.state, nonblocking=True):
                pass
            second = launch(waiting, "waiting")
            self.assertIsNone(second.poll())
            _, errors = first.communicate("\n", timeout=20)
            self.assertEqual(0, first.returncode, errors)
            _, errors = second.communicate(timeout=20)
            self.assertEqual(1, second.returncode, errors)
            self.assertIn("CONFIG_CONFLICT", errors)
            self.assertEqual("1.4.0", json.loads(self.config.read_bytes())["template_version"])
            self.assertEqual(NEW_BOARD, self.board.read_bytes())
            self.assertEqual(1, len(list((ws.state / "backups/template-assets").iterdir())))
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.communicate()

    def test_custom_display_templates_and_skill_on_source_and_package_upgrade(self):
        from test_v14_recovery import build_package, case, execute, rows, write
        from test_v14_upgrade import checkout

        for packaged in (False, True):
            with self.subTest(packaged=packaged), isolated_workspace() as ws:
                old = checkout(ws, "1.3.1")
                entry = old / "bin/memkb"
                execute(ws, entry, "init")
                if packaged:
                    ws.entry.unlink()
                    ws.entry.symlink_to(entry)
                    upgrade = [REPO / "scripts/upgrade.sh", build_package(ws.root)]
                else:
                    upgrade = [INSTALL, *UPGRADE]
                cases = ws.vault / "60-cases"
                cases.mkdir()
                for directory, kind in (("10-research", "research"), ("60-cases", "case")):
                    (ws.vault / directory / "old.md").write_text(
                        f"---\nid: original-{kind}\ntitle: original\ntype: {kind}\n"
                        "tags: [old]\nupdated_at: 2026-01-01\nsummary: test\n---\noriginal body"
                    )
                assets = ["INDEX.md", "治理看板.base", "_templates/research.md", "_templates/case.md"]
                for name in assets:
                    (ws.vault / name).write_text(f"personal {name}\n# No required sections\n")
                protected = [ws.skill, *(ws.vault / name for name in assets)]
                originals = snapshot_paths(*protected)
                before = snapshot_paths(ws.home, ws.vault, ws.state)
                hint = execute(ws, REPO / "bin/memkb", "init")
                self.assertIn("install --dry-run --upgrade-templates", hint)
                self.assertEqual(before, snapshot_paths(ws.home, ws.vault, ws.state))
                preview = execute(ws, *upgrade, "--dry-run")
                self.assertIn("--adopt-existing-cases", preview)
                self.assertIn("preserve existing Skill", preview)
                self.assertIn("merge manually", preview)
                self.assertEqual(before, snapshot_paths(ws.home, ws.vault, ws.state))

                before = snapshot_paths(ws.entry, ws.vault, ws.state, ws.skill)
                execute(ws, *upgrade, error="INSTALL_CONFLICT")
                execute(ws, *upgrade, "--adopt-existing-cases", ws.root, error="INSTALL_CONFLICT")
                self.assertEqual(before, snapshot_paths(ws.entry, ws.vault, ws.state, ws.skill))
                execute(ws, *upgrade, "--adopt-existing-cases", ws.vault)
                self.assertEqual(originals, snapshot_paths(*protected))
                for name in assets:
                    expected = (REPO / "assets/vault" / name).read_bytes()
                    asset = ws.vault / name
                    reference = f"{asset.stem}.memkb-1.4.0-{sha256(expected).hexdigest()[:12]}{asset.suffix}"
                    self.assertEqual(expected, asset.with_name(reference).read_bytes())
                snapshot = snapshot_paths(ws.home, ws.vault, ws.state)
                for _ in range(2):
                    execute(ws, *upgrade)
                    self.assertEqual(snapshot, snapshot_paths(ws.home, ws.vault, ws.state))
                for kind in ("research", "case"):
                    read = json.loads(execute(ws, ws.entry, "kb", "read", "--target", "original-" + kind))
                    self.assertEqual("original body", read["body_md"])
                    error = write(ws, case("missing-" + kind, doc_type=kind), error="VAULT_UNAVAILABLE")
                    self.assertIn(f"_templates/{kind}.md", error)
                    self.assertNotIn("retry_with_new_request_id", error)
                self.assertEqual([], rows(ws))
                receipt = write(ws, case("working", doc_type="concept",
                                         body_md="## 定义\n隔离样本。\n## 使用场景\n本地测试。\n## 示例\n使用相同目录。"))
                self.assertTrue(receipt["saved"])
                self.assertEqual(originals, snapshot_paths(*protected))
