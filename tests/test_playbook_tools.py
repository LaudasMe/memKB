"""V1.3 acceptance for external tool entrypoints (AT-PT-01 through AT-PT-15)."""

import builtins
import hashlib
import json
import os
import pwd
import sqlite3
import stat
import subprocess
import sys
import unittest
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

import run_isolated
from helpers import REPO, WorkspaceFixture, isolated_workspace, snapshot_paths
from memkb import contracts, kb_draft, kb_parser, kb_resources, kb_store, ops, ops_doctor, runtime, usage_stats
from memkb.runtime import MemKBError, resolve_runtime_paths


BODY = (
    "## 适用条件\n用于隔离测试。\n\n"
    "## 操作步骤\n检查工具入口。\n\n"
    "## 结果验证\n核对测试回执。\n"
)


class PlaybookToolTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.ws = stack.enter_context(isolated_workspace())
        stack.enter_context(patch.dict(os.environ, self.ws.env, clear=True))
        ops.init_workspace()
        self.config_path = self.ws.state / "config.json"
        self.tools = self.ws.root / "tools"
        self.tools.mkdir()

    def cli(self, *args, env=None):
        return self.ws.run([str(self.ws.entry), *args], env=env)

    def draft_args(self, request_id="pt-draft", **overrides):
        args = {
            "request_id": request_id,
            "title": f"Tool fixture {request_id}",
            "doc_type": "playbook",
            "summary": "Synthetic playbook for tool acceptance",
            "body_md": BODY,
            "tags": ["tool-fixture"],
            "sources": [],
            "source_note": "Isolated test fixture",
            "supersedes": None,
        }
        args.update(overrides)
        return args

    def draft_rows(self):
        database = self.ws.state / kb_draft.DRAFT_DATABASE
        if not database.exists():
            return []
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            return [dict(row) for row in connection.execute("SELECT * FROM draft_idempotency ORDER BY request_id")]

    def assert_memkb_error(self, code, action, *args, **kwargs):
        with self.assertRaises(MemKBError) as raised:
            action(*args, **kwargs)
        self.assertEqual(code, raised.exception.code, str(raised.exception))
        return raised.exception

    def note(self, rel_path, *, entrypoint_yaml=None, doc_type="playbook", status="verified", body=BODY, title=None):
        note = self.ws.vault / rel_path
        note.parent.mkdir(parents=True, exist_ok=True)
        fields = [
            f"id: {json.dumps(note.stem)}",
            f"title: {json.dumps(title or note.stem, ensure_ascii=False)}",
            "summary: Tool acceptance fixture",
            "tags: [tool-fixture]",
            "updated_at: 2026-12-26",
        ]
        if status is not None:
            fields.append(f"status: {status}")
        if doc_type is not None:
            fields.append(f"type: {doc_type}")
        if entrypoint_yaml is not None:
            fields.append(f"tool_entrypoint: {entrypoint_yaml}")
        note.write_text("\n".join(["---", *fields, "---", body]), encoding="utf-8")
        return note

    def set_persistent_root(self, value):
        data = json.loads(self.config_path.read_text(encoding="utf-8"))
        data["tools_root"] = value
        self.config_path.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")

    def test_at_pt_01_entrypoint_argument_validation(self):
        invalid_values = (
            "", "   ", " run.py", "run.py ", 7, True, ["run.py"], {},
            "a\0b", "a\nb", "a\tb", "a\x1fb", "a\x7fb",
        )
        with patch.object(kb_draft, "draft_lock", wraps=kb_draft.draft_lock) as lock:
            for doc_type in ("research", "decision", "concept", "kit", "case"):
                with self.subTest(doc_type=doc_type):
                    args = self.draft_args(doc_type=doc_type, tool_entrypoint="run.py")
                    if doc_type == "kit":
                        args["template_files"] = ["_assets/kits/fixture.md"]
                    self.assert_memkb_error("INVALID_ARGUMENT", kb_draft.kb_write_draft, **args)
            for value in invalid_values:
                args = self.draft_args(tool_entrypoint=value)
                dispatch_args = {key: item for key, item in args.items() if item is not None}
                with self.subTest(entrypoint=value, api="python"):
                    self.assert_memkb_error("INVALID_ARGUMENT", kb_draft.kb_write_draft, **args)
                with self.subTest(entrypoint=value, api="dispatch"):
                    self.assert_memkb_error("INVALID_ARGUMENT", contracts.dispatch, "kb_write_draft", dispatch_args)
        lock.assert_not_called()
        self.assertFalse((self.ws.state / kb_draft.DRAFT_LOCK).exists())
        self.assertFalse((self.ws.state / kb_draft.DRAFT_DATABASE).exists())
        self.assertEqual([], self.draft_rows())

    def test_at_pt_02_legacy_playbook_hash_and_historical_replay(self):
        old_args = self.draft_args("pt02-historical")
        old_payload = {
            key: old_args.get(key, [] if key == "sources" else None)
            for key in ("title", "doc_type", "summary", "body_md", "tags", "sources", "source_note", "supersedes")
        }

        def payload_hash(payload):
            canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

        expected_old_hash = payload_hash(old_payload)
        old_note_id = "kb-20251201-abcdef"
        old_path = f"00-inbox/{old_note_id}.md"
        self.note(old_path, status="draft", body=old_args["body_md"])
        old_receipt = {"saved": True, "note_id": old_note_id, "rel_path": old_path, "indexed": True}
        timestamp = "2025-12-01T00:00:00Z"
        with closing(sqlite3.connect(self.ws.state / kb_draft.DRAFT_DATABASE)) as db, db:
            kb_draft.initialize_schema(db)
            db.execute(
                """
                INSERT INTO draft_idempotency
                  (request_id, payload_hash, note_id, initial_rel_path, write_state, indexed,
                   response_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'WRITTEN', 1, ?, ?, ?)
                """,
                (
                    old_args["request_id"], expected_old_hash, old_note_id, old_path,
                    json.dumps(old_receipt), timestamp, timestamp,
                ),
            )

        self.assertEqual(old_receipt, kb_draft.kb_write_draft(**old_args))
        self.assert_memkb_error(
            "IDEMPOTENCY_CONFLICT", kb_draft.kb_write_draft, **old_args, tool_entrypoint="run.py",
        )
        new_receipt = kb_draft.kb_write_draft(**dict(old_args, request_id="pt02-no-entrypoint"))
        self.assertEqual(set(old_receipt), set(new_receipt))
        new_text = (self.ws.vault / new_receipt["rel_path"]).read_text(encoding="utf-8")
        parsed = kb_parser.parse_frontmatter(new_text)
        self.assertFalse(parsed.parse_error)
        self.assertNotIn("tool_entrypoint", parsed.fields)
        self.assertNotIn("\ntool_entrypoint:", new_text)

        self.set_persistent_root(str(self.tools))
        with_entrypoint = dict(old_args, request_id="pt02-missing", tool_entrypoint="run.py")
        missing_receipt = kb_draft.kb_write_draft(**with_entrypoint)
        self.assertEqual(["TOOL_ENTRYPOINT_NOT_FOUND"], missing_receipt["warnings"])
        self.assert_memkb_error(
            "IDEMPOTENCY_CONFLICT", kb_draft.kb_write_draft,
            **dict(with_entrypoint, tool_entrypoint="changed.py"),
        )

        (self.tools / "run.py").touch()
        found_receipt = kb_draft.kb_write_draft(**dict(with_entrypoint, request_id="pt02-found"))
        self.assertNotIn("warnings", found_receipt)
        self.set_persistent_root(None)
        unconfigured_receipt = kb_draft.kb_write_draft(**dict(with_entrypoint, request_id="pt02-unconfigured"))
        self.assertEqual(["TOOLS_ROOT_NOT_CONFIGURED"], unconfigured_receipt["warnings"])
        self.assertEqual(missing_receipt, kb_draft.kb_write_draft(**with_entrypoint))

        expected_tool_hash = payload_hash(dict(old_payload, tool_entrypoint="run.py"))
        self.assertNotEqual(expected_old_hash, expected_tool_hash)
        self.assertEqual(
            {
                "pt02-historical": expected_old_hash,
                "pt02-no-entrypoint": expected_old_hash,
                "pt02-missing": expected_tool_hash,
                "pt02-found": expected_tool_hash,
                "pt02-unconfigured": expected_tool_hash,
            },
            {row["request_id"]: row["payload_hash"] for row in self.draft_rows()},
        )

    def test_at_pt_03_static_entrypoint_boundaries(self):
        blocked_paths = (
            "/abs/run.py", "~", "~/run.py", "C:/run.py", "a/C:/run.py", ".", "..",
            "a/./run.py", "a/../run.py", "a\\run.py", "a//run.py", "dir/",
        )
        with patch.object(kb_draft, "draft_lock", wraps=kb_draft.draft_lock) as lock:
            for value in blocked_paths:
                with self.subTest(entrypoint=value):
                    self.assert_memkb_error(
                        "PATH_BOUNDARY_VIOLATION", kb_draft.kb_write_draft,
                        **self.draft_args(tool_entrypoint=value),
                    )
        lock.assert_not_called()
        self.assertFalse((self.ws.state / kb_draft.DRAFT_DATABASE).exists())
        self.assertEqual([], self.draft_rows())

    def test_at_pt_04_overlapping_roots_are_rejected(self):
        self.note("30-playbooks/pt04-root.md", entrypoint_yaml='"run.py"')
        for root, source in (
            (self.ws.vault, "env"),
            (self.ws.root, "config"),
            (self.ws.vault / "nested-tools", "env"),
            (self.ws.state, "config"),
            (self.ws.state / "nested-tools", "env"),
            (Path("/"), "config"),
        ):
            with self.subTest(root=root, source=source):
                self.set_persistent_root(str(root) if source == "config" else None)
                override = {"MEMKB_TOOLS_ROOT": str(root)} if source == "env" else {}
                with patch.dict(os.environ, override):
                    self.assert_memkb_error(
                        "PATH_BOUNDARY_VIOLATION", kb_draft.kb_write_draft,
                        **self.draft_args(tool_entrypoint="run.py"),
                    )
                    result = kb_store.kb_read(target="pt04-root")
                self.assertEqual("unavailable", result["tool_status"])
                self.assertEqual(["TOOLS_ROOT_UNAVAILABLE"], result["warnings"])
                self.assertNotIn("resolved_tool", result)
        self.assertEqual([], self.draft_rows())

    def test_at_pt_04_workspace_aliases_cannot_bind_an_external_root(self):
        (self.tools / "run.py").touch()
        self.note("30-playbooks/pt04-workspace-alias.md", entrypoint_yaml='"run.py"')
        for workspace_root in (self.ws.state, self.ws.vault):
            alias = workspace_root / "external-tool-alias"
            alias.symlink_to(self.tools)
            child = workspace_root / "existing-directory"
            child.mkdir()
            original_stat = Path.stat

            def stat_without_following_alias(path, *args, **kwargs):
                if path.name == alias.name:
                    self.fail("Tools root overlap must be detected before following the alias")
                return original_stat(path, *args, **kwargs)

            for supplied in (alias, child / ".." / alias.name):
                with self.subTest(supplied=supplied), patch.object(Path, "stat", stat_without_following_alias):
                    self.set_persistent_root(str(supplied))
                    error = self.assert_memkb_error(
                        "PATH_BOUNDARY_VIOLATION", ops.init_workspace, tools_root=str(supplied),
                    )
                    self.assertEqual({"reason": "root_boundary_violation"}, error.details)
                    self.assert_memkb_error(
                        "PATH_BOUNDARY_VIOLATION", kb_draft.kb_write_draft,
                        **self.draft_args(tool_entrypoint="run.py"),
                    )
                    result = kb_store.kb_read(target="pt04-workspace-alias")
                    self.assertEqual("unavailable", result["tool_status"])
                    self.assertEqual(["TOOLS_ROOT_UNAVAILABLE"], result["warnings"])
                    self.assertNotIn("resolved_tool", result)
        self.assertEqual([], self.draft_rows())

    def test_at_pt_04_tools_root_rejects_non_directory_and_missing_parent_traversal(self):
        readme = self.ws.root / "README.md"
        readme.touch()
        self.note("30-playbooks/pt04-root-components.md", entrypoint_yaml='"run.py"')
        for invalid in (readme, readme / ".." / self.tools.name, self.ws.root / "nonexistent" / ".." / self.tools.name):
            with self.subTest(invalid=invalid):
                error = self.assert_memkb_error(
                    "PATH_BOUNDARY_VIOLATION", ops.init_workspace, tools_root=str(invalid),
                )
                self.assertEqual({"reason": "root_inaccessible"}, error.details)
                self.assertNotIn(str(invalid), str(error))
                with patch.dict(os.environ, {"MEMKB_TOOLS_ROOT": str(invalid)}):
                    root_check = kb_resources.inspect_tools_root(resolve_runtime_paths())
                    self.assertEqual("root_inaccessible", root_check["reason"])
                    result = kb_store.kb_read(target="pt04-root-components")
                self.assertEqual("unavailable", result["tool_status"])
                self.assertEqual(["TOOLS_ROOT_UNAVAILABLE"], result["warnings"])
                self.assertNotIn("resolved_tool", result)

    def test_at_pt_04_symlink_hops_and_non_regular_files(self):
        safe = self.tools / "safe"
        safe.mkdir()
        target = safe / "run.py"
        target.touch()
        outside = self.ws.root / "outside-tools"
        outside.mkdir()
        (self.tools / "a").symlink_to(outside)
        (outside / "b").symlink_to(safe)
        (outside / "jump").symlink_to(target)
        (self.tools / "chain").symlink_to(outside / "jump")
        (self.tools / "dangling").symlink_to(outside / "missing")
        (self.tools / "after-missing").symlink_to("missing/../escape-after-missing")
        (self.tools / "escape-after-missing").symlink_to("../outside-tools/missing")
        (self.tools / "missing-but-contained").symlink_to("missing/../safe/run.py")
        (self.tools / "loop-a").symlink_to("loop-b")
        (self.tools / "loop-b").symlink_to("loop-a")
        os.mkfifo(self.tools / "fifo")

        def read_entry(value):
            self.note("30-playbooks/pt04-entry.md", entrypoint_yaml=json.dumps(value))
            return kb_store.kb_read(target="pt04-entry")

        with patch.dict(os.environ, {"MEMKB_TOOLS_ROOT": str(self.tools)}):
            missing = read_entry("missing-but-contained")
            self.assertEqual("missing", missing["tool_status"])
            self.assertEqual(["TOOL_ENTRYPOINT_NOT_FOUND"], missing["warnings"])
            self.assertNotIn("resolved_tool", missing)
            for entry, status, warning, error in (
                ("a/b/run.py", "blocked", "TOOL_ENTRYPOINT_BOUNDARY_VIOLATION", "PATH_BOUNDARY_VIOLATION"),
                ("a/b/missing.py", "blocked", "TOOL_ENTRYPOINT_BOUNDARY_VIOLATION", "PATH_BOUNDARY_VIOLATION"),
                ("chain", "blocked", "TOOL_ENTRYPOINT_BOUNDARY_VIOLATION", "PATH_BOUNDARY_VIOLATION"),
                ("dangling", "blocked", "TOOL_ENTRYPOINT_BOUNDARY_VIOLATION", "PATH_BOUNDARY_VIOLATION"),
                ("after-missing", "blocked", "TOOL_ENTRYPOINT_BOUNDARY_VIOLATION", "PATH_BOUNDARY_VIOLATION"),
                ("safe", "unavailable", "TOOL_ENTRYPOINT_UNAVAILABLE", "INVALID_ARGUMENT"),
                ("fifo", "unavailable", "TOOL_ENTRYPOINT_UNAVAILABLE", "INVALID_ARGUMENT"),
                ("loop-a", "unavailable", "TOOL_ENTRYPOINT_UNAVAILABLE", None),
            ):
                with self.subTest(entrypoint=entry):
                    result = read_entry(entry)
                    self.assertEqual(status, result["tool_status"])
                    self.assertEqual([warning], result["warnings"])
                    self.assertNotIn("resolved_tool", result)
                    args = self.draft_args(tool_entrypoint=entry)
                    if error:
                        self.assert_memkb_error(error, kb_draft.kb_write_draft, **args)
                        self.assertEqual([], self.draft_rows())
                    else:
                        receipt = kb_draft.kb_write_draft(**args)
                        row, = self.draft_rows()
                        self.assertTrue(receipt["saved"])
                        self.assertEqual([warning], receipt["warnings"])
                        self.assertEqual("WRITTEN", row["write_state"])
                        self.assertEqual(receipt, json.loads(row["response_json"]))

            if sys.platform == "darwin":
                for alias in (Path("/var"), Path("/tmp")):
                    resolved_alias = alias.resolve()
                    if resolved_alias != alias and resolved_alias in target.parents:
                        with self.subTest(alias=alias):
                            link = "alias-" + alias.name
                            (self.tools / link).symlink_to(alias / target.relative_to(resolved_alias))
                            result = read_entry(link)
                            self.assertEqual("found", result["tool_status"])
                            self.assertEqual([], result["warnings"])
                            self.assertEqual(
                                {"relative_path": link, "resolved_path": str(target)}, result["resolved_tool"],
                            )

    def test_at_pt_04_replaced_parent_is_not_reported_found(self):
        parent = self.tools / "original"
        parent.mkdir()
        (parent / "run.py").touch()
        outside = self.ws.root / "outside"
        outside.mkdir()
        (outside / "run.py").touch()
        self.set_persistent_root(str(self.tools))
        paths = resolve_runtime_paths()
        replaced = False

        def intercept(stat_file):
            def change_parent(path, *args, **kwargs):
                nonlocal replaced
                if not replaced and path in ("run.py", str(parent / "run.py"), parent / "run.py"):
                    parent.rename(self.tools / "retired")
                    parent.symlink_to(outside)
                    replaced = True
                return stat_file(path, *args, **kwargs)
            return change_parent

        with patch.object(os, "stat", intercept(os.stat)), patch.object(os, "lstat", intercept(os.lstat)):
            result = kb_resources.inspect_tool_entrypoint(paths, "original/run.py")
        self.assertTrue(replaced)
        self.assertIn(result["tool_status"], {"unavailable", "blocked"})
        self.assertIsNone(result["resolved_tool"])

    def test_at_pt_04_unreadable_terminal_directory_is_not_a_regular_tool(self):
        terminal = self.tools / "unreadable-terminal"
        terminal.mkdir()
        self.addCleanup(terminal.chmod, 0o700)
        terminal.chmod(0o000)
        (self.tools / "directory-link").symlink_to(terminal.name)
        (self.tools / "directory-slash").symlink_to(f"{terminal.name}/")
        (self.tools / "directory-dot").symlink_to(f"{terminal.name}/.")
        self.set_persistent_root(str(self.tools))
        paths = resolve_runtime_paths()
        native_open = os.open
        attempted = []

        def deny_terminal(path, *args, **kwargs):
            if Path(path).name == terminal.name:
                attempted.append(path)
                raise PermissionError("Cannot open the test directory")
            return native_open(path, *args, **kwargs)

        for entrypoint in (terminal.name, "directory-link", "directory-slash", "directory-dot"):
            with self.subTest(entrypoint=entrypoint), patch.object(os, "open", side_effect=deny_terminal):
                result = kb_resources.inspect_tool_entrypoint(paths, entrypoint)
                self.assertEqual("unavailable", result["tool_status"])
                self.assertEqual("not_regular_file", result["reason"])
                self.assertIsNone(result["resolved_tool"])
                self.note("30-playbooks/terminal-directory.md", entrypoint_yaml=json.dumps(entrypoint))
                result = kb_store.kb_read(target="terminal-directory")
                self.assertEqual("unavailable", result["tool_status"])
                self.assertEqual(["TOOL_ENTRYPOINT_UNAVAILABLE"], result["warnings"])
                self.assertNotIn("resolved_tool", result)
                self.assert_memkb_error(
                    "INVALID_ARGUMENT", kb_draft.kb_write_draft, **self.draft_args(tool_entrypoint=entrypoint),
                )
        self.assertEqual([], attempted)
        self.assertEqual([], self.draft_rows())

    def test_at_pt_04_close_failures_attempt_every_descriptor_and_are_redacted(self):
        deepest = self.tools / "level-one" / "level-two"
        deepest.mkdir(parents=True)
        (deepest / "run.py").touch()
        (deepest / "escape.py").symlink_to(self.ws.root / "outside.py")
        (deepest / "terminal").mkdir()
        self.set_persistent_root(str(self.tools))
        paths = resolve_runtime_paths()
        root_check = kb_resources.inspect_tools_root(paths)
        self.assertEqual("ready", root_check["status"])
        native_open, native_close = os.open, os.close
        secret = "PRIVATE_CLOSE_FAILURE"

        for component, failure in ((deepest.name, FileNotFoundError(secret)), (self.tools.name, OSError(secret))):
            for name, status, reason, warning in (
                ("run.py", "unavailable", "inaccessible", "TOOL_ENTRYPOINT_UNAVAILABLE"),
                ("missing.py", "unavailable", "inaccessible", "TOOL_ENTRYPOINT_UNAVAILABLE"),
                ("escape.py", "blocked", "boundary_violation", "TOOL_ENTRYPOINT_BOUNDARY_VIOLATION"),
                ("terminal", "unavailable", "not_regular_file", "TOOL_ENTRYPOINT_UNAVAILABLE"),
            ):
                with self.subTest(component=component, name=name):
                    opened = []
                    closed = []

                    def record_open(path, *args, **kwargs):
                        descriptor = native_open(path, *args, **kwargs)
                        opened.append((Path(path).name, descriptor))
                        return descriptor

                    def fail_after_close(descriptor):
                        closed.append(descriptor)
                        native_close(descriptor)
                        if (component, descriptor) in opened:
                            raise failure

                    with patch.object(os, "open", side_effect=record_open), patch.object(
                        os, "close", side_effect=fail_after_close,
                    ):
                        result = kb_resources.inspect_tool_entrypoint(
                            paths, f"level-one/level-two/{name}", root_check=root_check,
                        )
                    self.assertIn(component, {part for part, _ in opened})
                    self.assertEqual([descriptor for _, descriptor in reversed(opened)], closed)
                    self.assertEqual(status, result["tool_status"])
                    self.assertEqual(reason, result["reason"])
                    self.assertEqual([warning], result["warnings"])
                    self.assertIsNone(result["resolved_tool"])
                    self.assertNotIn(secret, repr(result))

    def test_at_pt_04_cached_root_identity_must_match_reopened_directory(self):
        (self.tools / "run.py").touch()
        self.set_persistent_root(str(self.tools))
        paths = resolve_runtime_paths()
        root_check = kb_resources.inspect_tools_root(paths)
        self.assertEqual("ready", root_check["status"])
        original = self.tools.stat()
        self.assertEqual((original.st_dev, original.st_ino), root_check["root_identity"])
        self.tools.rename(self.ws.root / "retired-tools")
        self.tools.mkdir()
        (self.tools / "run.py").touch()
        result = kb_resources.inspect_tool_entrypoint(paths, "run.py", root_check=root_check)
        self.assertEqual("unavailable", result["tool_status"])
        self.assertEqual("root_inaccessible", result["reason"])
        self.assertIsNone(result["resolved_tool"])

    def test_at_pt_04_unix_socket_is_not_a_regular_tool(self):
        # Relative bind avoids the AF_UNIX pathname limit in temporary workspaces.
        command = self.ws.run(
            [sys.executable, "-I", "-B", "-c",
             "import socket; s = socket.socket(socket.AF_UNIX); s.bind('entry.sock'); s.close()"],
            cwd=self.tools,
        )
        self.assertEqual(0, command.returncode, command.stderr)
        self.assertTrue(stat.S_ISSOCK((self.tools / "entry.sock").lstat().st_mode))
        self.set_persistent_root(str(self.tools))
        self.note("30-playbooks/socket.md", entrypoint_yaml='"entry.sock"')
        result = kb_store.kb_read(target="socket")
        self.assertEqual("unavailable", result["tool_status"])
        self.assertEqual(["TOOL_ENTRYPOINT_UNAVAILABLE"], result["warnings"])
        self.assertNotIn("resolved_tool", result)
        self.assert_memkb_error(
            "INVALID_ARGUMENT", kb_draft.kb_write_draft, **self.draft_args(tool_entrypoint="entry.sock"),
        )
        self.assertEqual([], self.draft_rows())

    def test_at_pt_05_tool_root_failures_do_not_break_other_operations(self):
        self.note("30-playbooks/ordinary.md", title="Ordinary lookup fixture")
        before = resolve_runtime_paths()
        inaccessible = self.tools / "unreadable"
        inaccessible.mkdir()
        original_mode = stat.S_IMODE(inaccessible.stat().st_mode)
        self.addCleanup(inaccessible.chmod, original_mode)
        inaccessible.chmod(0o000)
        self.assertEqual(0, stat.S_IMODE(inaccessible.stat().st_mode))

        open_directory = os.open

        def deny_unreadable(path, flags, *args, **kwargs):
            if not isinstance(path, int) and Path(path) == inaccessible:
                raise PermissionError("permission denied for fixture directory")
            return open_directory(path, flags, *args, **kwargs)

        cases = (
            (str(self.tools / "absent"), "root_inaccessible"),
            (str(inaccessible), "root_inaccessible"),
            ("relative/tools", "root_boundary_violation"),
            (123, "root_boundary_violation"),
        )
        for index, (configured, expected_reason) in enumerate(cases):
            with self.subTest(configured=configured), ExitStack() as stack:
                self.set_persistent_root(configured)
                after = resolve_runtime_paths()
                self.assertEqual(before, after)
                self.assertNotEqual((before.tools_root, before.tools_root_error),
                                    (after.tools_root, after.tools_root_error))
                if configured == str(inaccessible) and os.geteuid() == 0:
                    stack.enter_context(patch("memkb.kb_resources.os.open", side_effect=deny_unreadable))
                root = kb_resources.inspect_tools_root(after)
                self.assertEqual(("unavailable", expected_reason), (root["status"], root["reason"]))

                self.assertEqual([], contracts.dispatch("pref_read", {})["preferences"])
                playbooks = kb_store.kb_map(paths=before)["types"]["playbook"]
                self.assertEqual(1, playbooks["verified_count"])
                results = kb_store.kb_search(query="Ordinary lookup fixture", paths=before)["results"]
                self.assertEqual(["ordinary"], [item["target"] for item in results])
                self.assertEqual(BODY, kb_store.kb_read(target="ordinary", paths=before)["body_md"])
                receipt = kb_draft.kb_write_draft(paths=before, **self.draft_args(f"ordinary-{index}"))
                self.assertTrue(receipt["saved"])
                self.assertNotIn("warnings", receipt)
                stats = self.cli("stats", "--json")
                self.assertEqual(0, stats.returncode, stats.stderr)
                self.assertIn(json.loads(stats.stdout)["status"], {"ready", "warming_up"})

    def _interrupt_draft_publish(self, arguments, *, published):
        script = (
            "import json, os, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from memkb import kb_draft\n"
            "link = os.link\n"
            "after_link = sys.argv[3] == 'after'\n"
            "def interrupt(src, dst, *args, **kwargs):\n"
            "    if not src.startswith('.memkb-draft-'):\n"
            "        return link(src, dst, *args, **kwargs)\n"
            "    if after_link:\n"
            "        link(src, dst, *args, **kwargs)\n"
            "    os._exit(62 if after_link else 61)\n"
            "os.link = interrupt\n"
            "kb_draft.kb_write_draft(**json.loads(sys.argv[2]))\n"
        )
        child = self.ws.run(
            [sys.executable, "-I", "-B", "-c", script, str(REPO),
             json.dumps(arguments), "after" if published else "before"],
            env={**self.ws.env, "MEMKB_TOOLS_ROOT": str(self.tools)},
        )
        self.assertEqual(62 if published else 61, child.returncode, child.stderr)
        pending, = [row for row in self.draft_rows() if row["request_id"] == arguments["request_id"]]
        self.assertEqual("PENDING_WRITE", pending["write_state"])
        self.assertEqual(published, (self.ws.vault / pending["initial_rel_path"]).exists())
        self.assertEqual(["TOOL_ENTRYPOINT_NOT_FOUND"], json.loads(pending["response_json"])["warnings"])
        return pending

    def test_at_pt_06_placeholder_warnings_and_published_recovery(self):
        arguments = self.draft_args("unconfigured", tool_entrypoint="unconfigured.py")
        unconfigured = kb_draft.kb_write_draft(**arguments)
        self.assertEqual(["TOOLS_ROOT_NOT_CONFIGURED"], unconfigured["warnings"])
        self.assertEqual(unconfigured, json.loads(self.draft_rows()[0]["response_json"]))

        (self.tools / "loop.py").symlink_to("loop.py")
        with patch.dict(os.environ, {"MEMKB_TOOLS_ROOT": str(self.tools)}):
            for target, warning in (("absent.py", "TOOL_ENTRYPOINT_NOT_FOUND"),
                                    ("loop.py", "TOOL_ENTRYPOINT_UNAVAILABLE")):
                with self.subTest(target=target):
                    args = self.draft_args(target, tool_entrypoint=target)
                    receipt = kb_draft.kb_write_draft(**args)
                    self.assertEqual([warning], receipt["warnings"])
                    row, = [row for row in self.draft_rows() if row["request_id"] == target]
                    self.assertEqual("WRITTEN", row["write_state"])
                    self.assertEqual(receipt, json.loads(row["response_json"]))
                    self.assertEqual(receipt, kb_draft.kb_write_draft(**args))

            interrupted = self.draft_args("published", tool_entrypoint="later.py")
            pending = self._interrupt_draft_publish(interrupted, published=True)
            inbox = self.ws.vault / "00-inbox"
            published = {path.name: path.read_bytes() for path in inbox.glob("*.md")}
            (self.tools / "later.py").touch()
            template = self.ws.vault / "_templates/playbook.md"
            template.write_text(template.read_text(encoding="utf-8") + "\n## 新增验收章节\n", encoding="utf-8")
            with patch.object(kb_resources, "inspect_tool_entrypoint", wraps=kb_resources.inspect_tool_entrypoint) as inspect:
                recovered = kb_draft.kb_write_draft(**interrupted)
                inspect.assert_not_called()
            self.assertTrue(recovered["saved"])
            self.assertEqual(pending["note_id"], recovered["note_id"])
            self.assertEqual(pending["initial_rel_path"], recovered["rel_path"])
            self.assertEqual(["TOOL_ENTRYPOINT_NOT_FOUND"], recovered["warnings"])
            self.assertEqual(published, {path.name: path.read_bytes() for path in inbox.glob("*.md")})
            self.assertEqual([], list(inbox.glob(".memkb-draft-*.tmp")))
            row, = [row for row in self.draft_rows() if row["request_id"] == "published"]
            self.assertEqual("WRITTEN", row["write_state"])
            self.assertEqual(recovered, json.loads(row["response_json"]))

    def test_at_pt_07_unpublished_recovery_rechecks_current_target(self):
        inbox = self.ws.vault / "00-inbox"
        outside = self.ws.root / "outside.py"
        outside.touch()
        with patch.dict(os.environ, {"MEMKB_TOOLS_ROOT": str(self.tools)}):
            for request_id, first_blocked in (("missing-then-found", False), ("blocked-then-fixed", True)):
                with self.subTest(request_id=request_id):
                    entrypoint = f"{request_id}.py"
                    target = self.tools / entrypoint
                    arguments = self.draft_args(request_id, tool_entrypoint=entrypoint)
                    originals = set(inbox.glob("*.md"))
                    pending = self._interrupt_draft_publish(arguments, published=False)
                    if first_blocked:
                        target.symlink_to(outside)
                        self.assert_memkb_error("PATH_BOUNDARY_VIOLATION", kb_draft.kb_write_draft, **arguments)
                        blocked_row, = [row for row in self.draft_rows() if row["request_id"] == request_id]
                        self.assertEqual(pending, blocked_row)
                        self.assertEqual(originals, set(inbox.glob("*.md")))
                        target.unlink()
                    target.touch()
                    recovered = kb_draft.kb_write_draft(**arguments)
                    self.assertEqual(pending["note_id"], recovered["note_id"])
                    self.assertEqual(pending["initial_rel_path"], recovered["rel_path"])
                    self.assertEqual([], recovered.get("warnings", []))
                    published = self.ws.vault / recovered["rel_path"]
                    self.assertEqual({published}, set(inbox.glob("*.md")) - originals)
                    self.assertEqual([], list(inbox.glob(".memkb-draft-*.tmp")))
                    row, = [row for row in self.draft_rows() if row["request_id"] == request_id]
                    self.assertEqual("WRITTEN", row["write_state"])
                    self.assertEqual(recovered, json.loads(row["response_json"]))

    def test_at_pt_07_damaged_publication_refuses_a_second_draft(self):
        inbox = self.ws.vault / "00-inbox"
        for damage in ("truncated", "malformed-id", "moved", "only-staged-link"):
            with self.subTest(damage=damage):
                arguments = self.draft_args(damage, tool_entrypoint="missing.py")
                pending = self._interrupt_draft_publish(arguments, published=True)
                published = self.ws.vault / pending["initial_rel_path"]
                staging = inbox / json.loads(pending["response_json"])["staging"]["name"]
                observed = (self.ws.vault,)
                if damage == "malformed-id":
                    # Change the inode so this case relies on recognizing the damaged ID.
                    malformed = f'---\nid : "{pending["note_id"]}"\ntitle: "unterminated\n---\n'
                    replacement = inbox / f"{damage}.tmp"
                    replacement.write_text(malformed, encoding="utf-8")
                    replacement.replace(published)
                    staging.unlink()
                elif damage == "moved":
                    published.rename(self.ws.vault / "30-playbooks/damaged.md").write_bytes(b"")
                    staging.unlink()
                elif damage == "only-staged-link":
                    outside = self.ws.root / "moved-outside-scan.md"
                    published.rename(outside)
                    observed += (outside,)
                    staging.write_bytes(b"")
                else:
                    published.write_bytes(b"")

                before = snapshot_paths(*observed)
                state_before = self.draft_rows()
                error = self.assert_memkb_error("VAULT_UNAVAILABLE", kb_draft.kb_write_draft, **arguments)
                self.assertEqual("Existing draft publication cannot be confirmed; refusing duplicate draft", str(error))
                self.assertEqual(state_before, self.draft_rows())
                self.assertEqual(before, snapshot_paths(*observed))

    def test_at_pt_07_atomically_replaced_draft_with_damaged_id_is_not_republished(self):
        for damage, keep_staging in (
            ("lost-id", False), ("list-id", False), ("lost-id", True), ("list-id", True),
        ):
            with self.subTest(damage=damage, keep_staging=keep_staging):
                arguments = self.draft_args(f"{damage}-{keep_staging}", tool_entrypoint="missing.py")
                pending = self._interrupt_draft_publish(arguments, published=True)
                published = self.ws.vault / pending["initial_rel_path"]
                staging = json.loads(pending["response_json"])["staging"]
                original_inode = published.stat().st_ino
                lines = published.read_text(encoding="utf-8").splitlines(keepends=True)
                self.assertTrue(lines[1].startswith("id: "))
                lines[1] = "" if damage == "lost-id" else f'id: [{pending["note_id"]}]\n'
                replacement = published.with_suffix(".replacement")
                replacement.write_text("".join(lines), encoding="utf-8")
                replacement.replace(published)
                staged_path = published.parent / staging["name"]
                self.assertEqual(1, staged_path.stat().st_nlink)
                if not keep_staging:
                    staged_path.unlink()
                self.assertNotEqual(original_inode, published.stat().st_ino)

                edited = kb_store.read_note(resolve_runtime_paths(), pending["initial_rel_path"]).note
                self.assertIsNone(edited.parse_error)
                self.assertIsNone(edited.doc_id)
                self.assertEqual(("id",) if damage == "list-id" else (), edited.invalid_fields)
                before = snapshot_paths(self.ws.vault)
                expected = self.draft_rows()
                error = self.assert_memkb_error("VAULT_UNAVAILABLE", kb_draft.kb_write_draft, **arguments)
                self.assertEqual("Existing draft publication cannot be confirmed; refusing duplicate draft", str(error))
                self.assertEqual(expected, self.draft_rows())
                self.assertEqual(before, snapshot_paths(self.ws.vault))

    def test_at_pt_07_recovery_suffixes_confirmed_independent_collisions(self):
        for published in (False, True):
            with self.subTest(published=published):
                arguments = self.draft_args(f"collision-{published}", tool_entrypoint="missing.py")
                pending = self._interrupt_draft_publish(arguments, published=published)
                planned = self.ws.vault / pending["initial_rel_path"]
                staging = json.loads(pending["response_json"])["staging"]
                staged_path = planned.parent / staging["name"]
                independent = self.note(f"00-inbox/kb-20261226-abcde{int(published)}.md", status="draft")
                independent.replace(planned)
                self.assertEqual(1, staged_path.stat().st_nlink)
                if published:
                    staged_path.unlink()
                before = snapshot_paths(planned)
                receipt = kb_draft.kb_write_draft(**arguments)
                self.assertEqual(pending["note_id"], receipt["note_id"])
                self.assertEqual(f"00-inbox/{planned.stem}-2.md", receipt["rel_path"])
                self.assertEqual(before, snapshot_paths(planned))

    def test_at_pt_07_draft_uses_tool_root_added_while_acquiring_lock(self):
        outside = self.ws.root / "outside.py"
        outside.touch()
        (self.tools / "entry.py").symlink_to(outside)
        original_lock = kb_draft.draft_lock

        @contextmanager
        def wait_for_supplement(paths):
            self.assertIsNone(paths.tools_root)
            completed = self.cli("init", "--tools-root", str(self.tools))
            self.assertEqual(0, completed.returncode, completed.stderr)
            with original_lock(paths) as descriptor:
                yield descriptor

        with patch.object(kb_draft, "draft_lock", side_effect=wait_for_supplement):
            self.assert_memkb_error(
                "PATH_BOUNDARY_VIOLATION", kb_draft.kb_write_draft,
                **self.draft_args("late-config", tool_entrypoint="entry.py"),
            )
        self.assertEqual([], self.draft_rows())
        self.assertEqual([], list((self.ws.vault / "00-inbox").glob("*.md")))

    def test_at_pt_07_new_draft_rechecks_tool_config_after_scan(self):
        inbox = self.ws.vault / "00-inbox"
        database = self.ws.state / kb_draft.DRAFT_DATABASE
        (self.tools / "directory").mkdir()
        outside = self.ws.root / "outside.py"
        outside.touch()
        (self.tools / "escape.py").symlink_to(outside)
        scan_vault = kb_store.scan_vault

        for entrypoint, code in (
            ("directory", "INVALID_ARGUMENT"),
            ("escape.py", "PATH_BOUNDARY_VIOLATION"),
            ("missing.py", None),
        ):
            with self.subTest(entrypoint=entrypoint):
                self.set_persistent_root(None)
                supplemented = False

                def scan_then_supplement(paths, *args, **kwargs):
                    nonlocal supplemented
                    snapshot = scan_vault(paths, *args, **kwargs)
                    if not supplemented:
                        self.assertIsNone(paths.tools_root)
                        self.assertFalse(database.exists())
                        result = self.cli("init", "--tools-root", str(self.tools))
                        self.assertEqual(0, result.returncode, result.stderr)
                        supplemented = True
                    return snapshot

                arguments = self.draft_args(entrypoint, tool_entrypoint=entrypoint)
                with patch.object(kb_store, "scan_vault", side_effect=scan_then_supplement):
                    if code:
                        self.assert_memkb_error(code, kb_draft.kb_write_draft, **arguments)
                        self.assertFalse(database.exists())
                        self.assertEqual([], list(inbox.glob("*.md")))
                    else:
                        receipt = kb_draft.kb_write_draft(**arguments)
                        self.assertEqual(["TOOL_ENTRYPOINT_NOT_FOUND"], receipt["warnings"])
                        row, = self.draft_rows()
                        self.assertEqual("WRITTEN", row["write_state"])
                        self.assertEqual(receipt, json.loads(row["response_json"]))
                self.assertTrue(supplemented)

    def test_at_pt_07_publish_rechecks_tool_config_and_stages_new_warnings(self):
        inbox = self.ws.vault / "00-inbox"
        (self.tools / "directory").mkdir()
        (self.tools / "escape.py").symlink_to(self.ws.root / "outside.py")
        real_fsync = os.fsync
        real_link = os.link

        for entrypoint, error_code in (
            ("directory", "INVALID_ARGUMENT"), ("escape.py", "PATH_BOUNDARY_VIOLATION"), ("missing.py", None),
        ):
            with self.subTest(entrypoint=entrypoint):
                self.set_persistent_root(None)
                supplemented = False
                staged_warnings = []

                def flush_then_supplement(descriptor):
                    nonlocal supplemented
                    real_fsync(descriptor)
                    if not supplemented and stat.S_ISREG(os.fstat(descriptor).st_mode):
                        staged = next(row for row in self.draft_rows() if row["request_id"] == entrypoint)
                        self.assertEqual(["TOOLS_ROOT_NOT_CONFIGURED"], json.loads(staged["response_json"])["warnings"])
                        result = self.cli("init", "--tools-root", str(self.tools))
                        self.assertEqual(0, result.returncode, result.stderr)
                        supplemented = True

                def inspect_then_link(source, target, *args, **kwargs):
                    if str(source).startswith(".memkb-draft-"):
                        staged = next(row for row in self.draft_rows() if row["request_id"] == entrypoint)
                        self.assertEqual("PENDING_WRITE", staged["write_state"])
                        staged_warnings.extend(json.loads(staged["response_json"])["warnings"])
                    return real_link(source, target, *args, **kwargs)

                arguments = self.draft_args(entrypoint, tool_entrypoint=entrypoint)
                with patch.object(os, "fsync", side_effect=flush_then_supplement), patch.object(
                    os, "link", side_effect=inspect_then_link,
                ):
                    if error_code:
                        self.assert_memkb_error(error_code, kb_draft.kb_write_draft, **arguments)
                        self.assertEqual([], list(inbox.glob("*.md")))
                        self.assertEqual([], staged_warnings)
                        self.assertEqual([], self.draft_rows())
                    else:
                        receipt = kb_draft.kb_write_draft(**arguments)
                        expected = ["TOOL_ENTRYPOINT_NOT_FOUND"]
                        self.assertEqual(expected, staged_warnings)
                        self.assertEqual(expected, receipt["warnings"])
                        row = next(row for row in self.draft_rows() if row["request_id"] == entrypoint)
                        self.assertEqual(receipt, json.loads(row["response_json"]))
                self.assertTrue(supplemented)
                self.assertEqual([], list(inbox.glob(".memkb-draft-*.tmp")))

        (self.tools / "replacement.py").touch()
        for request_id in ("directory", "escape.py"):
            receipt = kb_draft.kb_write_draft(**self.draft_args(request_id, tool_entrypoint="replacement.py"))
            self.assertTrue(receipt["saved"])
            published = (self.ws.vault / receipt["rel_path"]).read_text(encoding="utf-8")
            self.assertEqual("replacement.py", kb_parser.parse_frontmatter(published).fields["tool_entrypoint"])

    def test_at_pt_07_publish_rejection_preserves_preexisting_pending_request(self):
        arguments = self.draft_args(tool_entrypoint="directory")
        pending = self._interrupt_draft_publish(arguments, published=False)
        (self.tools / "directory").mkdir()
        real_fsync = os.fsync

        def supplement_before_link(descriptor):
            real_fsync(descriptor)
            if stat.S_ISREG(os.fstat(descriptor).st_mode):
                self.set_persistent_root(str(self.tools))

        with patch.object(os, "fsync", side_effect=supplement_before_link):
            self.assert_memkb_error("INVALID_ARGUMENT", kb_draft.kb_write_draft, **arguments)
        remaining, = self.draft_rows()
        for key in ("request_id", "payload_hash", "note_id", "write_state"):
            self.assertEqual(pending[key], remaining[key])
        self.assertEqual([], list((self.ws.vault / "00-inbox").glob("*.md")))

    def test_at_pt_08_read_validation_order_and_live_tool_resolution(self):
        body = "## 适用条件\n可以检查入口。\n\n## 结果验证\n核对返回路径。\n"
        note = self.note("30-playbooks/live.md", entrypoint_yaml='"launcher.py"', body=body)
        self.note("00-inbox/draft.md", entrypoint_yaml='"launcher.py"', status="draft")
        self.note("30-playbooks/deprecated.md", entrypoint_yaml='"launcher.py"', status="deprecated")
        self.note("30-playbooks/no-entry.md")
        first = self.tools / "first.py"
        first.touch()
        launcher = self.tools / "launcher.py"
        launcher.symlink_to(first.name)
        original = (note.read_bytes(), note.stat().st_mtime_ns)
        with patch.dict(os.environ, {"MEMKB_TOOLS_ROOT": str(self.tools)}):
            with patch.object(kb_resources, "inspect_tool_entrypoint", wraps=kb_resources.inspect_tool_entrypoint) as inspect:
                for target, flags in (("draft", {}), ("deprecated", {}),
                                      ("draft", {"allow_draft": True, "section": "不存在"}),
                                      ("deprecated", {"allow_deprecated": True, "section": "不存在"}),
                                      ("live", {"section": "不存在"})):
                    with self.subTest(target=target, flags=flags):
                        self.assert_memkb_error("INVALID_ARGUMENT", kb_store.kb_read, target=target, **flags)
                inspect.assert_not_called()
                for target, flags in (("draft", {"allow_draft": True}),
                                      ("deprecated", {"allow_deprecated": True})):
                    self.assertEqual("found", kb_store.kb_read(target=target, **flags)["tool_status"])
                self.assertEqual(2, inspect.call_count)

            found = kb_store.kb_read(target="live")
            self.assertEqual(body, found["body_md"])
            self.assertEqual(("found", []), (found["tool_status"], found["warnings"]))
            self.assertEqual({"relative_path": "launcher.py", "resolved_path": str(first)}, found["resolved_tool"])
            index = self.ws.state / kb_store.INDEX_DATABASE
            original_index_inode = index.stat().st_ino
            first.unlink()
            missing = kb_store.kb_read(target="live")
            self.assertEqual(("missing", ["TOOL_ENTRYPOINT_NOT_FOUND"]), (missing["tool_status"], missing["warnings"]))
            self.assertNotIn("resolved_tool", missing)
            first.touch()
            restored = kb_store.kb_read(target="live", section="适用条件")
            self.assertEqual(("found", []), (restored["tool_status"], restored["warnings"]))
            self.assertEqual(found["resolved_tool"], restored["resolved_tool"])
            self.assertEqual("适用条件", restored["section"])
            self.assertIn("可以检查入口。", restored["sections"][0])
            self.assertNotIn("body_md", restored)

            previous_warnings = ["EXISTING_FIRST", "EXISTING_SECOND"]
            note_result = kb_store._note_result

            def with_warnings(*args, **kwargs):
                return {**note_result(*args, **kwargs), "warnings": previous_warnings}

            first.unlink()
            with patch.object(kb_store, "_note_result", side_effect=with_warnings):
                merged = kb_store.kb_read(target="live")
            self.assertEqual(
                ["EXISTING_FIRST", "EXISTING_SECOND", "TOOL_ENTRYPOINT_NOT_FOUND"], merged["warnings"],
            )
            self.assertEqual(["EXISTING_FIRST", "EXISTING_SECOND"], previous_warnings)
            self.assertIsNot(previous_warnings, merged["warnings"])
            first.touch()

            moved = first.rename(self.tools / "moved.py")
            launcher.unlink()
            launcher.symlink_to(moved.name)
            current = kb_store.kb_read(target="live")
            self.assertEqual("found", current["tool_status"])
            self.assertEqual(str(moved), current["resolved_tool"]["resolved_path"])
            self.assertEqual(original, (note.read_bytes(), note.stat().st_mtime_ns))
            self.assertEqual(original_index_inode, index.stat().st_ino)
            ordinary = kb_store.kb_read(target="no-entry")
            self.assertEqual(BODY, ordinary["body_md"])
            self.assertTrue({"tool_status", "resolved_tool", "warnings"}.isdisjoint(ordinary))

        unconfigured = kb_store.kb_read(target="live")
        self.assertEqual("unconfigured", unconfigured["tool_status"])
        self.assertEqual(["TOOLS_ROOT_NOT_CONFIGURED"], unconfigured["warnings"])
        self.assertNotIn("resolved_tool", unconfigured)
        ops.init_workspace(tools_root=str(self.tools))
        configured = kb_store.kb_read(target="live")
        self.assertEqual("found", configured["tool_status"])
        self.assertEqual([], configured["warnings"])
        self.assertEqual(str(moved), configured["resolved_tool"]["resolved_path"])
        self.assertEqual(original, (note.read_bytes(), note.stat().st_mtime_ns))
        self.assertEqual(original_index_inode, index.stat().st_ino)

    def test_at_pt_09_manual_fields_preserve_visibility_and_type_conflicts(self):
        (self.tools / "123").touch()
        fixtures = (
            ("number", "123", "invalid"), ("quoted", '"123"', "found"),
            ("null-value", "null", "invalid"), ("missing-value", "", "invalid"),
            ("empty-string", '""', "invalid"), ("boolean", "true", "invalid"),
            ("sequence", "[a]", "invalid"), ("traversal", "../escape.sh", "blocked"),
        )
        title = "Handwritten entrypoint fixture"
        records = {}
        for stem, entrypoint, _ in fixtures:
            records[stem] = self.note(f"30-playbooks/{stem}.md", entrypoint_yaml=entrypoint, title=title)
        records["inferred"] = self.note(
            "30-playbooks/inferred.md", entrypoint_yaml='"123"', doc_type=None, title=title,
        )
        mismatches = (("wrong-playbook", "30-playbooks", "research", "playbook"),
                      ("wrong-research", "10-research", "playbook", "research"))
        for stem, directory, doc_type, _ in mismatches:
            records[stem] = self.note(f"{directory}/{stem}.md", entrypoint_yaml='"123"', doc_type=doc_type, title=title)

        with patch.dict(os.environ, {"MEMKB_TOOLS_ROOT": str(self.tools)}):
            matches = {row["target"]: row for row in kb_store.kb_search(query=title, limit=20)["results"]}
            self.assertEqual(set(records), set(matches))
            for stem, _, expected in (*fixtures, ("inferred", None, "found")):
                with self.subTest(stem=stem):
                    self.assertEqual("verified", matches[stem]["effective_status"])
                    self.assertEqual("playbook", matches[stem]["doc_type"])
                    rel_path = records[stem].relative_to(self.ws.vault).as_posix()
                    parsed = kb_store.read_note(resolve_runtime_paths(), rel_path).note
                    self.assertNotIn("tool_entrypoint", parsed.invalid_fields)
                    result = kb_store.kb_read(target=stem)
                    self.assertEqual(BODY, result["body_md"])
                    self.assertEqual(expected, result["tool_status"])
                    if expected == "found":
                        self.assertIs(True, matches[stem]["has_tool"])
                        self.assertEqual("123", result["resolved_tool"]["relative_path"])
                        self.assertEqual([], result["warnings"])
                    else:
                        warning = ("TOOL_ENTRYPOINT_INVALID" if expected == "invalid"
                                   else "TOOL_ENTRYPOINT_BOUNDARY_VIOLATION")
                        self.assertEqual([warning], result["warnings"])
                        self.assertNotIn("has_tool", matches[stem])
                        self.assertNotIn("resolved_tool", result)
            for stem, _, _, expected_type in mismatches:
                self.assertEqual(expected_type, matches[stem]["doc_type"])
                self.assertEqual("verified", matches[stem]["effective_status"])
                self.assertIn("TYPE_DIR_MISMATCH", matches[stem]["anomalies"])
                self.assertNotIn("has_tool", matches[stem])
                result = kb_store.kb_read(target=stem)
                self.assertEqual(BODY, result["body_md"])
                self.assertTrue({"tool_status", "resolved_tool", "warnings"}.isdisjoint(result))

    def test_at_pt_10_init_tools_root_lifecycle_and_environment_precedence(self):
        from memkb.runtime import lock_directory

        expected_keys = {
            "schema_version", "vault_id", "vault_path", "template_version", "created_at", "updated_at",
        }
        persisted = self.tools
        override = self.ws.root / "process-tools"
        environment = {**self.ws.env, "MEMKB_TOOLS_ROOT": str(override)}

        with isolated_workspace() as fresh:
            first_root = fresh.root / "not-created"
            first = fresh.run([str(fresh.entry), "init", "--tools-root", str(first_root)])
            self.assertEqual(0, first.returncode, first.stderr)
            first_config = json.loads((fresh.state / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(expected_keys | {"tools_root"}, set(first_config))
            self.assertEqual(str(first_root), first_config["tools_root"])
            self.assertFalse(first_root.exists())

        legacy = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(expected_keys, set(legacy))
        without_argument = self.cli("init", env=environment)
        self.assertEqual(0, without_argument.returncode, without_argument.stderr)
        self.assertEqual(legacy, json.loads(self.config_path.read_text(encoding="utf-8")))

        prior = {**legacy, "updated_at": "2000-01-01T00:00:00Z", "extension": {"preserve": ["unknown", 17]}}
        self.config_path.write_text(json.dumps(prior), encoding="utf-8")
        prior_stat = self.config_path.stat()
        previous_paths = resolve_runtime_paths()
        replace = ops.atomic_replace_text

        def replace_while_locked(state_root, name, contents):
            self.assertEqual(self.ws.state, state_root)
            self.assertEqual("config.json", name)
            with self.assertRaises(BlockingIOError), lock_directory(state_root, nonblocking=True):
                pass
            return replace(state_root, name, contents)

        with patch.dict(os.environ, environment, clear=True):
            with patch.object(ops, "atomic_replace_text", side_effect=replace_while_locked) as publish:
                ops.init_workspace(tools_root=str(persisted))
                publish.assert_called_once()
            self.assertEqual(override, resolve_runtime_paths().tools_root)
        supplemented = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(str(persisted), supplemented["tools_root"])
        self.assertNotEqual(prior_stat.st_ino, self.config_path.stat().st_ino)
        self.assertEqual(prior.keys() | {"tools_root"}, supplemented.keys())
        for key in prior:
            self.assertEqual(prior[key], supplemented[key])
        current_paths = resolve_runtime_paths()
        self.assertEqual(persisted, current_paths.tools_root)
        self.assertEqual(previous_paths, current_paths)

        baseline = snapshot_paths(self.config_path)
        for arguments in [("--tools-root", str(persisted)), ()]:
            with self.subTest(arguments=arguments):
                command = self.cli("init", *arguments, env=environment)
                self.assertEqual(0, command.returncode, command.stderr)
                self.assertEqual(baseline, snapshot_paths(self.config_path))
                with patch.dict(os.environ, environment, clear=True):
                    self.assertEqual(override, resolve_runtime_paths().tools_root)

        for supplied, expected, hidden in (
            (str(override), "CONFIG_CONFLICT", str(override)),
            ("relative-root-pt10", "PATH_BOUNDARY_VIOLATION", "relative-root-pt10"),
            (" ", "INVALID_ARGUMENT", None),
            (str(self.ws.vault), "PATH_BOUNDARY_VIOLATION", str(self.ws.vault)),
        ):
            with self.subTest(supplied=supplied):
                command = self.cli("init", "--tools-root", supplied, env=environment)
                self.assertEqual(1, command.returncode)
                self.assertTrue(command.stderr.startswith(f"{expected}: "), command.stderr)
                if hidden is not None:
                    self.assertNotIn(hidden, command.stderr)
                self.assertNotIn(str(persisted), command.stderr)
                self.assertEqual(baseline, snapshot_paths(self.config_path))
        self.assertFalse(override.exists())

    def assert_playbook_diagnostics(self, status, issues, *, scan_incomplete=False):
        report = ops_doctor.doctor()["playbook_tools"]
        self.assertEqual({"status", "issues", "scan_incomplete"}, set(report))
        self.assertEqual(status, report["status"])
        self.assertIs(report["scan_incomplete"], scan_incomplete)
        self.assertCountEqual(issues, report["issues"])

    def test_at_pt_11_doctor_read_only_formal_and_root_diagnostics(self):
        self.assert_playbook_diagnostics("ready", [])
        (self.tools / "node_modules").mkdir()
        (self.tools / "node_modules" / "present.sh").touch()
        (self.tools / "wrong-type").mkdir()
        (self.tools / "escape").symlink_to(self.ws.root / "outside.sh")

        references = {
            "30-playbooks/a-missing.md": '"missing.sh"',
            "30-playbooks/b-unavailable.md": '"wrong-type"',
            "30-playbooks/c-blocked.md": '"escape"',
            "30-playbooks/d-found.md": '"node_modules/present.sh"',
        }
        for rel_path, entrypoint in references.items():
            self.note(rel_path, entrypoint_yaml=entrypoint)
        self.assert_playbook_diagnostics("attention", [{
            "severity": "warn", "code": "TOOLS_ROOT_NOT_CONFIGURED", "rel_paths": sorted(references),
        }])
        self.set_persistent_root(str(self.ws.root / "unavailable-tools"))
        self.assert_playbook_diagnostics("attention", [
            {"severity": "error", "code": "TOOLS_ROOT_UNAVAILABLE"},
        ])
        self.assertFalse((self.ws.root / "unavailable-tools").exists())

        self.note("30-playbooks/e-invalid.md", entrypoint_yaml="true")
        self.set_persistent_root(str(self.tools))
        self.assertEqual("found", kb_store.kb_read(target="d-found")["tool_status"])
        for database in (kb_store.INDEX_DATABASE, usage_stats.STATS_DATABASE):
            self.assertTrue((self.ws.state / database).is_file())
        baseline = snapshot_paths(self.ws.root)
        enumerated = []

        def trace_listing(original):
            def listing(path="."):
                if not isinstance(path, int):
                    candidate = Path(os.fsdecode(path))
                    if candidate == self.tools or self.tools in candidate.parents:
                        enumerated.append(candidate)
                return original(path)
            return listing

        with ExitStack() as checks:
            read = checks.enter_context(patch.object(
                kb_store, "kb_read", side_effect=AssertionError("doctor must not read via kb_read"),
            ))
            scan = checks.enter_context(patch.object(
                ops_doctor, "_iter_diagnostic_notes", wraps=ops_doctor._iter_diagnostic_notes,
            ))
            root_check = checks.enter_context(patch.object(
                kb_resources, "inspect_tools_root", wraps=kb_resources.inspect_tools_root,
            ))
            checks.enter_context(patch("os.scandir", side_effect=trace_listing(os.scandir)))
            checks.enter_context(patch("os.listdir", side_effect=trace_listing(os.listdir)))
            self.assert_playbook_diagnostics("attention", [
                {"severity": "error", "code": "TOOL_ENTRYPOINT_NOT_FOUND",
                 "rel_path": "30-playbooks/a-missing.md"},
                {"severity": "error", "code": "TOOL_ENTRYPOINT_UNAVAILABLE",
                 "rel_path": "30-playbooks/b-unavailable.md"},
                {"severity": "error", "code": "TOOL_ENTRYPOINT_BOUNDARY_VIOLATION",
                 "rel_path": "30-playbooks/c-blocked.md"},
                {"severity": "warn", "code": "TOOL_ENTRYPOINT_INVALID",
                 "rel_path": "30-playbooks/e-invalid.md"},
            ])
            read.assert_not_called()
            scan.assert_called_once()
            root_check.assert_called_once()
        self.assertEqual([], enumerated)
        self.assertEqual(baseline, snapshot_paths(self.ws.root))

    def test_at_pt_11_doctor_reports_invalid_persisted_root_with_active_override(self):
        self.set_persistent_root("relative-secret-configured-path")
        (self.tools / "ready.sh").touch()
        for index in range(2):
            self.note(f"30-playbooks/ready-{index}.md", entrypoint_yaml='"ready.sh"')
        with patch.dict(os.environ, {"MEMKB_TOOLS_ROOT": str(self.tools)}):
            with patch.object(kb_resources, "inspect_tools_root", wraps=kb_resources.inspect_tools_root) as inspect:
                self.assert_playbook_diagnostics("attention", [
                    {"severity": "error", "code": "TOOLS_ROOT_CONFIG_INVALID"},
                ])
                inspect.assert_called_once()

    def test_at_pt_11_doctor_retains_playbook_shape_when_workspace_is_invalid(self):
        self.config_path.write_text("{invalid json", encoding="utf-8")
        report = ops_doctor.doctor()
        self.assertEqual("INVALID_CONFIG", report["workspace"]["code"])
        self.assertEqual({
            "status": "attention",
            "issues": [{"severity": "warn", "code": "PLAYBOOK_TOOLS_SCAN_INCOMPLETE"}],
            "scan_incomplete": True,
        }, report["playbook_tools"])

    def test_at_pt_11_doctor_draft_and_deprecated_diagnostics(self):
        self.note("00-inbox/draft-missing.md", entrypoint_yaml='"missing.sh"', status="draft")
        self.assert_playbook_diagnostics("ready", [
            {"severity": "info", "code": "TOOLS_ROOT_NOT_CONFIGURED", "rel_path": "00-inbox/draft-missing.md"},
        ])
        self.set_persistent_root(str(self.tools))
        (self.tools / "directory").mkdir()
        self.note("00-inbox/draft-unavailable.md", entrypoint_yaml='"directory"', status="draft")
        self.note("00-inbox/draft-invalid.md", entrypoint_yaml="null", status="draft")
        self.note("30-playbooks/deprecated-missing.md", entrypoint_yaml='"missing.sh"', status="deprecated")
        self.note("30-playbooks/deprecated-blocked.md", entrypoint_yaml='"../outside.sh"', status="deprecated")
        informational = [
            {"severity": "info", "code": "TOOL_ENTRYPOINT_NOT_FOUND", "rel_path": "00-inbox/draft-missing.md"},
            {"severity": "info", "code": "TOOL_ENTRYPOINT_UNAVAILABLE", "rel_path": "00-inbox/draft-unavailable.md"},
            {"severity": "info", "code": "TOOL_ENTRYPOINT_INVALID", "rel_path": "00-inbox/draft-invalid.md"},
            {"severity": "info", "code": "TOOL_ENTRYPOINT_BOUNDARY_VIOLATION",
             "rel_path": "30-playbooks/deprecated-blocked.md"},
        ]
        self.assert_playbook_diagnostics("ready", informational)
        self.note("00-inbox/draft-blocked.md", entrypoint_yaml='"../outside.sh"', status="draft")
        self.assert_playbook_diagnostics("attention", informational + [
            {"severity": "error", "code": "TOOL_ENTRYPOINT_BOUNDARY_VIOLATION", "rel_path": "00-inbox/draft-blocked.md"},
        ])

    def test_at_pt_11_doctor_continues_after_bad_notes_and_isolates_kit_metadata(self):
        kit = self.note("50-kits/bad-metadata.md", doc_type="kit")
        text = kit.read_text(encoding="utf-8").replace("type: kit", "type: kit\ntemplate_files: 12", 1)
        kit.write_text(text, encoding="utf-8")
        report = ops_doctor.doctor()
        kit_issues = report["kit_assets"]["invalid_kit_metadata"]
        self.assertIn("50-kits/bad-metadata.md", [issue["rel_path"] for issue in kit_issues])
        self.assert_playbook_diagnostics("ready", [])

        self.set_persistent_root(str(self.tools))
        self.note("30-playbooks/z-later.md", entrypoint_yaml='"not-there.sh"')
        bad_note = self.ws.vault / "30-playbooks/a-unreadable.md"
        for contents in (b"\xff", b"---\ntool_entrypoint: [unclosed\n---\n"):
            with self.subTest(contents=contents):
                bad_note.write_bytes(contents)
                self.assert_playbook_diagnostics("attention", [
                    {"severity": "error", "code": "TOOL_ENTRYPOINT_NOT_FOUND", "rel_path": "30-playbooks/z-later.md"},
                    {"severity": "warn", "code": "PLAYBOOK_TOOLS_SCAN_INCOMPLETE"},
                ], scan_incomplete=True)

    def test_at_pt_12_mcp_cli_and_formal_read_statistics(self):
        from test_mcp import MODERN, request

        completed = self.cli("init", "--tools-root", str(self.tools))
        self.assertEqual(0, completed.returncode, completed.stderr)
        (self.tools / "run.sh").touch()
        args = self.draft_args("pt12-cli")
        completed = self.cli(
            "kb", "write-draft", "--request-id", args["request_id"], "--title", args["title"],
            "--doc-type", args["doc_type"], "--summary", args["summary"], "--body-md", args["body_md"],
            "--tags", *args["tags"], "--source-note", args["source_note"], "--tool-entrypoint", "run.sh",
        )
        self.assertEqual(0, completed.returncode, completed.stderr)
        draft = json.loads(completed.stdout)
        saved = self.ws.vault / draft["rel_path"]
        self.assertEqual("run.sh", kb_parser.parse_frontmatter(saved.read_text(encoding="utf-8")).fields["tool_entrypoint"])

        metadata = request("pt12", "tools/list", version=MODERN)
        completed = subprocess.run(
            [str(self.ws.entry), "mcp"], input=json.dumps(metadata) + "\n", text=True,
            capture_output=True, cwd=self.ws.working_directory, env=self.ws.env, timeout=25,
        )
        self.assertEqual(0, completed.returncode, completed.stderr)
        tools = {tool["name"]: tool for tool in json.loads(completed.stdout)["result"]["tools"]}
        self.assertEqual({
            "pref_read", "pref_upsert_direct", "pref_revoke", "candidate_append", "candidate_list",
            "candidate_adjudicate", "kb_map", "kb_search", "kb_read", "kb_write_draft",
        }, set(tools))
        parameters = tools["kb_write_draft"]["inputSchema"]
        self.assertEqual("string", parameters["properties"]["tool_entrypoint"]["type"])
        self.assertNotIn("tool_entrypoint", parameters["required"])
        self.assertEqual({
            "10-research", "20-decisions", "30-playbooks", "40-concepts", "50-kits", "60-cases",
        }, set(kb_parser.FORMAL_DIRECTORIES))
        for directory in kb_parser.KNOWLEDGE_DIRECTORIES:
            self.assertTrue((self.ws.vault / directory).is_dir())

        cases = {"pt12-valid": ('"run.sh"', "found"), "pt12-invalid": ("42", "invalid"),
                 "pt12-blocked": ('"../outside.sh"', "blocked")}
        for note_id, (entrypoint, status) in cases.items():
            self.note(f"30-playbooks/{note_id}.md", entrypoint_yaml=entrypoint)
            read = kb_store.kb_read(target=note_id)
            self.assertEqual(status, read["tool_status"])

        with closing(sqlite3.connect(self.ws.state / kb_store.INDEX_DATABASE)) as database:
            self.assertEqual(
                ("1",), database.execute("SELECT value FROM index_meta WHERE key = 'index_schema_version'").fetchone(),
            )
        with closing(sqlite3.connect(self.ws.state / usage_stats.STATS_DATABASE)) as database:
            self.assertEqual((1,), database.execute("SELECT schema_version FROM stats_meta").fetchone())
            self.assertCountEqual(
                [(f"id:{note_id}", "formal", 1) for note_id in cases],
                database.execute("SELECT note_key, read_status, read_count FROM daily_reads").fetchall(),
            )

    def test_at_pt_13_tool_errors_are_redacted_but_note_body_is_verbatim(self):
        secret = "SECRET_SENTINEL_ESCAPE_991"
        outside = self.ws.root / f"{secret}-real-target.sh"
        outside.touch()
        dynamic_entrypoint = f"jump-{secret}.sh"
        (self.tools / dynamic_entrypoint).symlink_to(outside)
        blocked_root_target = self.ws.vault / f"{secret}-inside-vault"
        blocked_root_target.mkdir()
        root_alias = self.ws.root / f"{secret}-root"
        root_alias.symlink_to(blocked_root_target)
        raw = f"../{secret}.sh"
        body = BODY + f"\nUser-written reference: {secret}\n"

        def assert_redacted(payload):
            encoded = json.dumps(payload, ensure_ascii=False)
            for forbidden in (secret, str(outside), str(blocked_root_target), raw):
                self.assertNotIn(forbidden, encoded)

        self.set_persistent_root(str(self.tools))
        for note_id, entrypoint in (("static-escape", raw), ("dynamic-escape", dynamic_entrypoint)):
            with self.subTest(note_id=note_id):
                error = self.assert_memkb_error(
                    "PATH_BOUNDARY_VIOLATION", kb_draft.kb_write_draft,
                    **self.draft_args(f"pt13-{note_id}", tool_entrypoint=entrypoint),
                )
                assert_redacted({"message": str(error), "details": error.details})
                self.note(f"30-playbooks/{note_id}.md", entrypoint_yaml=json.dumps(entrypoint), body=body)
                response = kb_store.kb_read(target=note_id)
                self.assertEqual("blocked", response["tool_status"])
                self.assertEqual(["TOOL_ENTRYPOINT_BOUNDARY_VIOLATION"], response["warnings"])
                self.assertEqual(body, response.pop("body_md"))
                assert_redacted(response)
        self.assertEqual([], self.draft_rows())
        assert_redacted(ops_doctor.doctor()["playbook_tools"])

        error = self.assert_memkb_error("PATH_BOUNDARY_VIOLATION", ops.init_workspace, tools_root=str(root_alias))
        assert_redacted({"message": str(error), "details": error.details})
        command = self.cli("init", "--tools-root", str(root_alias))
        self.assertEqual(1, command.returncode)
        self.assertTrue(command.stderr.startswith("PATH_BOUNDARY_VIOLATION: "), command.stderr)
        assert_redacted({"stdout": command.stdout, "stderr": command.stderr})

        self.set_persistent_root(str(root_alias))
        error = self.assert_memkb_error(
            "PATH_BOUNDARY_VIOLATION", kb_draft.kb_write_draft,
            **self.draft_args("pt13-blocked-root", tool_entrypoint=dynamic_entrypoint),
        )
        assert_redacted({"message": str(error), "details": error.details})
        response = kb_store.kb_read(target="dynamic-escape")
        self.assertEqual("unavailable", response["tool_status"])
        self.assertEqual(["TOOLS_ROOT_UNAVAILABLE"], response["warnings"])
        self.assertEqual(body, response.pop("body_md"))
        assert_redacted(response)
        report = ops_doctor.doctor()["playbook_tools"]
        self.assertIn({"severity": "error", "code": "TOOLS_ROOT_UNAVAILABLE"}, report["issues"])
        assert_redacted(report)

    def test_at_pt_13_injected_path_failures_are_redacted(self):
        sentinel = self.ws.root / "PRIVATE_TOOL_FAILURE_SENTINEL" / "run.sh"
        self.set_persistent_root(str(self.tools))
        self.note("30-playbooks/fault.md", entrypoint_yaml='"run.sh"')
        (self.tools / "run.sh").touch()

        def assert_redacted(payload):
            self.assertNotIn(sentinel.parent.name, json.dumps(payload, ensure_ascii=False))

        real_open = os.open

        def deny_tool_root(path, *args, **kwargs):
            if not isinstance(path, int) and Path(path) == self.tools:
                raise PermissionError(str(sentinel))
            return real_open(path, *args, **kwargs)

        with patch.object(os, "open", side_effect=deny_tool_root):
            result = kb_store.kb_read(target="fault")
            self.assertEqual(["TOOLS_ROOT_UNAVAILABLE"], result["warnings"])
            self.assertNotIn("resolved_tool", result)
            assert_redacted(result)
            assert_redacted(ops_doctor.doctor())

        real_stat = os.stat

        def fail_tool_stat(path, *args, **kwargs):
            if path == "run.sh" and kwargs.get("dir_fd") is not None:
                raise OSError(str(sentinel))
            return real_stat(path, *args, **kwargs)

        with patch.object(os, "stat", side_effect=fail_tool_stat):
            result = kb_store.kb_read(target="fault")
            self.assertEqual(["TOOL_ENTRYPOINT_UNAVAILABLE"], result["warnings"])
            self.assertNotIn("resolved_tool", result)
            assert_redacted(result)
            assert_redacted(ops_doctor.doctor())

        failure = MemKBError("PATH_BOUNDARY_VIOLATION", str(sentinel),
                            reason="root_boundary_violation", target=str(sentinel))
        with patch.object(kb_resources, "validate_tools_root", side_effect=failure):
            error = self.assert_memkb_error(
                "PATH_BOUNDARY_VIOLATION", kb_draft.kb_write_draft,
                **self.draft_args("pt13-injected", tool_entrypoint="run.sh"),
            )
            assert_redacted({"message": str(error), "details": error.details})
            result = kb_store.kb_read(target="fault")
            self.assertEqual(["TOOLS_ROOT_UNAVAILABLE"], result["warnings"])
            assert_redacted(result)
            assert_redacted(ops_doctor.doctor())

        def fail_init_validation(value, **roots):
            with patch.object(runtime, "real_path", side_effect=failure):
                return runtime.validate_tools_root(value, **roots)

        with patch.object(ops, "validate_tools_root", side_effect=fail_init_validation):
            error = self.assert_memkb_error("PATH_BOUNDARY_VIOLATION", ops.init_workspace, tools_root=str(self.tools))
        assert_redacted({"message": str(error), "details": error.details})

    def test_at_pt_14_search_projection_zero_tool_io_and_incremental_latency(self):
        cases = (
            ("valid", "run.py", "playbook", True),
            ("undeclared", None, "playbook", False),
            ("invalid", 123, "playbook", False),
            ("static-escape", "../escape.py", "playbook", False),
            ("type-conflict", "run.py", "research", False),
            ("dynamic-escape", "escape.py", "playbook", True),
        )
        outside = self.ws.root / "outside.py"
        outside.touch()
        (self.tools / "run.py").touch()
        (self.tools / "escape.py").symlink_to(outside)
        for name, entrypoint, doc_type, _ in cases:
            self.note(
                f"30-playbooks/{name}.md",
                entrypoint_yaml=None if entrypoint is None else json.dumps(entrypoint),
                doc_type=doc_type, title=f"ToolProjectionFixture {name}",
            )

        sample = "Repeated indexing sample for playbook retrieval with distinct metadata.\n"
        for index in range(500 - len(cases)):
            last = self.note(
                f"30-playbooks/bulk-{index:03}.md",
                title=f"ToolBulkFixture {index:03}", body=BODY + sample * (20 + index % 15),
            )

        def monitor(operation, original):
            def checked(path=".", *args, **kwargs):
                if not isinstance(path, int):
                    candidate = Path(os.fsdecode(path))
                    if candidate == self.tools or self.tools in candidate.parents:
                        self.fail(f"Search called {operation} on the tools root or one of its children")
                return original(path, *args, **kwargs)
            return checked

        with patch.dict(os.environ, {"MEMKB_TOOLS_ROOT": str(self.tools)}):
            with ExitStack() as checks:
                root_check = checks.enter_context(patch.object(
                    kb_resources, "inspect_tools_root", side_effect=AssertionError("Tool root inspection during search"),
                ))
                entry_check = checks.enter_context(patch.object(
                    kb_resources, "inspect_tool_entrypoint", side_effect=AssertionError("Tool entrypoint inspection during search"),
                ))
                for owner, operations in (
                    (os, ("stat", "lstat", "readlink", "open", "scandir", "listdir", "access")),
                    (Path, ("stat", "lstat", "open")),
                    (builtins, ("open",)),
                ):
                    for operation in operations:
                        checks.enter_context(patch.object(owner, operation, monitor(operation, getattr(owner, operation))))
                result = kb_store.kb_search(query="ToolProjectionFixture")
                last.write_text(
                    last.read_text(encoding="utf-8").replace("ToolBulkFixture", "ToolBulkCorrection"),
                    encoding="utf-8",
                )
                started = perf_counter()
                changed = kb_store.kb_search(query="ToolBulkCorrection")
                elapsed = perf_counter() - started
                root_check.assert_not_called()
                entry_check.assert_not_called()

            base_keys = {
                "target_kind", "target", "title", "doc_type", "effective_status", "status_label",
                "labels", "anomalies", "parse_error", "updated_at", "tags", "summary", "sources", "superseded_by",
                "invocation_mode",
            }
            self.assertEqual({"results"}, set(result))
            by_id = {row["target"]: row for row in result["results"]}
            self.assertEqual({name for name, *_ in cases}, set(by_id))
            for name, _, _, has_tool in cases:
                with self.subTest(note=name):
                    expected_keys = base_keys | ({"has_tool"} if has_tool else set())
                    self.assertEqual(expected_keys, set(by_id[name]))
                    if has_tool:
                        self.assertIs(True, by_id[name]["has_tool"])
            self.assertEqual("blocked", kb_store.kb_read(target="dynamic-escape")["tool_status"])

            self.assertEqual([last.stem], [row["target"] for row in changed["results"]])
            apfs = sys.platform == "darwin" and self.ws.run(
                ["/bin/df", "-T", "apfs", str(self.ws.vault)]
            ).returncode == 0
            print(f"AT-PT-14 500 notes, macOS APFS={apfs}: single-edit search={elapsed:.3f}s")
            if apfs:
                self.assertLessEqual(elapsed, 0.300)

    def test_at_pt_15_runner_does_not_forward_outer_home_or_tools_root(self):
        outer_home = self.ws.root / "outer-home"
        outer_tools = self.ws.root / "outer-tools"
        for directory in (outer_home / ".memkb", outer_home / "Documents/AgentKB", outer_tools):
            directory.mkdir(parents=True)
            (directory / "sentinel").write_text("external fixture", encoding="utf-8")
        outer_env = {
            "HOME": str(outer_home),
            "MEMKB_TOOLS_ROOT": str(outer_tools),
            "MEMKB_ROOT": str(outer_home / ".memkb"),
            "MEMKB_VAULT": str(outer_home / "Documents/AgentKB"),
        }
        before = snapshot_paths(outer_home, outer_tools)
        original_run = WorkspaceFixture.run
        host_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
        host_paths = (
            host_home / ".memkb", host_home / ".memkb/config.json",
            host_home / "Documents/AgentKB", host_home / ".agents/skills/memory-kb/SKILL.md",
        )

        def host_path_metadata():
            result = {}
            for path in host_paths:
                try:
                    info = path.lstat()
                except (FileNotFoundError, PermissionError) as error:
                    result[path] = type(error)
                else:
                    result[path] = (info.st_dev, info.st_ino, info.st_mode, info.st_size,
                                    info.st_mtime_ns, info.st_ctime_ns)
            return result

        host_before = host_path_metadata()

        def probe_suite_process(workspace, arguments, *, timeout):
            self.assertEqual(
                [sys.executable, "-I", "-B", str(REPO / "tests/run_isolated.py"), "--suite"],
                arguments,
            )
            self.assertNotIn("MEMKB_TOOLS_ROOT", workspace.env)
            for variable in ("HOME", "MEMKB_ROOT", "MEMKB_VAULT"):
                self.assertNotEqual(outer_env[variable], workspace.env[variable])
                self.assertIn(workspace.root, Path(workspace.env[variable]).parents)
            # Exercise the runner's child environment without recursively starting unittest discovery.
            probe = """
import os
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from memkb import kb_store, ops
from memkb.runtime import resolve_runtime_paths
assert 'MEMKB_TOOLS_ROOT' not in os.environ
assert Path.home() == Path(sys.argv[2])
ops.init_workspace()
paths = resolve_runtime_paths()
assert paths.state_root == Path(sys.argv[3])
assert paths.vault_root == Path(sys.argv[4])
assert paths.tools_root is None and paths.tools_root_source is None
assert kb_store.kb_search(query='NoMatchingFixture') == {'results': []}
"""
            return original_run(
                workspace, [*arguments[:3], "-c", probe, str(REPO), str(workspace.home),
                            str(workspace.state), str(workspace.vault)],
                timeout=timeout,
            )

        with patch.dict(os.environ, outer_env), patch.object(sys, "argv", [run_isolated.__file__]):
            with patch.object(WorkspaceFixture, "run", autospec=True, side_effect=probe_suite_process) as spawn:
                self.assertEqual(0, run_isolated.main())
                spawn.assert_called_once()
        self.assertEqual(before, snapshot_paths(outer_home, outer_tools))
        self.assertEqual(host_before, host_path_metadata())
