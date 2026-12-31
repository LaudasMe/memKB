"""V1.4 case templates, durable retries and directory repair through real processes."""

import json
import os
import sqlite3
import subprocess
import sys
import tarfile
import unittest
from contextlib import closing

from helpers import REPO, isolated_workspace, snapshot_paths
from test_mcp import call, wire

HEADINGS = ("背景与目标", "具体做法", "结果与证据", "经验与启示")
BODY = """## 背景与目标
试点团队希望缩短故障分派时间。

## 具体做法
团队按故障类别预分派并人工复查。

## 结果与证据
试点记录中有人员反馈分派更快，未记录前后耗时。

## 经验与启示
下一次试点应先采集基线，当前不能量化收益。"""


def case(number, **changes):
    return dict({
        "request_id": str(number), "title": "售后试点的故障分派复查", "doc_type": "case",
        "summary": "试点人员反馈分派更快，缺少耗时基线。", "tags": ["客户案例", "售后"],
        "invocation_mode": "reference", "sources": [], "source_note": "依据用户提供的脱敏试点记录。",
        "body_md": BODY,
    }, **changes)


def build_package(directory):
    path = directory / "memkb-v1.4.0.tar.gz"
    with tarfile.open(path, "w:gz") as package:
        for name in ("bin", "assets", "scripts", "memkb"):
            package.add(REPO / name, arcname=f"memkb-v1.4.0/{name}")
    return path


