"""V1.1 acceptance tests (AT-V11-01 ~ AT-V11-16)."""

import json
import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import ExitStack, closing
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from helpers import REPO, isolated_workspace, snapshot_paths
from memkb import __version__, ops_doctor
from memkb.kb_draft import DRAFT_DATABASE, kb_write_draft
from memkb.kb_parser import classify_note, infer_file_format, parse_frontmatter
from memkb.kb_store import INDEX_DATABASE, INDEX_SCHEMA_VERSION, kb_map, kb_read, kb_search
from memkb.runtime import MemKBError, TEMPLATE_VERSION, resolve_runtime_paths

COMPLIANT_BODIES = {
    "research": "## 调研问题\n验证缓存行为。\n\n## 发现与证据\n实验记录显示一致。\n\n## 结论\n可以采用。\n",
    "decision": "## 背景\n需要统一模板结构。\n\n## 决策与理由\n采用动态模板校验。\n\n## 影响\n草稿更易审阅。\n",
    "playbook": "## 适用条件\n需要发布新版本时。\n\n## 操作步骤\n1. 运行测试。\n2. 检查状态。\n\n## 结果验证\n确认全部通过。\n",
    "concept": "## 定义\n可复用模板套件说明卡。\n\n## 使用场景\n跨项目复用独立文件。\n\n## 示例\nPRD Word 模板。\n",
    "kit": "## 适用场景\n编写标准 PRD。\n\n## 使用方法\n复制原件到项目目录后编辑。\n\n## 结构与占位符说明\n替换标题与日期。\n",
}


def _mcp_exchange(workspace, *messages):
    payload = b"".join(json.dumps(msg).encode("utf-8") + b"\n" for msg in messages)
    completed = subprocess.run(
        [str(workspace.entry), "mcp"],
        input=payload,
        capture_output=True,
        cwd=workspace.working_directory,
        env=workspace.env,
        timeout=25,
    )
    assert completed.returncode == 0, completed.stderr.decode("utf-8")
    return [json.loads(line) for line in completed.stdout.splitlines()]


def _mcp_call(req_id, name, arguments=None):
    params = {"name": name, "_meta": {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientCapabilities": {},
    }}
    if arguments is not None:
        params["arguments"] = arguments
    return {"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": params}


