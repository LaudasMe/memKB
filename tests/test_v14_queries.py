"""V1.4 current-snapshot queries, status and mode combinations in a real temporary Vault."""

import json
import os
import sqlite3
import unittest
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from itertools import product
from unittest.mock import patch

from helpers import REPO, isolated_workspace, snapshot_paths
from memkb import kb_store, ops_doctor, usage_stats
from memkb.kb_draft import kb_write_draft
from memkb.kb_store import kb_map, kb_read, kb_search
from memkb.runtime import MemKBError, resolve_runtime_paths
from memkb.stats_report import build_report
from test_mcp import CASE_BODY
from test_v11 import COMPLIANT_BODIES, _mcp_call, _mcp_exchange


def targets(items):
    return [row["target"] for row in items]


class NewInstallation(unittest.TestCase):
    def test_at_case_01_clean_install_and_cross_interface_search(self):
        with isolated_workspace() as workspace:
            workspace.entry.unlink()
            workspace.skill.unlink()
            result = workspace.run([str(REPO / "scripts/install.sh")])
            self.assertEqual(0, result.returncode, result.stderr)
            config = json.loads((workspace.state / "config.json").read_text(encoding="utf-8"))
            self.assertEqual("1.4.0", config["template_version"])
            skill = workspace.skill.read_text(encoding="utf-8")
            for term in ("## 背景与目标", "## 具体做法", "## 结果与证据", "## 经验与启示",
                         "invocation_mode", "include_explicit", "auto", "explicit", "reference"):
                self.assertIn(term, skill)
            empty = json.loads(workspace.run(["memkb", "kb", "map"]).stdout)
            self.assertEqual({"verified_count": 0, "unmarked_formal_count": 0, "recent": []}, empty["types"]["case"])
            draft = {"request_id": "installed-mcp", "title": "服务分派", "doc_type": "case", "summary": "分派",
                     "body_md": CASE_BODY, "tags": ["试点"], "source_note": "试点记录"}
            response, = _mcp_exchange(workspace, _mcp_call("create", "kb_write_draft", draft))
            saved = response["result"]["structuredContent"]
            found = workspace.run(["memkb", "kb", "search", "--query", "服务分派", "--include-drafts"])
            self.assertEqual([saved["note_id"]], targets(json.loads(found.stdout)["results"]))
            written = workspace.run([
                "memkb", "kb", "write-draft", "--request-id", "installed-cli", "--title", "试点复查",
                "--doc-type", "case", "--body-md", CASE_BODY, "--summary", "复查", "--tags", "试点",
                "--source-note", "试点记录",
            ])
            self.assertEqual(0, written.returncode, written.stderr)
            response, = _mcp_exchange(workspace, _mcp_call("query", "kb_search", {
                "query": "试点复查", "include_drafts": True,
            }))
            self.assertEqual([json.loads(written.stdout)["note_id"]],
                             targets(response["result"]["structuredContent"]["results"]))