def rows(ws, database="draft_state.sqlite", sql="SELECT * FROM draft_idempotency ORDER BY request_id"):
    path = ws.state / database
    if not path.exists():
        return []
    # All writers have returned. A rebuilt database may have no WAL sidecars.
    options = "?mode=ro" if (ws.state / (database + "-wal")).exists() else "?mode=ro&immutable=1"
    with closing(sqlite3.connect(path.as_uri() + options, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(sql)]


def execute(ws, *cmd, data=None, error=None):
    result = subprocess.run(
        cmd, input=data, capture_output=True, text=True, timeout=30,
        env={**ws.env, "PATH": ws.env["PATH"] + os.pathsep + os.defpath}, cwd=ws.working_directory,
    )
    if error:
        if not result.returncode or error not in result.stderr:
            raise AssertionError((cmd, result.returncode, result.stdout[-500:], result.stderr))
        return result.stderr
    if result.returncode:
        raise AssertionError((cmd, result.returncode, result.stderr))
    return result.stdout


def write(ws, args, *, error=None, entry=None):
    output = execute(ws, entry or ws.entry, "kb", "write-draft", "--arguments-json", "-",
                     data=json.dumps(args), error=error)
    return output if error else json.loads(output)


# Exit at the storage boundary inside the actual CLI request, including
# after os.link but before any Python finally block or receipt update.
_INTERRUPT = """
import os, sys
sys.path.insert(0, sys.argv[1])
from memkb import cli, kb_draft
phase = sys.argv[2]
link = os.link
def interrupt(src, dst, *args, **kwargs):
    if not src.startswith('.memkb-draft-'):
        return link(src, dst, *args, **kwargs)
    if phase == 'published':
        link(src, dst, *args, **kwargs)
    os._exit(71)
os.link = interrupt
if phase == 'reserved':
    kb_draft._save_staging = lambda *a, **kw: os._exit(72)
raise SystemExit(cli.main(['kb', 'write-draft', '--arguments-json', '-']))
"""


class DraftRecovery(unittest.TestCase):
    def setUp(self):
        isolated = isolated_workspace()
        self.ws = isolated.__enter__()
        self.addCleanup(isolated.__exit__, None, None, None)
        execute(self.ws, self.ws.entry, "init")
        self.template = self.ws.vault / "_templates/case.md"

    def interrupt(self, args, phase):
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", _INTERRUPT, str(REPO), phase],
            input=json.dumps(args), capture_output=True, text=True, timeout=20,
            env=self.ws.env, cwd=self.ws.working_directory,
        )
        self.assertEqual(72 if phase == "reserved" else 71, result.returncode, result.stderr)
        row, = [r for r in rows(self.ws) if r["request_id"] == args["request_id"]]
        self.assertEqual("PENDING_WRITE", row["write_state"])
        self.assertEqual(phase == "published", (self.ws.vault / row["initial_rel_path"]).exists())
        return row

    def test_case_02_current_h2_and_mode_07_correction(self):
        ws = self.ws
        pieces = ["## " + heading + "\n实测内容。\n" for heading in HEADINGS]
        for index, first in enumerate(("", "## 背景与目标\n", "## 背景与目标\n<!-- x -->",
                                       "## 背景与目标\n{{value}}", "## 背景与目标\n### 标题",
                                       pieces[0] * 2, "```md\n" + pieces[0] + "```")):
            args = case(index, body_md=first + "\n" + "".join(pieces[1:]))
            error = write(ws, args, error="INVALID_ARGUMENT")
            details = json.loads(error.splitlines()[-1])
            self.assertIs(details["retry_with_new_request_id"], False)
            self.assertEqual("_templates/case.md", details["template_rel_path"])
            self.assertEqual(list(HEADINGS), details["expected_sections"])
            for key in ("missing_sections", "empty_sections", "duplicate_sections"):
                expected = "missing_sections" if index in (0, 6) else "duplicate_sections" if index == 5 else "empty_sections"
                self.assertEqual(["背景与目标"] if key == expected else [], details[key])
            response = json.loads(execute(ws, ws.entry, "mcp", data=wire(call(index, "kb_write_draft", args)).decode()))
            self.assertEqual(details, json.loads(response["result"]["content"][0]["text"])["details"])
        for key, value in (("tags", []), ("source_note", ""), ("template_files", ["_assets/x"]),
                           ("file_format", "md"), ("template_version", "1"), ("tool_entrypoint", "x"),
                           ("invocation_mode", None), ("unknown", "x")):
            write(ws, case(key, **{key: value}), error="INVALID_ARGUMENT")
        self.assertEqual([], rows(ws))
        self.assertEqual([], list((ws.vault / "00-inbox").glob("*.md")))
        original = case(0, body_md="## 附加\n额外内容。\n" + "".join(reversed(pieces)))
        saved = write(ws, original)
        self.assertTrue(saved["saved"] and saved["indexed"])
        path = ws.vault / saved["rel_path"]
        self.assertIn('invocation_mode: "reference"', path.read_text())
        self.template.write_text(self.template.read_text() + "\n## 修订依据\n")
        self.assertEqual(saved, write(ws, original))
        write(ws, case("custom-missing"), error="INVALID_ARGUMENT")
        self.assertTrue(write(ws, case("custom", body_md=BODY+"\n## 修订依据\n用户记录。"))["saved"])
        self.template.unlink()
        for index, data in enumerate((None, b"\xff", b"---\nid: [\n---\n## X", b"# Title", b"## X\n## X")):
            if data is not None:
                self.template.write_bytes(data)
            result = write(ws, case(f"broken-{index}"), error="VAULT_UNAVAILABLE")
            self.assertNotIn("retry_with_new_request_id", result)
        self.template.unlink()
        self.template.symlink_to(ws.skill)
        write(ws, case("outside"), error="PATH_BOUNDARY_VIOLATION")
        self.assertEqual(2, len(rows(ws)))
        self.assertEqual(saved, write(ws, original))
        read = json.loads(execute(ws, ws.entry, "kb", "read", "--target", saved["note_id"], "--allow-draft"))
        self.assertEqual(original["body_md"], read["body_md"])

    def test_mode_07_recover_moved_case_after_missing_directory(self):
        ws = self.ws
        written = write(ws, case("done"))
        (ws.vault / written["rel_path"]).rename(ws.vault / "10-research/other.md")
        args = case("interrupted")
        row = self.interrupt(args, "published")
        directory = ws.vault / "60-cases"
        path = (ws.vault / row["initial_rel_path"]).rename(directory / "promoted.md")
        replacement = directory / "editor.tmp"
        replacement.write_text(path.read_text().replace('status: "draft"', 'status: "verified"'))
        replacement.replace(path)
        self.template.write_text(self.template.read_text() + "\n## 新要求\n")
        hidden = directory.rename(ws.root / "original")
        self.assertEqual(written, write(ws, case("done")))
        package = build_package(ws.root)
        install = REPO / "scripts/install.sh"
        upgrade = REPO / "scripts/upgrade.sh"
        before = snapshot_paths(hidden, ws.vault, ws.entry, ws.skill)
        for cmd in ((), (ws.entry, "init"), (install,), (install, "--upgrade-templates", "--dry-run"),
                    (install, "--upgrade-templates"), (upgrade, package, "--dry-run"), (upgrade, package)):
            with self.subTest(cmd=cmd):
                if cmd:
                    result = execute(ws, *cmd, error="VAULT_UNAVAILABLE")
                    self.assertIn("60-cases", result)
                self.assertFalse(directory.exists())
                error = write(ws, args, error="VAULT_UNAVAILABLE")
                self.assertNotIn("retry_with_new_request_id", error)
                self.assertIn("60-cases", error)
                self.assertEqual(row, rows(ws)[1])
                self.assertEqual(before, snapshot_paths(hidden, ws.vault, ws.entry, ws.skill))
                self.assertEqual([], list((ws.vault / "00-inbox").glob("*.md")))
        hidden.rename(directory)
        duplicate = directory / "duplicate.md"
        duplicate.write_bytes(path.read_bytes())
        result = write(ws, args, error="DUPLICATE_NOTE_ID")
        self.assertIn("60-cases/duplicate.md", result)
        self.assertIn("60-cases/promoted.md", result)
        self.assertEqual(row, rows(ws)[1])
        duplicate.unlink()
        recovered = write(ws, args)
        self.assertEqual(row["note_id"], recovered["note_id"])
        self.assertEqual("60-cases/promoted.md", recovered["rel_path"])
        self.assertEqual(recovered, write(ws, args))
        self.assertEqual([path], [p for p in ws.vault.rglob("*.md") if row["note_id"] in p.read_text()])
        self.assertEqual("WRITTEN", rows(ws)[1]["write_state"])

    def test_mode_07_unpublished_and_repair_controls(self):
        ws = self.ws
        directory = ws.vault / "60-cases"
        for index, phase in enumerate((None, "reserved", "staged")):
            args = case(index)
            if phase:
                row = self.interrupt(args, phase)
            if phase != "staged":
                directory.rename(ws.root / str(index))
                execute(ws, ws.entry, "init")
                self.assertTrue((directory / ".gitkeep").is_file())
            receipt = write(ws, args)
            if phase:
                self.assertEqual(row["note_id"], receipt["note_id"])
        args = case("change")
        row = self.interrupt(args, "staged")
        template = self.template.read_text()
        self.template.write_text("invalid")
        self.assertNotIn("retry_with_new_request_id", write(ws, args, error="VAULT_UNAVAILABLE"))
        self.template.write_text(template + "\n## 新要求\n")
        result = write(ws, args, error="INVALID_ARGUMENT")
        self.assertIs(json.loads(result.splitlines()[-1])["retry_with_new_request_id"], True)
        fixed = dict(args, body_md=BODY + "\n## 新要求\n补充记录。")
        write(ws, fixed, error="IDEMPOTENCY_CONFLICT")
        write(ws, dict(fixed, request_id="corrected"))
        self.assertEqual(row, next(r for r in rows(ws) if r["request_id"] == "change"))
        self.assertEqual(4, len(list((ws.vault / "00-inbox").glob("*.md"))))

    def test_mode_07_invalid_registration_blocks_repair(self):
        ws = self.ws
        args = case("damaged")
        self.interrupt(args, "reserved")
        with closing(sqlite3.connect(ws.state / "draft_state.sqlite")) as conn, conn:
            conn.execute("UPDATE draft_idempotency SET response_json='[]'")
        write(ws, args, error="KB_DEGRADED")
        directory = ws.vault / "20-decisions"
        directory.rename(ws.root / "moved")
        execute(ws, ws.entry, "init", error="KB_DEGRADED")
        self.assertFalse(directory.exists())

    def test_mode_07_directory_alias_cannot_hide_published_draft(self):
        ws = self.ws
        args = case("alias")
        row = self.interrupt(args, "published")
        directory = ws.vault / "60-cases"
        path = (ws.vault / row["initial_rel_path"]).rename(directory / "edited.md")
        replacement = directory / "new"
        replacement.write_bytes(path.read_bytes())
        replacement.replace(path)
        archive = directory.rename(ws.vault / "archive")
        directory.symlink_to(archive, target_is_directory=True)
        for changed in (False, True):
            if changed:
                self.template.write_text(self.template.read_text() + "\n## 新要求\n")
            result = write(ws, args, error="VAULT_UNAVAILABLE")
            self.assertIn("60-cases", result)
            self.assertNotIn("retry_with_new_request_id", result)
            self.assertEqual([row], rows(ws))
            self.assertEqual([], list((ws.vault / "00-inbox").glob("*.md")))
        directory.unlink()
        archive.rename(directory)
        self.assertEqual("60-cases/edited.md", write(ws, args)["rel_path"])

    def test_mode_07_orphan_database_files_are_not_a_fresh_workspace(self):
        ws = self.ws
        args = case("orphan")
        row = self.interrupt(args, "published")
        folder = ws.vault / "60-cases"
        hidden = folder.rename(ws.root / "original")
        database = ws.state / "draft_state.sqlite"
        retained = database.rename(ws.root / "saved-database")
        for suffix in ("-wal", "-shm", "-journal"):
            companion = ws.state / (database.name + suffix)
            companion.write_bytes(b"unavailable recovery evidence")
            before = snapshot_paths(ws.state, ws.vault)
            execute(ws, ws.entry, "init", error="KB_DEGRADED")
            write(ws, args, error="KB_DEGRADED")
            self.assertNotIn("retry_with_new_request_id", write(ws, dict(args, body_md="bad"), error="KB_DEGRADED"))
            self.assertEqual(before, snapshot_paths(ws.state, ws.vault))
            companion.unlink()
        retained.rename(database)
        hidden.rename(folder)
        self.assertEqual(row["note_id"], write(ws, args)["note_id"])

    def test_case_06_reused_release_must_be_executable(self):
        ws = self.ws
        upgrade = [REPO / "scripts/upgrade.sh", build_package(ws.root)]
        execute(ws, *upgrade)
        command = ws.entry.resolve()
        command.chmod(0o644)
        index = ws.vault / "INDEX.md"
        index.unlink()
        before = snapshot_paths(ws.state, ws.vault, ws.entry, ws.skill)
        for options in (["--dry-run"], []):
            message = execute(ws, *upgrade, *options, error="UPGRADE_ERROR")
            self.assertIn(str(command), message)
            self.assertEqual(before, snapshot_paths(ws.state, ws.vault, ws.entry, ws.skill))
        command.chmod(0o755)
        execute(ws, *upgrade)
        self.assertTrue(index.is_file())

    def test_mode_07_pending_cannot_claim_an_indexed_receipt(self):
        ws = self.ws
        args = case("contradiction")
        self.interrupt(args, "reserved")
        with closing(sqlite3.connect(ws.state / "draft_state.sqlite")) as conn, conn:
            conn.execute("UPDATE draft_idempotency SET indexed=1")
        (ws.vault / "10-research").rename(ws.root / "moved")
        execute(ws, ws.entry, "init", error="KB_DEGRADED")
        self.assertFalse((ws.vault / "10-research").exists())
        write(ws, args, error="KB_DEGRADED")