class V11AcceptanceTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.ws = stack.enter_context(isolated_workspace())
        stack.enter_context(patch.dict(os.environ, self.ws.env, clear=True))
        before = snapshot_paths(*self.ws.external_paths)
        self.addCleanup(lambda: self.assertEqual(before, snapshot_paths(*self.ws.external_paths)))
        init_res = self.ws.init()
        self.assertEqual(0, init_res.returncode, init_res.stderr)
        self.paths = resolve_runtime_paths()

    def write_vault_file(self, rel_path, content):
        target = self.ws.vault / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def draft_args(self, request_id="v11-req", doc_type="playbook", **overrides):
        args = {
            "request_id": request_id,
            "title": f"Sample {doc_type}",
            "doc_type": doc_type,
            "summary": f"Summary for {doc_type}",
            "body_md": COMPLIANT_BODIES[doc_type],
            "tags": ["v11", doc_type],
            "source_note": "Synthetic V1.1 test fixture",
        }
        if doc_type == "kit" and "template_files" not in overrides:
            args["template_files"] = ["_assets/kits/prd.docx"]
        args.update(overrides)
        return args

    def assert_memkb_error(self, code, fn, *args, **kwargs):
        with self.assertRaises(MemKBError) as raised:
            fn(*args, **kwargs)
        self.assertEqual(code, raised.exception.code, str(raised.exception))
        return raised.exception.details

    def test_at_v11_01_default_templates_write_and_section_read(self):
        self.assertEqual("1.4.0", __version__)
        self.assertEqual("1.4.0", TEMPLATE_VERSION)
        bodies = {
            "research": "## 结论\n先写结论。\n\n## 额外补充\n附加说明。\n\n## 调研问题\n验证乱序。\n\n## 发现与证据\n数据齐备。\n",
            "decision": COMPLIANT_BODIES["decision"],
            "playbook": COMPLIANT_BODIES["playbook"] + "\n## 注意事项\n注意备份。\n",
            "concept": "定义\n--------\n概念定义内容。\n\n## 使用场景\n跨团队协作。\n\n## 示例\n具体示例。\n",
            "kit": COMPLIANT_BODIES["kit"],
        }
        section_checks = {
            "research": ("发现与证据", "数据齐备。"),
            "decision": ("决策与理由", "采用动态模板校验。"),
            "playbook": ("操作步骤", "运行测试。"),
            "concept": ("使用场景", "跨团队协作。"),
            "kit": ("使用方法", "复制原件到项目目录后编辑。"),
        }
        for doc_type, body in bodies.items():
            with self.subTest(doc_type=doc_type):
                receipt = kb_write_draft(**self.draft_args(f"ok-{doc_type}", doc_type=doc_type, body_md=body))
                self.assertTrue(receipt["saved"])
                note_path = self.ws.vault / receipt["rel_path"]
                parsed = parse_frontmatter(note_path.read_text(encoding="utf-8"))
                self.assertEqual(body, parsed.body)
                heading, expected_text = section_checks[doc_type]
                section_res = kb_read(target=receipt["note_id"], allow_draft=True, section=heading)
                self.assertEqual(1, len(section_res["sections"]))
                self.assertIn(expected_text, section_res["sections"][0])

    def test_at_v11_02_missing_empty_duplicate_sections_and_self_heal(self):
        cases = (
            ("missing", "## 适用条件\n满足条件。\n\n## 操作步骤\n步骤一。\n",
             {"missing_sections": ["结果验证"], "empty_sections": [], "duplicate_sections": []}),
            ("blank", "## 适用条件\n   \n\n## 操作步骤\n步骤一。\n\n## 结果验证\n通过。\n",
             {"missing_sections": [], "empty_sections": ["适用条件"], "duplicate_sections": []}),
            ("comment", "## 适用条件\n<!-- 待补充 -->\n\n## 操作步骤\n步骤一。\n\n## 结果验证\n通过。\n",
             {"missing_sections": [], "empty_sections": ["适用条件"], "duplicate_sections": []}),
            ("placeholder", "## 适用条件\n{{condition}}\n\n## 操作步骤\n步骤一。\n\n## 结果验证\n通过。\n",
             {"missing_sections": [], "empty_sections": ["适用条件"], "duplicate_sections": []}),
            ("bare_subheading", "## 适用条件\n### 场景一\n\n## 操作步骤\n步骤一。\n\n## 结果验证\n通过。\n",
             {"missing_sections": [], "empty_sections": ["适用条件"], "duplicate_sections": []}),
            ("duplicate", "## 适用条件\nA。\n\n## 适用条件\nB。\n\n## 操作步骤\n步骤一。\n\n## 结果验证\n通过。\n",
             {"missing_sections": [], "empty_sections": [], "duplicate_sections": ["适用条件"]}),
        )
        for label, body, expected_diff in cases:
            with self.subTest(label=label):
                before = snapshot_paths(self.ws.state, self.ws.vault)
                req_id = f"heal-{label}"
                details = self.assert_memkb_error(
                    "INVALID_ARGUMENT", kb_write_draft,
                    **self.draft_args(req_id, doc_type="playbook", body_md=body),
                )
                for key, value in expected_diff.items():
                    self.assertEqual(value, details[key])
                self.assertEqual(["适用条件", "操作步骤", "结果验证"], details["expected_sections"])
                self.assertEqual("_templates/playbook.md", details["template_rel_path"])
                self.assertEqual(before, snapshot_paths(self.ws.state, self.ws.vault))

                # Self-heal with the exact same request_id
                receipt = kb_write_draft(**self.draft_args(req_id, doc_type="playbook"))
                self.assertTrue(receipt["saved"])
        self.assertEqual(len(cases), len(list((self.ws.vault / "00-inbox").glob("*.md"))))

    def test_at_v11_03_fenced_code_and_html_comments(self):
        body = (
            "## 适用条件\n"
            "```markdown\n## 假标题\n```\n"
            "<!--\n## 注释标题\n-->\n"
            "真实条件内容。\n\n"
            "## 操作步骤\n"
            "````bash\n"
            "echo step\n"
            "````\n\n"
            "## 结果验证\n"
            "~~~python\n"
            "assert True\n"
            "~~~\n"
        )
        receipt = kb_write_draft(**self.draft_args("fence-ok", doc_type="playbook", body_md=body))
        self.assertTrue(receipt["saved"])

        empty_fence = (
            "## 适用条件\n```bash\n```\n\n"
            "## 操作步骤\n执行步骤。\n\n"
            "## 结果验证\n验证完成。\n"
        )
        details = self.assert_memkb_error(
            "INVALID_ARGUMENT", kb_write_draft,
            **self.draft_args("fence-empty", doc_type="playbook", body_md=empty_fence),
        )
        self.assertEqual(["适用条件"], details["empty_sections"])

    def test_at_v11_04_custom_template_and_error_mapping(self):
        playbook_tpl = self.ws.vault / "_templates/playbook.md"
        original_tpl = playbook_tpl.read_text(encoding="utf-8")

        # Modified template takes effect immediately
        playbook_tpl.write_text(original_tpl + "\n## 回滚方案\n", encoding="utf-8")
        details = self.assert_memkb_error(
            "INVALID_ARGUMENT", kb_write_draft, **self.draft_args("custom-miss", doc_type="playbook"),
        )
        self.assertEqual(["回滚方案"], details["missing_sections"])
        self.assertIn("回滚方案", details["expected_sections"])
        ok = kb_write_draft(**self.draft_args(
            "custom-ok", doc_type="playbook",
            body_md=COMPLIANT_BODIES["playbook"] + "\n## 回滚方案\n回退提交。\n",
        ))
        self.assertTrue(ok["saved"])

        # Missing template
        playbook_tpl.unlink()
        details = self.assert_memkb_error(
            "VAULT_UNAVAILABLE", kb_write_draft, **self.draft_args("tpl-missing", doc_type="playbook"),
        )
        self.assertEqual("template_missing", details["reason"])
        doctor_missing = ops_doctor.doctor()["vault_templates"]
        self.assertEqual("attention", doctor_missing["status"])

        # Corrupted frontmatter
        playbook_tpl.write_text('---\ntitle: "unterminated\n---\n## A\n', encoding="utf-8")
        details = self.assert_memkb_error(
            "VAULT_UNAVAILABLE", kb_write_draft, **self.draft_args("tpl-bad-fm", doc_type="playbook"),
        )
        self.assertEqual("template_frontmatter_invalid", details["reason"])

        # No valid H2
        playbook_tpl.write_text("---\nid: \"\"\n---\n# {{title}}\n## {{placeholder}}\n", encoding="utf-8")
        details = self.assert_memkb_error(
            "VAULT_UNAVAILABLE", kb_write_draft, **self.draft_args("tpl-no-h2", doc_type="playbook"),
        )
        self.assertEqual("template_has_no_h2_sections", details["reason"])

        # Duplicate required H2
        playbook_tpl.write_text("---\nid: \"\"\n---\n## 重复节\n## 重复节\n", encoding="utf-8")
        details = self.assert_memkb_error(
            "VAULT_UNAVAILABLE", kb_write_draft, **self.draft_args("tpl-dup-h2", doc_type="playbook"),
        )
        self.assertEqual("duplicate_template_sections", details["reason"])
        self.assertEqual(["重复节"], details["duplicate_template_sections"])

        # Symlink escaping _templates / Vault
        outside = self.ws.root / "outside-tpl.md"
        outside.write_text(original_tpl, encoding="utf-8")
        playbook_tpl.unlink()
        playbook_tpl.symlink_to(outside)
        details = self.assert_memkb_error(
            "PATH_BOUNDARY_VIOLATION", kb_write_draft, **self.draft_args("tpl-sym", doc_type="playbook"),
        )
        self.assertEqual("_templates/playbook.md", details["template_rel_path"])
        doctor_sym = ops_doctor.doctor()["vault_templates"]
        pb_entry = next(item for item in doctor_sym["templates"] if item["doc_type"] == "playbook")
        self.assertEqual("PATH_BOUNDARY_VIOLATION", pb_entry["code"])

    def test_at_v11_05_idempotency_warnings_replay_and_legacy_hash(self):
        # 1. Legacy non-kit payload_hash compatibility (without kit keys)
        non_kit = self.draft_args("legacy-non-kit", doc_type="research")
        legacy_receipt = kb_write_draft(**non_kit)
        legacy_canonical = json.dumps(
            {k: non_kit.get(k, [] if k == "sources" else None) for k in (
                "title", "doc_type", "summary", "body_md", "tags", "sources", "source_note", "supersedes"
            )},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        )
        expected_hash = sha256(legacy_canonical.encode("utf-8")).hexdigest()
        with closing(sqlite3.connect(self.ws.state / DRAFT_DATABASE)) as conn:
            stored_hash = conn.execute(
                "SELECT payload_hash FROM draft_idempotency WHERE request_id='legacy-non-kit'"
            ).fetchone()[0]
        self.assertEqual(expected_hash, stored_hash)

        # Modify template after WRITTEN -> replay returns original result
        (self.ws.vault / "_templates/research.md").write_text(
            "---\nid: \"\"\n---\n## 新增必填\n", encoding="utf-8",
        )
        self.assertEqual(legacy_receipt, kb_write_draft(**non_kit))
        self.assert_memkb_error("IDEMPOTENCY_CONFLICT", kb_write_draft, **dict(non_kit, title="Other"))

        # 2. Placeholder kit draft crashes right after os.link; add asset + change template; retry restores warnings
        kit_args = self.draft_args(
            "crash-kit", doc_type="kit", template_files=["_assets/kits/deferred.docx"],
        )
        script = (
            "import json, os, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from memkb import kb_draft\n"
            "real_link = os.link\n"
            "def crash(*a, **kw):\n"
            "    real_link(*a, **kw)\n"
            "    os._exit(62)\n"
            "os.link = crash\n"
            "kb_draft.kb_write_draft(**json.loads(sys.argv[2]))\n"
        )
        child = self.ws.run([sys.executable, "-I", "-B", "-c", script, str(REPO), json.dumps(kit_args)])
        self.assertEqual(62, child.returncode, child.stderr)

        # Now add the missing asset AND add a new required section to _templates/kit.md
        asset = self.ws.vault / "_assets/kits/deferred.docx"
        asset.write_bytes(b"docx-content")
        kit_tpl = self.ws.vault / "_templates/kit.md"
        orig_kit_tpl = kit_tpl.read_text(encoding="utf-8")
        kit_tpl.write_text(orig_kit_tpl + "\n## 额外新章节\n", encoding="utf-8")

        replayed = kb_write_draft(**kit_args)
        self.assertTrue(replayed["saved"])
        self.assertEqual(["TEMPLATE_ASSET_NOT_FOUND"], replayed["warnings"])
        self.assertEqual(2, len(list((self.ws.vault / "00-inbox").glob("*.md"))))
        self.assertTrue((self.ws.vault / replayed["rel_path"]).is_file())

        # 3. Unwritten PENDING_WRITE reuses note_id; fails validation with retry_with_new_request_id
        unwritten_args = self.draft_args("pending-unwritten", doc_type="kit")
        kit_tpl.write_text(orig_kit_tpl, encoding="utf-8")
        script_fail = (
            "import json, os, stat, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from memkb import kb_draft\n"
            "def stop(fd):\n"
            "    if stat.S_ISREG(os.fstat(fd).st_mode):\n"
            "        os._exit(61)\n"
            "os.fsync = stop\n"
            "kb_draft.kb_write_draft(**json.loads(sys.argv[2]))\n"
        )
        child2 = self.ws.run([sys.executable, "-I", "-B", "-c", script_fail, str(REPO), json.dumps(unwritten_args)])
        self.assertEqual(61, child2.returncode, child2.stderr)
        with closing(sqlite3.connect(self.ws.state / DRAFT_DATABASE)) as conn:
            orig_note_id = conn.execute(
                "SELECT note_id FROM draft_idempotency WHERE request_id='pending-unwritten'"
            ).fetchone()[0]

        kit_tpl.write_text(orig_kit_tpl + "\n## 变更章节\n", encoding="utf-8")
        err_details = self.assert_memkb_error("INVALID_ARGUMENT", kb_write_draft, **unwritten_args)
        self.assertTrue(err_details.get("retry_with_new_request_id"))
        with closing(sqlite3.connect(self.ws.state / DRAFT_DATABASE)) as conn:
            still = conn.execute(
                "SELECT write_state, note_id FROM draft_idempotency WHERE request_id='pending-unwritten'"
            ).fetchone()
        self.assertEqual(("PENDING_WRITE", orig_note_id), still)

        # Restore template and retry -> publishes reusing original note_id!
        kit_tpl.write_text(orig_kit_tpl, encoding="utf-8")
        recovered = kb_write_draft(**unwritten_args)
        self.assertEqual(orig_note_id, recovered["note_id"])

    def test_at_v11_06_init_50_kits_and_assets_isolation(self):
        self.assertTrue((self.ws.vault / "50-kits/.gitkeep").is_file())
        self.assertTrue((self.ws.vault / "_assets/kits/.gitkeep").is_file())
        self.assertTrue((self.ws.vault / "_templates/kit.md").is_file())
        # Repeated init is idempotent
        self.assertEqual(0, self.ws.init().returncode)

        report = ops_doctor.doctor()
        self.assertEqual("ready", report["vault"]["status"])
        self.assertEqual({}, report["vault"]["old_skeleton"])
        self.assertEqual("ready", report["vault_templates"]["status"])
        self.assertEqual("ready", report["kit_assets"]["status"])

        self.write_vault_file("_assets/kits/secret-doc.md", "---\nid: hidden\nstatus: verified\n---\nsecretword\n")
        note = classify_note("_assets/kits/secret-doc.md", parse_frontmatter("text"), mtime_ns=0)
        self.assertEqual("ignored", note.effective_status)
        self.assertFalse(note.default_visible)

        mapped = kb_map()
        self.assertEqual({"research", "decision", "playbook", "concept", "kit", "case"}, set(mapped["types"]))
        self.assertEqual([], kb_search(query="secretword")["results"])
        self.assertEqual(["_assets/kits/secret-doc.md"], ops_doctor.doctor()["kit_assets"]["orphan_assets"])

    def test_at_v11_07_kit_field_validation_and_mutual_exclusion(self):
        # kit missing/empty template_files
        self.assert_memkb_error(
            "INVALID_ARGUMENT", kb_write_draft,
            **self.draft_args("kit-no-files", doc_type="kit", template_files=[]),
        )
        self.assert_memkb_error(
            "INVALID_ARGUMENT", kb_write_draft,
            **self.draft_args("kit-none-files", doc_type="kit", template_files=None),
        )
        # duplicate after trailing slash strip
        self.assert_memkb_error(
            "INVALID_ARGUMENT", kb_write_draft,
            **self.draft_args("kit-dup-files", doc_type="kit", template_files=["_assets/kits/d", "_assets/kits/d/"]),
        )
        # non-kit passing kit fields
        for extra in (
            {"template_files": ["_assets/kits/a.docx"]},
            {"file_format": "docx"},
            {"template_version": "v1"},
        ):
            with self.subTest(extra=extra):
                self.assert_memkb_error(
                    "INVALID_ARGUMENT", kb_write_draft,
                    **self.draft_args("non-kit-extra", doc_type="playbook", **extra),
                )

        # Hand-written formal kit missing template_files -> stays visible with TEMPLATE_FILES_UNSET
        self.write_vault_file(
            "50-kits/missing-files.md",
            "---\nid: kit-unset\ntitle: Unset Kit\ntype: kit\nstatus: verified\ntags: [t]\n"
            "updated_at: 2026-12-23\nsummary: Missing files field\n---\n## 适用场景\nok\n",
        )
        hit, = kb_search(query="Unset", doc_type="kit")["results"]
        self.assertIn("template_files", hit["missing_fields"])
        self.assertIn("TEMPLATE_FILES_UNSET", hit["warnings"])
        read_res = kb_read(target="kit-unset")
        self.assertIn("TEMPLATE_FILES_UNSET", read_res["warnings"])

        # Hand-written formal kit with invalid template_files type -> invalid & kb_read refused with details
        self.write_vault_file(
            "50-kits/bad-type.md",
            "---\nid: kit-bad\ntitle: Bad Kit\ntype: kit\nstatus: verified\ntags: [t]\n"
            "updated_at: 2026-12-23\nsummary: Bad files field\ntemplate_files: _assets/kits/a.docx\n---\nbody\n",
        )
        self.assertEqual([], kb_search(query="Bad Kit", doc_type="kit")["results"])
        details = self.assert_memkb_error("INVALID_ARGUMENT", kb_read, target="kit-bad")
        self.assertEqual("invalid", details["effective_status"])
        self.assertIn("INVALID_TEMPLATE_FILES", details["anomalies"])
        self.assertIn("template_files", details["invalid_fields"])

        # Invalid file_format / template_version does NOT hide note
        self.write_vault_file(
            "50-kits/bad-meta.md",
            "---\nid: kit-meta\ntitle: Bad Meta Kit\ntype: kit\nstatus: verified\ntags: [t]\n"
            "updated_at: 2026-12-23\nsummary: Bad meta\ntemplate_files: [_assets/kits/a.docx]\n"
            "file_format: true\ntemplate_version: false\n---\nbody\n",
        )
        meta_hit, = kb_search(query="Bad Meta", doc_type="kit")["results"]
        self.assertIn("INVALID_KIT_METADATA", meta_hit["warnings"])
        self.assertIn("INVALID_KIT_METADATA", meta_hit["anomalies"])

    def test_at_v11_08_path_boundary_guardrails_all_entries(self):
        outside = self.ws.root / "outside-secret.txt"
        outside.write_text("TOP-SECRET", encoding="utf-8")
        outside_dir = self.ws.root / "outside-dir"
        outside_dir.mkdir()
        (self.ws.vault / "_assets/kits/escape-link").symlink_to(outside)
        (self.ws.vault / "_assets/kits/dangling-escape").symlink_to(self.ws.root / "nonexistent-outside")
        (self.ws.vault / "_assets/kits/parent-escape").symlink_to(outside_dir)
        (self.ws.vault / "_assets/kits/alias-root").symlink_to(self.ws.vault / "_assets/kits")

        bad_paths = (
            "/etc/passwd",
            "_assets/kits/../secret.txt",
            "_assets\\kits\\a.docx",
            "_assets//kits/a.docx",
            "_assets/kits/./a.docx",
            "50-kits/other.md",
            "_assets",
            "_assets/",
            "_assets/kits",
            "_assets/kits/",
            "_assets/kits/escape-link",
            "_assets/kits/dangling-escape",
            "_assets/kits/parent-escape/future.docx",
            "_assets/kits/alias-root",
        )
        for bad in bad_paths:
            with self.subTest(bad=bad):
                self.assert_memkb_error(
                    "PATH_BOUNDARY_VIOLATION", kb_write_draft,
                    **self.draft_args("bad-path", doc_type="kit", template_files=[bad]),
                )

        # Hand-edited kit mixing one valid file, one escaped path, and a dir containing an escaped symlink
        valid_file = self.ws.vault / "_assets/kits/good.docx"
        valid_file.write_bytes(b"ok")
        sub_dir = self.ws.vault / "_assets/kits/with-sym"
        sub_dir.mkdir()
        (sub_dir / "escape-child").symlink_to(outside)
        self.write_vault_file(
            "50-kits/mixed-escape.md",
            "---\nid: kit-esc\ntitle: Mixed Escape\ntype: kit\nstatus: verified\ntags: [t]\n"
            "updated_at: 2026-12-23\nsummary: Mixed paths\n"
            "template_files:\n"
            "  - _assets/kits/good.docx\n"
            "  - ../../outside-secret.txt\n"
            "  - _assets/kits/escape-link\n"
            "  - _assets/kits/with-sym/\n"
            "---\n## 适用场景\nSafe body text.\n",
        )
        hit, = kb_search(query="Mixed Escape", doc_type="kit")["results"]
        self.assertEqual(["_assets/kits/good.docx", "_assets/kits/with-sym/"], hit["template_files"])
        self.assertEqual(2, hit["blocked_asset_count"])
        self.assertIn("TEMPLATE_ASSET_BOUNDARY_VIOLATION", hit["warnings"])
        self.assertNotIn("outside-secret", json.dumps(hit))

        read_res = kb_read(target="kit-esc")
        self.assertIn("Safe body text.", read_res["body_md"])
        self.assertEqual(2, read_res["blocked_asset_count"])
        self.assertIn("TEMPLATE_ASSET_BOUNDARY_VIOLATION", read_res["warnings"])
        self.assertIn("SYMLINK_OUTSIDE_ASSETS", read_res["warnings"])
        self.assertNotIn("outside-secret", json.dumps(read_res))
        self.assertNotIn("escape-link", json.dumps(read_res))
        self.assertNotIn("escape-child", json.dumps(read_res))
        blocked_entries = [a for a in read_res["resolved_assets"] if a.get("blocked")]
        self.assertEqual(
            [{"blocked": True, "reason": "PATH_BOUNDARY_VIOLATION"}] * 2,
            blocked_entries,
        )

    def test_at_v11_09_placeholder_write_and_auto_recovery(self):
        receipt = kb_write_draft(**self.draft_args(
            "placeholder-kit", doc_type="kit", template_files=["_assets/kits/prd-v2.docx"],
        ))
        self.assertEqual(["TEMPLATE_ASSET_NOT_FOUND"], receipt["warnings"])

        # Promote to 50-kits/ verified without adding the file yet
        draft_path = self.ws.vault / receipt["rel_path"]
        formal_path = self.ws.vault / "50-kits/prd-v2.md"
        formal_path.write_text(
            draft_path.read_text(encoding="utf-8").replace('status: "draft"', 'status: "verified"'),
            encoding="utf-8",
        )
        draft_path.unlink()

        missing_read = kb_read(target=receipt["note_id"])
        self.assertIn("TEMPLATE_ASSET_MISSING", missing_read["warnings"])
        self.assertFalse(missing_read["resolved_assets"][0]["exists"])
        self.assertEqual("missing", missing_read["resolved_assets"][0]["kind_status"])
        self.assertEqual(1, len(ops_doctor.doctor()["kit_assets"]["broken_formal_kits"]))

        # Only restore the asset file on disk (do NOT touch the Markdown note!)
        note_before = snapshot_paths(formal_path)
        (self.ws.vault / "_assets/kits/prd-v2.docx").write_bytes(b"real docx bytes")

        recovered_hit, = kb_search(query="Sample kit", doc_type="kit")["results"]
        self.assertEqual([], recovered_hit["warnings"])
        recovered_read = kb_read(target=receipt["note_id"])
        self.assertEqual([], recovered_read["warnings"])
        self.assertTrue(recovered_read["resolved_assets"][0]["exists"])
        self.assertEqual("file", recovered_read["resolved_assets"][0]["kind_status"])
        self.assertEqual("ready", ops_doctor.doctor()["kit_assets"]["status"])
        self.assertEqual(note_before, snapshot_paths(formal_path))

    def test_at_v11_10_directory_35_entries_empty_dir_and_partial_missing(self):
        big_dir = self.ws.vault / "_assets/kits/big-kit"
        big_dir.mkdir()
        for i in range(35):
            (big_dir / f"file-{i:02d}.txt").write_text("x", encoding="utf-8")
        empty_dir = self.ws.vault / "_assets/kits/empty-kit"
        empty_dir.mkdir()
        (empty_dir / ".gitkeep").write_text("", encoding="utf-8")
        (empty_dir / ".DS_Store").write_text("", encoding="utf-8")

        self.write_vault_file(
            "50-kits/dir-kit.md",
            "---\nid: kit-dir\ntitle: Dir Kit\ntype: kit\nstatus: verified\ntags: [t]\n"
            "updated_at: 2026-12-23\nsummary: Big and empty dirs\n"
            "template_files:\n"
            "  - _assets/kits/big-kit/\n"
            "  - _assets/kits/empty-kit/\n"
            "  - _assets/kits/missing.docx\n"
            "---\n## 适用场景\n多文件。\n",
        )
        search_hit, = kb_search(query="Dir Kit", doc_type="kit")["results"]
        self.assertNotIn("resolved_assets", search_hit)
        self.assertEqual("bundle", search_hit["inferred_file_format"])
        self.assertIn("TEMPLATE_ASSET_MISSING", search_hit["warnings"])

        read_res = kb_read(target="kit-dir")
        big, empty, missing = read_res["resolved_assets"]
        self.assertTrue(big["is_dir"])
        self.assertEqual("dir", big["kind_status"])
        self.assertEqual(30, len(big["entries"]))
        self.assertEqual([f"file-{i:02d}.txt" for i in range(30)], big["entries"])
        self.assertTrue(big["entries_truncated"])
        self.assertTrue(empty["empty_dir"])
        self.assertEqual("empty_dir", empty["kind_status"])
        self.assertFalse(missing["exists"])
        self.assertEqual("missing", missing["kind_status"])

    def test_at_v11_11_file_format_inference_and_mismatch(self):
        self.assertEqual("bundle", infer_file_format(["_assets/kits/a.docx"], {"_assets/kits/a.docx": True}))
        self.assertEqual("bundle", infer_file_format(["_assets/kits/dir/"]))
        self.assertEqual("multi", infer_file_format(["_assets/kits/a.docx", "_assets/kits/b.xlsx"]))
        self.assertEqual("docx", infer_file_format(["_assets/kits/a.DOCX", "_assets/kits/b.docx"]))
        self.assertEqual("unknown", infer_file_format(["_assets/kits/.gitignore", "_assets/kits/.env.local"]))
        self.assertEqual("unknown", infer_file_format(["_assets/kits/Makefile"]))
        self.assertEqual("unknown", infer_file_format([]))

        # No-extension missing placeholder -> pending_confirmation
        self.write_vault_file(
            "50-kits/mismatch.md",
            "---\nid: kit-mm\ntitle: Mismatch Kit\ntype: kit\nstatus: verified\ntags: [t]\n"
            "updated_at: 2026-12-23\nsummary: Format mismatch\n"
            "template_files: [_assets/kits/spec.docx]\nfile_format: pdf\n---\nbody\n",
        )
        res = kb_read(target="kit-mm")
        self.assertEqual("pdf", res["declared_file_format"])
        self.assertEqual("docx", res["inferred_file_format"])
        self.assertEqual("pdf", res["file_format"])
        self.assertIn("FILE_FORMAT_MISMATCH", res["warnings"])

        self.write_vault_file(
            "50-kits/pending.md",
            "---\nid: kit-pend\ntitle: Pending Kit\ntype: kit\nstatus: verified\ntags: [t]\n"
            "updated_at: 2026-12-23\nsummary: No ext\n"
            "template_files: [_assets/kits/noext]\n---\nbody\n",
        )
        pend = kb_read(target="kit-pend")
        self.assertEqual("pending_confirmation", pend["resolved_assets"][0]["kind_status"])
        self.assertEqual("unknown", pend["inferred_file_format"])

    def test_at_v11_12_status_matrix_and_supersedes_history(self):
        (self.ws.vault / "_assets/kits/prd-v2.docx").write_bytes(b"v2")
        (self.ws.vault / "_assets/kits/prd-v3.docx").write_bytes(b"v3")
        self.write_vault_file(
            "50-kits/prd-v2.md",
            "---\nid: kit-v2\ntitle: PRD Template V2\ntype: kit\nstatus: deprecated\ntags: [prd]\n"
            "updated_at: 2026-12-20\nsummary: Old PRD\ntemplate_files: [_assets/kits/prd-v2.docx]\n---\nold\n",
        )
        self.write_vault_file(
            "50-kits/prd-v3.md",
            "---\nid: kit-v3\ntitle: PRD Template V3\ntype: kit\nstatus: verified\ntags: [prd]\n"
            "updated_at: 2026-12-23\nsummary: New PRD\ntemplate_files: [_assets/kits/prd-v3.docx]\n"
            "supersedes: kit-v2\n---\nnew\n",
        )
        default_hits = kb_search(query="PRD Template", doc_type="kit")["results"]
        self.assertEqual(["kit-v3"], [h["target"] for h in default_hits])

        old_read = kb_read(target="kit-v2", allow_deprecated=True)
        self.assertEqual("deprecated", old_read["effective_status"])
        self.assertEqual("kit-v3", old_read["superseded_by"]["target"])
        self.assertTrue(old_read["resolved_assets"][0]["exists"])

    def test_at_v11_13_doctor_kit_assets_and_orphan_scan(self):
        kits_dir = self.ws.vault / "_assets/kits"
        (kits_dir / "shared.docx").write_bytes(b"shared")
        (kits_dir / "old-only.docx").write_bytes(b"old")
        (kits_dir / "orphan.docx").write_bytes(b"orphan")
        (kits_dir / "parent/sub").mkdir(parents=True)
        (kits_dir / "parent/sub/used.txt").write_text("used", encoding="utf-8")
        (kits_dir / "bundle").mkdir()
        (kits_dir / "bundle/inner.txt").write_text("inner", encoding="utf-8")
        outside_dir = self.ws.root / "outside-walk"
        outside_dir.mkdir()
        (outside_dir / "not-walked.txt").write_text("x", encoding="utf-8")
        (kits_dir / "sym-dir").symlink_to(outside_dir)

        self.write_vault_file(
            "50-kits/active.md",
            "---\nid: active\ntitle: Active\ntype: kit\nstatus: verified\ntags: [t]\n"
            "updated_at: 2026-12-23\nsummary: ok\n"
            "template_files: [_assets/kits/shared.docx, _assets/kits/parent/sub/used.txt, _assets/kits/bundle/]\n---\nok\n",
        )
        self.write_vault_file(
            "50-kits/deprecated.md",
            "---\nid: old\ntitle: Old\ntype: kit\nstatus: deprecated\ntags: [t]\n"
            "updated_at: 2026-12-23\nsummary: old\n"
            "template_files: [_assets/kits/shared.docx, _assets/kits/old-only.docx]\n---\nold\n",
        )
        self.write_vault_file(
            "50-kits/broken.md",
            "---\nid: brk\ntitle: Broken\ntype: kit\nstatus: verified\ntags: [t]\n"
            "updated_at: 2026-12-23\nsummary: broken\ntemplate_files: [_assets/kits/gone.docx]\n---\nbroken\n",
        )
        self.write_vault_file(
            "50-kits/invalid.md",
            "---\nid: inv\ntitle: Invalid\ntype: kit\nstatus: verified\ntags: [t]\n"
            "updated_at: 2026-12-23\nsummary: inv\ntemplate_files: scalar-bad\n---\ninv\n",
        )
        self.write_vault_file(
            "00-inbox/draft-kit.md",
            "---\nid: dft\ntitle: Draft\ntype: kit\nstatus: draft\ntags: [t]\n"
            "updated_at: 2026-12-23\nsummary: dft\ntemplate_files: [_assets/kits/later.docx]\n---\ndft\n",
        )
        # Single corrupted note triggers orphan_scan_incomplete without aborting
        self.write_vault_file("10-research/corrupt.md", '---\ntitle: "unclosed\n---\n')

        before = snapshot_paths(self.ws.vault, self.ws.state)
        report = ops_doctor.doctor()
        after = snapshot_paths(self.ws.vault, self.ws.state)
        self.assertEqual(before, after)

        ka = report["kit_assets"]
        self.assertEqual("attention", ka["status"])
        self.assertTrue(ka["orphan_scan_incomplete"])
        self.assertEqual(["_assets/kits/old-only.docx"], ka["historical_only_assets"])
        self.assertIn("_assets/kits/orphan.docx", ka["orphan_assets"])
        self.assertNotIn("_assets/kits/shared.docx", ka["historical_only_assets"])
        self.assertNotIn("_assets/kits/parent", ka["orphan_assets"])
        self.assertNotIn("_assets/kits/bundle/inner.txt", ka["orphan_assets"])
        self.assertFalse(any("not-walked" in item for item in ka["orphan_assets"]))
        self.assertEqual(["50-kits/broken.md"], [x["rel_path"] for x in ka["broken_formal_kits"]])
        self.assertEqual(["50-kits/invalid.md"], [x["rel_path"] for x in ka["invalid_kit_metadata"]])
        self.assertEqual(["00-inbox/draft-kit.md"], [x["rel_path"] for x in ka["pending_draft_kits"]])
        self.assertEqual("info", ka["pending_draft_kits"][0]["severity"])

    def test_at_v11_14_index_stays_v1_and_doctor_readonly(self):
        self.assertEqual("1", INDEX_SCHEMA_VERSION)
        kb_write_draft(**self.draft_args("idx-kit", doc_type="kit"))
        idx_path = self.ws.state / INDEX_DATABASE
        with closing(sqlite3.connect(idx_path)) as conn:
            ver = conn.execute(
                "SELECT value FROM index_meta WHERE key='index_schema_version'"
            ).fetchone()[0]
            cols = {row[1] for row in conn.execute("PRAGMA table_info(kb_docs)")}
        self.assertEqual("1", ver)
        self.assertNotIn("template_files", cols)
        self.assertNotIn("file_format", cols)
        self.assertNotIn("template_version", cols)

        before = snapshot_paths(self.ws.state, self.ws.vault)
        report = ops_doctor.doctor()
        self.assertEqual("ready", report["databases"]["kb_index"]["status"])
        self.assertEqual("1", report["databases"]["kb_index"]["index_schema_version"])
        self.assertEqual(before, snapshot_paths(self.ws.state, self.ws.vault))

    def test_at_v11_15_mcp_schema_and_cli_contract_parity(self):
        listed, = _mcp_exchange(self.ws, {
            "jsonrpc": "2.0", "id": "list", "method": "tools/list",
            "params": {"_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientCapabilities": {},
            }},
        })
        tools = {t["name"]: t for t in listed["result"]["tools"]}
        self.assertEqual(10, len(tools))
        self.assertEqual(
            ["research", "decision", "playbook", "concept", "kit", "case"],
            tools["kb_write_draft"]["inputSchema"]["properties"]["doc_type"]["enum"],
        )
        self.assertEqual(
            ["research", "decision", "playbook", "concept", "kit", "case"],
            tools["kb_search"]["inputSchema"]["properties"]["doc_type"]["enum"],
        )
        self.assertIn("kit=", tools["kb_write_draft"]["inputSchema"]["properties"]["body_md"]["description"])
        self.assertIn(
            "failed validation",
            tools["kb_write_draft"]["inputSchema"]["properties"]["request_id"]["description"],
        )
        self.assertNotIn(
            "failed validation",
            tools["pref_upsert_direct"]["inputSchema"]["properties"]["request_id"]["description"],
        )

        # CLI write-draft with --template-files / --file-format / --template-version
        cli_res = self.ws.run([
            str(self.ws.entry), "kb", "write-draft",
            "--request-id", "cli-kit-1",
            "--title", "CLI Kit",
            "--doc-type", "kit",
            "--summary", "CLI kit test",
            "--body-md", COMPLIANT_BODIES["kit"],
            "--tags", "cli",
            "--source-note", "CLI test",
            "--template-files", "_assets/kits/cli.docx",
            "--file-format", "docx",
            "--template-version", "v1.0",
        ])
        self.assertEqual(0, cli_res.returncode, cli_res.stderr)
        cli_payload = json.loads(cli_res.stdout)
        self.assertEqual(["TEMPLATE_ASSET_NOT_FOUND"], cli_payload["warnings"])

        # Replay via MCP returns exact same payload
        mcp_reply, = _mcp_exchange(self.ws, _mcp_call("r1", "kb_write_draft", {
            "request_id": "cli-kit-1", "title": "CLI Kit", "doc_type": "kit",
            "summary": "CLI kit test", "body_md": COMPLIANT_BODIES["kit"],
            "tags": ["cli"], "source_note": "CLI test",
            "template_files": ["_assets/kits/cli.docx"],
            "file_format": "docx", "template_version": "v1.0",
        }))
        self.assertEqual(cli_payload, json.loads(mcp_reply["result"]["content"][0]["text"]))

    def test_at_v11_16_base_four_views_validation(self):
        base_text = (REPO / "assets/vault/治理看板.base").read_text(encoding="utf-8")
        self.assertIsNone(ops_doctor._check_base_views(base_text))
        self.assertIn("name: 复用模板", base_text)
        self.assertIn("note.template_files", base_text)
        self.assertEqual(3, base_text.count('if(note.id.isType("boolean")') + 2)
        legacy_base = (REPO / "tests/fixtures/v1.0.0-治理看板.base").read_text(encoding="utf-8")
        self.assertIsNotNone(ops_doctor._check_base_views(legacy_base))

        # #12: Deleting filter condition while keeping order column must fail check
        tampered_base = base_text.replace(
            "            - and:\n"
            "                - 'file.inFolder(\"50-kits\")'\n"
            "                - 'if(note.template_files.isType(\"boolean\"), \"boolean\", note.template_files).isEmpty()'\n",
            "",
        )
        self.assertNotEqual(tampered_base, base_text)
        self.assertIsNotNone(ops_doctor._check_base_views(tampered_base))

    def test_review_fixes_regression(self):
        # #1: Valid internal symlink & case mismatch must NOT be flagged as orphan by doctor
        kits_dir = self.ws.vault / "_assets/kits"
        real_asset = kits_dir / "real-template.docx"
        real_asset.write_bytes(b"real")
        alias_dir = self.ws.vault / "_assets/shared"
        alias_dir.mkdir(exist_ok=True)
        (alias_dir / "linked.docx").symlink_to(real_asset)
        self.write_vault_file(
            "50-kits/via-link.md",
            "---\nid: kit-link\ntitle: Via Link\ntype: kit\nstatus: verified\ntags: [t]\n"
            "updated_at: 2026-12-23\nsummary: via link\n"
            "template_files: [_assets/shared/linked.docx]\n---\nok\n",
        )
        # #3: Historical dir ref + active child ref must NOT hide dir as historical_only
        report_dir = kits_dir / "report"
        report_dir.mkdir()
        (report_dir / "template.docx").write_bytes(b"active")
        (report_dir / "legacy.txt").write_text("legacy", encoding="utf-8")
        self.write_vault_file(
            "50-kits/report-old.md",
            "---\nid: rep-old\ntitle: Report Old\ntype: kit\nstatus: deprecated\ntags: [t]\n"
            "updated_at: 2026-12-20\nsummary: old\ntemplate_files: [_assets/kits/report/]\n---\nold\n",
        )
        self.write_vault_file(
            "50-kits/report-new.md",
            "---\nid: rep-new\ntitle: Report New\ntype: kit\nstatus: verified\ntags: [t]\n"
            "updated_at: 2026-12-23\nsummary: new\ntemplate_files: [_assets/kits/report/template.docx]\n---\nnew\n",
        )
        # #4: type: kit placed in wrong directory still preserves template_files for doctor
        (kits_dir / "misplaced.docx").write_bytes(b"misplaced")
        self.write_vault_file(
            "30-playbooks/wrong-dir-kit.md",
            "---\nid: wrong-kit\ntitle: Wrong Dir\ntype: kit\nstatus: verified\ntags: [t]\n"
            "updated_at: 2026-12-23\nsummary: misplaced\ntemplate_files: [_assets/kits/misplaced.docx]\n---\nbody\n",
        )
        ka = ops_doctor.doctor()["kit_assets"]
        self.assertNotIn("_assets/kits/real-template.docx", ka["orphan_assets"])
        self.assertNotIn("_assets/kits/misplaced.docx", ka["orphan_assets"])
        self.assertNotIn("_assets/kits/report", ka["historical_only_assets"])
        self.assertNotIn("_assets/kits/report/template.docx", ka["orphan_assets"])
        self.assertNotIn("_assets/kits/report/legacy.txt", ka["orphan_assets"])

        # #2: os.walk onerror sets orphan_scan_incomplete
        def fake_walk(top, followlinks=False, onerror=None):
            if onerror is not None:
                onerror(PermissionError(13, "Permission denied", str(Path(top) / "locked")))
            return iter(())

        with patch("memkb.ops_doctor.os.walk", side_effect=fake_walk):
            err_ka = ops_doctor.doctor()["kit_assets"]
        self.assertTrue(err_ka["orphan_scan_incomplete"])
        self.assertTrue(err_ka["unreadable_notes"])

        # #5: Reject markdown-only & placeholder-only list/quote/hr sections
        for label, empty_content in (
            ("dash", "-"),
            ("quote", ">"),
            ("hr", "---"),
            ("list_placeholder", "- {{todo}}"),
            ("task_placeholder", "- [ ] {{todo}}"),
        ):
            with self.subTest(empty_content=label):
                bad_body = f"## 适用条件\n{empty_content}\n\n## 操作步骤\n真实步骤。\n\n## 结果验证\n已验证。\n"
                details = self.assert_memkb_error(
                    "INVALID_ARGUMENT", kb_write_draft,
                    **self.draft_args(f"md-{label}", doc_type="playbook", body_md=bad_body),
                )
                self.assertEqual(["适用条件"], details["empty_sections"])

        # #6: Heading line opening multiline HTML comment stays in comment state
        comment_body = "## 适用条件 <!--\n仅注释内容\n-->\n\n## 操作步骤\n真实步骤。\n\n## 结果验证\n已验证。\n"
        details = self.assert_memkb_error(
            "INVALID_ARGUMENT", kb_write_draft,
            **self.draft_args("comment-head", doc_type="playbook", body_md=comment_body),
        )
        self.assertEqual(["适用条件"], details["empty_sections"])

        # #7: Directory placeholder trailing '/' vs existing regular file reports type mismatch
        (kits_dir / "actually-file").write_bytes(b"not a dir")
        draft_res = kb_write_draft(**self.draft_args(
            "dir-vs-file", doc_type="kit", template_files=["_assets/kits/actually-file/"],
        ))
        self.assertIn("TEMPLATE_ASSET_TYPE_MISMATCH", draft_res["warnings"])
        read_mismatch = kb_read(target=draft_res["note_id"], allow_draft=True)
        self.assertEqual("file", read_mismatch["resolved_assets"][0]["kind_status"])
        self.assertIn("TEMPLATE_ASSET_TYPE_MISMATCH", read_mismatch["warnings"])

        # #9: Reusing v1 index updates doc_type when content_sha256 unchanged
        legacy_draft = self.write_vault_file(
            "00-inbox/old-kit-draft.md",
            "---\nid: old-kit-1\ntitle: Old Kit Draft\ntype: kit\nstatus: draft\ntags: [k]\n"
            "updated_at: 2026-12-20\nsummary: Legacy kit draft\ntemplate_files: [_assets/kits/real-template.docx]\n---\nold kit body\n",
        )
        kb_map(include_drafts=True)
        with closing(sqlite3.connect(self.ws.state / INDEX_DATABASE)) as conn:
            conn.execute("UPDATE kb_docs SET doc_type='' WHERE rel_path='00-inbox/old-kit-draft.md'")
            conn.commit()
        hits = kb_search(query="Legacy kit draft", doc_type="kit", include_drafts=True)["results"]
        self.assertEqual(["old-kit-1"], [h["target"] for h in hits])
        self.assertTrue(legacy_draft.exists())

        # #10: Lone surrogate in template_files returns INVALID_ARGUMENT (not UnicodeEncodeError)
        self.assert_memkb_error(
            "INVALID_ARGUMENT", kb_write_draft,
            **self.draft_args("bad-unicode", doc_type="kit", template_files=["_assets/kits/\ud800.docx"]),
        )

    def test_round2_review_fixes_regression(self):
        kits_dir = self.ws.vault / "_assets/kits"

        # R2-1: Symlink directory inside _assets/kits/ referenced via child path is NOT orphan
        real_dir = kits_dir / "real-bundle"
        real_dir.mkdir()
        (real_dir / "file.docx").write_bytes(b"ok")
        alias_dir = kits_dir / "alias"
        alias_dir.symlink_to(real_dir)
        self.write_vault_file(
            "50-kits/via-alias-dir.md",
            "---\nid: kit-alias-dir\ntitle: Alias Dir\ntype: kit\nstatus: verified\ntags: [t]\n"
            "updated_at: 2026-12-23\nsummary: via alias dir\n"
            "template_files: [_assets/kits/alias/file.docx]\n---\nok\n",
        )
        ka = ops_doctor.doctor()["kit_assets"]
        self.assertNotIn("_assets/kits/alias", ka["orphan_assets"])
        self.assertNotIn("_assets/kits/real-bundle/file.docx", ka["orphan_assets"])

        # R2-2: Reusing v1 index updates effective_status & default_visible on unchanged content_sha256
        bad_wrong_dir = self.write_vault_file(
            "30-playbooks/legacy-bad-kit.md",
            "---\nid: legacy-bad-kit\ntitle: Legacy Bad Kit\ntype: kit\nstatus: verified\ntags: [t]\n"
            "updated_at: 2026-12-20\nsummary: Legacy bad kit token\n"
            "template_files: scalar-invalid\n---\nbody\n",
        )
        kb_map()
        with closing(sqlite3.connect(self.ws.state / INDEX_DATABASE)) as conn:
            conn.execute(
                "UPDATE kb_docs SET effective_status='verified', default_visible=1 "
                "WHERE rel_path='30-playbooks/legacy-bad-kit.md'"
            )
            conn.commit()
        self.assertEqual([], kb_search(query="Legacy bad kit token")["results"])
        self.assertTrue(bad_wrong_dir.exists())

        # R2-3: HTML comment closed and reopened on the same line hides subsequent fake heading
        reopened_comment = (
            "## 适用条件\n真实条件。\n\n"
            "## 操作步骤\n真实步骤。\n"
            "<!--\n--> <!--\n## 结果验证\n通过。\n-->\n"
        )
        details = self.assert_memkb_error(
            "INVALID_ARGUMENT", kb_write_draft,
            **self.draft_args("reopen-comment", doc_type="playbook", body_md=reopened_comment),
        )
        self.assertEqual(["结果验证"], details["missing_sections"])

        # R2-4: Non-regular file (FIFO) triggers TEMPLATE_ASSET_TYPE_MISMATCH and doctor broken_formal_kits
        fifo_path = kits_dir / "pipe.docx"
        os.mkfifo(fifo_path)
        self.write_vault_file(
            "50-kits/fifo-kit.md",
            "---\nid: kit-fifo\ntitle: FIFO Kit\ntype: kit\nstatus: verified\ntags: [t]\n"
            "updated_at: 2026-12-23\nsummary: fifo\ntemplate_files: [_assets/kits/pipe.docx]\n---\nok\n",
        )
        fifo_read = kb_read(target="kit-fifo")
        self.assertIn("TEMPLATE_ASSET_TYPE_MISMATCH", fifo_read["warnings"])
        fifo_doctor = ops_doctor.doctor()["kit_assets"]["broken_formal_kits"]
        fifo_entry = next(item for item in fifo_doctor if item["rel_path"] == "50-kits/fifo-kit.md")
        self.assertIn("type_mismatch", fifo_entry["reasons"])

        # R2-5: Subheading / horizontal rule after list or blockquote prefix is still empty
        for label, empty_line in (
            ("quote_subheading", "> ### 场景一"),
            ("list_subheading", "- ### 场景一"),
            ("quote_hr", "> ---"),
        ):
            with self.subTest(empty_line=label):
                bad_body = f"## 适用条件\n{empty_line}\n\n## 操作步骤\n真实步骤。\n\n## 结果验证\n已验证。\n"
                details = self.assert_memkb_error(
                    "INVALID_ARGUMENT", kb_write_draft,
                    **self.draft_args(f"prefix-{label}", doc_type="playbook", body_md=bad_body),
                )
                self.assertEqual(["适用条件"], details["empty_sections"])

        # R2-6: Removing 50-kits from formal dir group (while keeping template_files group) fails base check
        base_text = (REPO / "assets/vault/治理看板.base").read_text(encoding="utf-8")
        missing_formal_50 = base_text.replace(
            "            - 'file.inFolder(\"40-concepts\")'\n            - 'file.inFolder(\"50-kits\")'\n"
            "        - 'note.status != \"deprecated\"'",
            "            - 'file.inFolder(\"40-concepts\")'\n"
            "        - 'note.status != \"deprecated\"'",
        )
        self.assertNotEqual(missing_formal_50, base_text)
        self.assertIsNotNone(ops_doctor._check_base_views(missing_formal_50))


if __name__ == "__main__":
    unittest.main()