class CurrentQueries(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.ws = stack.enter_context(isolated_workspace())
        stack.enter_context(patch.dict(os.environ, self.ws.env, clear=True))
        result = self.ws.init()
        self.assertEqual(0, result.returncode, result.stderr)

    def note(self, name, *, directory="60-cases", kind="case", status="verified", mode="", day=1,
             extra="", tags="售后, 试点", note_id=None, body="试点人员反馈分派更快。"):
        fields = [
            f"id: {note_id or name}", f"title: 售后试点 {name}", f"type: {kind}",
            f"tags: [{tags}]", f"updated_at: 2026-12-{day:02d}", "summary: 缺少耗时基线。",
        ]
        if status:
            fields.append("status: " + status)
        if mode:
            fields.append("invocation_mode: " + mode)
        path = self.ws.vault / directory / (name + ".md")
        path.write_text("\n".join(["---", *fields, extra, "---", "## 结果与证据", body]), encoding="utf-8")
        return path

    def denied(self, code, **arguments):
        with self.assertRaises(MemKBError) as caught:
            kb_read(**arguments)
        self.assertEqual(code, caught.exception.code)
        return caught.exception.details

    def ranking(self, kind="case"):
        report = build_report(resolve_runtime_paths(), as_of_utc=datetime.now(timezone.utc), doc_type=kind)
        return {item["rel_path"]: item["read_count"] for item in report["active_ranking"]}

    def test_at_case_03_states_tags_mismatch_and_manual_promotion(self):
        self.note("other", directory="10-research", kind="research")
        self.note("single", tags="试点")
        inbox = self.note("inbox", directory="00-inbox", status="draft")
        self.note("unmarked", status=None)
        self.note("retired", status="deprecated")
        self.note("project", extra="scope: project:legacy")
        self.note("bad", status="future")
        self.note("broken", extra="x: [")
        self.note("draft", status="draft")
        self.note("first", note_id="dup")
        self.note("second", note_id="dup")
        asset = "_assets/kits/fixture.md"
        (self.ws.vault / asset).write_text("fixture", encoding="utf-8")
        self.note("misplaced", kind="kit", extra=f"template_files: [{asset}]\ntool_entrypoint: tool.py")
        self.note("wrongtool", kind="playbook", extra="tool_entrypoint: tool.py")
        duplicates = ["60-cases/first.md", "60-cases/second.md"]
        query = dict(query="售后试点", tags=["售后", "试点"], doc_type="case")
        expected = [duplicates[0], "misplaced", duplicates[1], "unmarked", "wrongtool"]
        self.assertEqual(["other", *expected[:3], "single", *expected[3:]],
                         targets(kb_search(query="售后试点")["results"]))
        self.assertEqual(expected, targets(kb_search(**query)["results"]))
        all_hits = kb_search(**query, include_drafts=True, include_deprecated=True, include_explicit=True)["results"]
        self.assertEqual(["inbox", "draft", *expected[:2], "retired", *expected[2:]], targets(all_hits))
        self.assertEqual(3, kb_map()["invalid_count"])
        self.assertEqual(2, kb_map()["duplicate_id_count"])
        self.assertEqual(duplicates, self.denied("DUPLICATE_NOTE_ID", target="dup")["paths"])
        for path in duplicates:
            self.assertEqual(path, kb_read(target_kind="path", target=path)["target"])
        for name in ("misplaced", "wrongtool"):
            item = kb_read(target=name)
            self.assertEqual("case", item["doc_type"])
            self.assertIn("TYPE_DIR_MISMATCH", item["anomalies"])
            self.assertFalse({"template_files", "resolved_assets", "resolved_tool", "tool_status"} & item.keys())
        self.assertNotIn(asset, ops_doctor.doctor()["kit_assets"]["orphan_assets"])
        for name in ("project", "bad", "broken"):
            details = self.denied("INVALID_ARGUMENT", target=f"60-cases/{name}.md", target_kind="path",
                                  allow_deprecated=True, allow_draft=True)
            self.assertEqual("invalid", details["effective_status"])
        self.assertEqual("状态未填写", kb_read(target="unmarked")["status_label"])
        self.note("inbox", directory="00-inbox", extra="supersedes: retired")
        self.assertEqual("draft", self.denied("INVALID_ARGUMENT", target="inbox")["effective_status"])
        inbox.rename(self.ws.vault / "60-cases/inbox.md")
        self.assertIn("inbox", targets(kb_search(**query)["results"]))
        self.assertIn("试点人员反馈", kb_read(target="inbox", section="结果与证据")["sections"][0])
        self.assertEqual("inbox", kb_read(target="retired", allow_deprecated=True)["superseded_by"]["target"])
        self.note("inbox", status="deprecated")
        self.assertNotIn("inbox", targets(kb_search(**query)["results"]))
        self.assertEqual("deprecated", kb_read(target="inbox", allow_deprecated=True)["effective_status"])

    def test_at_case_08_original_five_types_promote_map_search_read_stats(self):
        paths = {"research": "10-research", "decision": "20-decisions", "playbook": "30-playbooks",
                 "concept": "40-concepts", "kit": "50-kits"}
        tools = self.ws.root / "tools"
        tools.mkdir()
        os.environ["MEMKB_TOOLS_ROOT"] = str(tools)
        (tools / "demo.py").write_text("raise AssertionError()", encoding="utf-8")
        (self.ws.vault / "_assets/kits/demo.md").write_text("demo", encoding="utf-8")
        for kind, directory in paths.items():
            args = {"request_id": "legacy-" + kind, "doc_type": kind, "title": "legacy-" + kind,
                    "summary": "流程复查", "body_md": COMPLIANT_BODIES[kind], "tags": ["售后"],
                    "source_note": "Synthetic fixture"}
            if kind == "kit":
                args["template_files"] = ["_assets/kits/demo.md"]
            if kind == "playbook":
                args["tool_entrypoint"] = "demo.py"
            receipt = kb_write_draft(**args)
            source = self.ws.vault / receipt["rel_path"]
            source.write_text(source.read_text(encoding="utf-8").replace('status: "draft"', 'status: "verified"'),
                              encoding="utf-8")
            path = f"{directory}/{kind}.md"
            source.rename(self.ws.vault / path)
            self.assertEqual([receipt["note_id"]], targets(kb_search(query="流程复查", doc_type=kind)["results"]))
            self.assertEqual([receipt["note_id"]], targets(kb_map()["types"][kind]["recent"]))
            read = kb_read(target=receipt["note_id"])
            self.assertEqual((args["body_md"], "auto"), (read["body_md"], read["invocation_mode"]))
            if kind == "kit":
                self.assertTrue(read["resolved_assets"][0]["exists"])
            if kind == "playbook":
                self.assertEqual("found", read["tool_status"])
            self.assertEqual({path: 1}, self.ranking(kind))

    def test_at_mode_04_malformed_modes_and_broken_drafts(self):
        raw_modes = (" ", '""', "null", "42", "false", "[auto]", "Auto", '"auto "', "unknown")
        for index, raw in enumerate(raw_modes):
            self.note(f"bad{index}", mode=raw)
        for name, extra in (("broken", "x: ["), ("duplicate", "invocation_mode: reference")):
            self.note(name, directory="00-inbox", mode="explicit", extra=extra)
        before = snapshot_paths(self.ws.vault)
        report = ops_doctor.doctor()["vault"]
        self.assertEqual(before, snapshot_paths(self.ws.vault))
        self.assertEqual(len(raw_modes), report["anomaly_counts"]["INVALID_INVOCATION_MODE"])
        self.assertEqual(2, report["anomaly_counts"]["YAML_PARSE_ERROR"])
        for item in report["notes"]:
            self.assertNotIn("invocation_mode", item["invalid_fields"])
        for explicit in (True, False):
            flags = {"include_explicit": explicit, "include_drafts": True}
            mapped = kb_map(**flags)
            self.assertEqual({"count": 2, "recent": []}, mapped["untyped_drafts"])
            self.assertEqual({"verified_count": len(raw_modes), "draft_count": 0, "unmarked_formal_count": 0,
                              "recent": []}, mapped["types"]["case"])
            self.assertEqual([], kb_search(query="试点", **flags)["results"])
        for name in ("broken", "duplicate"):
            args = dict(target=f"00-inbox/{name}.md", target_kind="path")
            self.denied("INVALID_ARGUMENT", **args)
            item = kb_read(**args, allow_draft=True)
            self.assertEqual(["YAML_PARSE_ERROR"], item["anomalies"])
            self.assertTrue(item["parse_error"])
            self.assertIsNone(item["invocation_mode"])
            self.assertIn("分派更快", item["body_md"])
        self.assertFalse((self.ws.state / usage_stats.STATS_DATABASE).exists())
        for index in range(len(raw_modes)):
            item = kb_read(target=f"bad{index}")
            self.assertIsNone(item["invocation_mode"])
            self.assertEqual(["INVALID_INVOCATION_MODE"], item["anomalies"])
        self.assertEqual({f"60-cases/bad{i}.md": 1 for i in range(len(raw_modes))}, self.ranking())
        self.note("bad0")
        self.assertEqual(["bad0"], targets(kb_search(query="试点")["results"]))
        self.assertEqual("auto", kb_read(target="bad0")["invocation_mode"])

    def test_at_mode_05_limit_sorting_and_latest_successor(self):
        self.note("E", day=4, mode="explicit")
        self.assertEqual({"verified_count": 1, "unmarked_formal_count": 0, "recent": []}, kb_map()["types"]["case"])
        self.note("R", day=3, mode="reference")
        self.note("A", day=2, mode="auto")
        self.note("U")
        for explicit, expected in ((True, "E"), (False, "R")):
            self.assertEqual([expected], targets(kb_map(include_explicit=explicit,
                                                      max_recent_per_type=1)["types"]["case"]["recent"]))
            self.assertEqual([expected], targets(kb_search(query="售后", include_explicit=explicit, limit=1)["results"]))
        self.note("old", status="deprecated")
        self.note("R", day=3, mode="reference", extra="supersedes: old")
        self.note("E", day=4, mode="explicit", extra="supersedes: old")
        self.note("Z", day=3)
        for explicit in (False, True):
            rows = kb_search(query="售后", include_explicit=explicit, include_deprecated=True)["results"]
            self.assertEqual((["E"] if explicit else []) + ["R", "Z", "A", "U", "old"], targets(rows))
            expected = {"target_kind": "id", "target": "E", "title": "售后试点 E"} if explicit else None
            self.assertEqual(expected, rows[-1]["superseded_by"])
        self.assertEqual("E", kb_read(target="old", allow_deprecated=True)["superseded_by"]["target"])

    def test_at_mode_05_independent_switches_including_untyped_inbox(self):
        self.note("formal", mode="explicit", status="draft")
        self.note("inbox", directory="00-inbox", mode="explicit")
        self.note("unknown", directory="00-inbox", kind="future", mode="explicit")
        self.note("old", mode="explicit", status="deprecated")
        for drafts, deprecated, explicit in product((False, True), repeat=3):
            options = dict(include_drafts=drafts, include_explicit=explicit)
            expected = ["inbox", "unknown", "formal"] if drafts and explicit else []
            if deprecated and explicit:
                expected.append("old")
            actual = kb_search(query="售后", include_deprecated=deprecated, **options)["results"]
            self.assertEqual(expected, targets(actual))
            mapped = kb_map(**options)
            self.assertEqual(["inbox", "formal"] if drafts and explicit else [], targets(mapped["types"]["case"]["recent"]))
            if drafts:
                self.assertEqual(2, mapped["types"]["case"]["draft_count"])
                self.assertEqual(1, mapped["untyped_drafts"]["count"])
                self.assertEqual(["unknown"] if explicit else [], targets(mapped["untyped_drafts"]["recent"]))

    def test_at_mode_06_latest_explicit_mode_even_with_same_size_and_time(self):
        original = self.note("current", mode="auto", body="12345678")
        self.note("other")
        self.assertEqual(["current", "other"], targets(kb_search(query="售后")["results"]))
        stat = original.stat()
        self.note("current", mode="explicit", body="1234")
        os.utime(original, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.assertEqual((stat.st_size, stat.st_mtime_ns), (original.stat().st_size, original.stat().st_mtime_ns))
        for state in ("verified", "draft", "deprecated"):
            if state != "verified":
                self.note("current", mode="explicit", status=state, body="1234")
            for by_path, section in product((True, False), (None, "结果与证据")):
                args = {"target": "60-cases/current.md" if by_path else "current",
                        "target_kind": "path" if by_path else "id", "section": section}
                if state != "verified":
                    self.denied("INVALID_ARGUMENT", **args)
                    args["allow_" + state] = True
                item = kb_read(**args)
                self.assertEqual(("explicit", state), (item["invocation_mode"], item["effective_status"]))
                self.assertEqual("## 结果与证据\n1234", item["sections"][0] if section else item["body_md"])
            self.assertEqual(["other"], targets(kb_map()["types"]["case"]["recent"]))
            self.assertEqual(["other"], targets(kb_search(query="售后")["results"]))

    def test_unadopted_cases_rejected_before_open_and_binding_rechecked(self):
        hidden = self.note("hidden")
        alias = "10-research/alias.md"
        (self.ws.vault / alias).symlink_to(hidden)
        config_path = self.ws.state / "config.json"
        current = config_path.read_text(encoding="utf-8")
        legacy = json.dumps(dict(json.loads(current), template_version="1.1.0"))
        config_path.write_text(legacy, encoding="utf-8")
        original = os.open

        def reject_early_open(path, *args, **kwargs):
            self.assertNotIn(path, ("60-cases", "hidden.md", hidden))
            return original(path, *args, **kwargs)

        with patch("os.open", side_effect=reject_early_open):
            for target in (alias, "60-cases/hidden.md"):
                self.denied("INVALID_ARGUMENT", target=target, target_kind="path")
            self.denied("PATH_NOT_FOUND_RESCAN", target="hidden")
            self.assertEqual([], kb_search(query="试点")["results"])
            self.assertEqual(0, kb_store.reindex()["note_count"])
            self.assertEqual({}, self.ranking())
            self.assertEqual(0, ops_doctor.doctor()["vault"]["note_count"])
        with closing(sqlite3.connect(self.ws.state / kb_store.INDEX_DATABASE)) as connection:
            self.assertEqual([], connection.execute("SELECT rel_path FROM kb_docs").fetchall())
        config_path.write_text(current, encoding="utf-8")
        self.assertEqual("hidden", kb_read(target=alias, target_kind="path")["target"])
        read = kb_store.read_note

        def rebind(paths, rel_path, *, vault_fd=None):
            result = read(paths, rel_path, vault_fd=vault_fd)
            if vault_fd is None:
                config_path.write_text(legacy, encoding="utf-8")
            return result

        with patch.object(kb_store, "read_note", side_effect=rebind):
            self.denied("CONFIG_CONFLICT", target="hidden")

    def test_scanned_note_swapped_for_symlink_before_open_is_rejected(self):
        source = self.note("racing", directory="10-research", kind="research")
        hidden = self.note("hidden")
        config_path = self.ws.state / "config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config_path.write_text(json.dumps(dict(config, template_version="1.1.0")), encoding="utf-8")
        original = os.open
        attempted = []

        def swap(path, flags, *args, **kwargs):
            if path == "racing.md" and kwargs.get("dir_fd") is not None:
                attempted.append(path)
                source.rename(source.with_suffix(".saved"))
                source.symlink_to(hidden)
            return original(path, flags, *args, **kwargs)

        with patch("os.open", side_effect=swap), self.assertRaises(MemKBError) as caught:
            kb_search(query="售后")
        self.assertEqual(["racing.md"], attempted)
        self.assertEqual("PATH_BOUNDARY_VIOLATION", caught.exception.code)
        self.assertFalse((self.ws.state / kb_store.INDEX_DATABASE).exists())
