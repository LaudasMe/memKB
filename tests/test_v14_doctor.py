"""V1.4 read-only diagnostics on a real, isolated CLI installation."""

import hashlib
import json
import unittest
import textwrap
from contextlib import ExitStack

from helpers import REPO, isolated_workspace, snapshot_paths


class DoctorV14Tests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.ws = stack.enter_context(isolated_workspace())
        self.ws.entry.unlink()
        self.ws.skill.unlink()
        install = self.ws.run([str(REPO / "scripts/install.sh")])
        self.assertEqual(0, install.returncode, install.stderr)
        self.board = self.ws.vault / "治理看板.base"
        self.original = self.board.read_text(encoding="utf-8")
        self.cli("kb", "map")  # Include a real on-disk index in every read-only snapshot.

    def cli(self, *args):
        result = self.ws.run([str(self.ws.entry), *args])
        self.assertEqual(0, result.returncode, result.stderr)
        return json.loads(result.stdout)

    def diagnose(self):
        before = snapshot_paths(self.ws.root)
        report = self.cli("doctor")
        self.assertEqual(before, snapshot_paths(self.ws.root))
        return report

    def test_templates_index_and_skill(self):
        report = self.diagnose()
        self.assertEqual("1.4.0", report["command"]["running_version"])
        self.assertEqual("1.4.0", report["workspace"]["config"]["template_version"])
        self.assertEqual("ready", report["vault"]["status"])
        templates = {item["doc_type"]: item for item in report["vault_templates"]["templates"]}
        self.assertEqual({"research", "decision", "concept", "playbook", "kit", "case"}, set(templates))
        self.assertEqual(["背景与目标", "具体做法", "结果与证据", "经验与启示"], templates["case"]["expected_sections"])
        self.assertEqual(b"", (self.ws.vault / "60-cases/.gitkeep").read_bytes())
        index = (self.ws.vault / "INDEX.md").read_text(encoding="utf-8")
        for name in ("60-cases/", "待审草稿", "缺元数据待整理", "已废弃归档", "复用模板", "案例库",
                     "invocation_mode", "auto", "reference", "explicit", "删除", "清空"):
            self.assertIn(name, index)
        skill = self.ws.skill.read_text(encoding="utf-8")
        for marker in (
            "方案编写", "行业实践比较", "风险评估", "故障复盘", "按流程操作",
            "doc_type=case", "include_explicit", "allow_draft", "allow_deprecated",
            "invocation_mode", "auto", "explicit", "reference", "INVALID_INVOCATION_MODE",
            "retry_with_new_request_id=false", "retry_with_new_request_id=true",
            "## 背景与目标", "## 具体做法", "## 结果与证据", "## 经验与启示",
        ):
            self.assertIn(marker, skill)
        self.assertNotIn("diagram-design", skill)

    def test_personal_view_reordering_quotes_column_widths_and_spacing(self):
        header, *blocks = self.original.split("  - type: table\n")
        board = header + "  - type: cards\n    name: 我的视图\n    filters: 'file.name != \"\"'\n"
        for block in reversed(blocks):
            board += "  - type: table\n" + block + "    columnSize:\n      note.title: 200\n"
        board = board.replace("filters:", "filters  :").replace("and:", "and :")
        board = board.replace("name: 案例库", 'name: "案例库"')
        board = board.replace("""'file.inFolder("60-cases")'""", '''"file.inFolder( '60-cases' )"''')
        board = board.replace("""'note.status == "verified"'""", """note.status=='verified'""")
        board = board.replace("""'file.ext == "md"'""", '''"file.ext == 'md'"''')
        self.board.write_text(board, encoding="utf-8")
        report = self.diagnose()["vault"]
        self.assertEqual(("ready", {}, {}), (report["status"], report["old_skeleton"], report["manual_review"]))

    def test_view_conditions_are_local_and_keep_boolean_grouping(self):
        delim = "  - type: table\n"
        _, *blocks = self.original.split(delim)
        by_name = {block.split("name: ")[1].splitlines()[0]: block for block in blocks}
        case = by_name["案例库"]
        drafts = by_name["待审草稿"]
        kits = by_name["复用模板"]
        archived = by_name["已废弃归档"]
        missing = by_name["缺元数据待整理"]
        cases = [
            ("全局 Markdown", 'file.ext == "md"', 'file.ext != "md"', "file.ext"),
            ("案例库", delim + case, "", "缺少"),
            ("案例库", delim + case, (delim + case) * 2, "重名"),
            ("案例库", case, case.replace('== "verified"', '!= "deprecated"'), "verified"),
            ("案例库", case, case.replace("- or:", "- and:"), "or("),
            ("案例库", case, case.replace('60-cases', '50-kits'), "60-cases"),
            ("待审草稿", drafts, drafts.replace('60-cases', '50-kits'), "60-cases"),
            ("待审草稿", drafts, drafts.replace("- and:", "- or:"), "and("),
            ("已废弃归档", archived, archived.replace('== "deprecated"', '!= "deprecated"'), "deprecated"),
            ("已废弃归档", archived, archived.replace('60-cases', '00-inbox'), "60-cases"),
            ("复用模板", kits, kits.replace("50-kits", "60-cases"), "50-kits"),
            ("缺元数据待整理", missing, missing.replace("note.title", "note.tags"), "note.title"),
            ("缺元数据待整理", missing, missing.replace("- and:", "- or:"), "template_files"),
        ]
        for view, old, new, condition in cases:
            with self.subTest(view=view, condition=condition):
                board = self.original.replace(old, new, 1)
                self.assertNotEqual(self.original, board)
                self.board.write_text(board, encoding="utf-8")
                vault = self.diagnose()["vault"]
                self.assertEqual("attention", vault["status"])
                problem = {**vault["old_skeleton"], **vault["manual_review"]}["治理看板.base"]
                self.assertIn(view, problem)
                self.assertIn(condition, problem)

        custom = self.original.replace('note.status == "verified"', "formula.eligible")
        self.board.write_text(custom, encoding="utf-8")
        vault = self.diagnose()["vault"]
        self.assertNotIn("治理看板.base", vault["old_skeleton"])
        self.assertIn("人工核对", vault["manual_review"]["治理看板.base"])

    def test_skill_missing_current_legacy_custom_and_unreadable(self):
        current = self.ws.skill.read_bytes()
        legacy = (REPO / "tests/fixtures/v1.3.1-SKILL.md").read_bytes()
        self.assertEqual("840db8f37436563ece66b3647f8999c0f846ac4b1a3c61805cc0040e8bc09b0d",
                         hashlib.sha256(legacy).hexdigest())
        for content, status, match, advice in (
            (None, "missing", "missing", "安装"),
            (current, "ready", "current", "一致"),
            (legacy, "modified", "known_legacy", "同步"),
            (legacy + b"\n# local edits\n", "modified", "custom_or_unknown", "合并"),
        ):
            with self.subTest(match=match):
                if content is None:
                    self.ws.skill.unlink()
                else:
                    self.ws.skill.write_bytes(content)
                report = self.diagnose()["skill"]
                self.assertEqual((status, match), (report["status"], report["match"]))
                self.assertIn(advice, report["message"])
                self.assertIn("无法确认", report["host_check"])
                self.assertEqual(str(REPO / "assets/skill/memory-kb/SKILL.md"), report["source"])
        self.ws.skill.unlink()
        self.ws.skill.symlink_to(self.ws.vault / "INDEX.md")
        report = self.diagnose()["skill"]
        self.assertEqual("error", report["status"])
        self.assertNotIn("match", report)

    def test_mode_errors_and_disabled_directories(self):
        vault = self.ws.vault
        case = vault / "60-cases/mode.md"
        case.write_text("---\ntype: case\nstatus: verified\ninvocation_mode: Auto\n---\n", encoding="utf-8")
        invalid = vault / "00-inbox/invalid.md"
        invalid.write_text("---\ninvocation_mode: auto\ninvocation_mode: reference\n---\n", encoding="utf-8")
        report = self.diagnose()["vault"]
        notes = {item["rel_path"]: item for item in report["notes"]}
        self.assertEqual(1, report["anomaly_counts"]["INVALID_INVOCATION_MODE"])
        self.assertIn("INVALID_INVOCATION_MODE", notes["60-cases/mode.md"]["anomalies"])
        self.assertEqual("verified", notes["60-cases/mode.md"]["effective_status"])
        self.assertNotIn("invocation_mode", notes["60-cases/mode.md"]["invalid_fields"])
        self.assertIn("YAML_PARSE_ERROR", notes["00-inbox/invalid.md"]["anomalies"])
        case.write_text(case.read_text().replace("Auto", "auto"), encoding="utf-8")
        self.assertNotIn("INVALID_INVOCATION_MODE", self.diagnose()["vault"]["anomaly_counts"])
        invalid.unlink()
        case.write_text("---\nid: '\\n---\n", encoding="utf-8")
        self.assertTrue(self.diagnose()["kit_assets"]["orphan_scan_incomplete"])
        config = self.ws.state / "config.json"
        data = json.loads(config.read_text())
        data["template_version"] = "1.1.0"
        config.write_text(json.dumps(data))
        report = self.diagnose()
        self.assertEqual(0, report["vault"]["note_count"])
        self.assertEqual([], report["vault"]["missing_directories"])
        self.assertFalse(report["kit_assets"]["orphan_scan_incomplete"])
        self.assertEqual([], report["kit_assets"]["unreadable_notes"])
        config.unlink()
        report = self.diagnose()
        for key in ("workspace", "vault", "vault_templates", "kit_assets", "playbook_tools"):
            self.assertEqual("missing", report[key]["status"])

    def test_quoted_keys_and_indentless_views_keep_precise_diagnostics(self):
        quoted = self.original.replace("filters:", '"filters" :').replace("views:", "'views' :")
        header, views = quoted.split("'views' :\n")
        compact = header + "'views' :\n" + textwrap.dedent(views)
        for board in (quoted, compact):
            with self.subTest(first_view=board.splitlines()[2]):
                self.board.write_text(board)
                self.assertEqual("ready", self.diagnose()["vault"]["status"])
                self.board.write_text(board.replace("name: 案例库", "name: 个人"))
                self.assertIn("缺少视图 案例库", self.diagnose()["vault"]["old_skeleton"]["治理看板.base"])

    def test_indentless_lists_inside_views_and_filters(self):
        for key, indent in (("order", 4), ("sort", 4), ("and", 6), ("or", 6), ("- or", 8)):
            with self.subTest(key=key):
                lines = self.original.splitlines()
                start = lines.index(" " * indent + key + ":") + 1
                for i in range(start, len(lines)):
                    if not lines[i].startswith(" " * (indent + 1)):
                        break
                    lines[i] = lines[i][2:]
                board = "\n".join(lines) + "\n"
                self.assertNotEqual(self.original, board)
                self.board.write_text(board)
                self.assertEqual("ready", self.diagnose()["vault"]["status"])
                self.board.write_text(board.replace("name: 案例库", "name: 个人"))
                self.assertIn("缺少视图 案例库", self.diagnose()["vault"]["old_skeleton"]["治理看板.base"])
