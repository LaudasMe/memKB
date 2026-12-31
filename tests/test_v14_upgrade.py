"""Run real historical programs in place, then switch to the candidate."""

import json
import select
import subprocess
import unittest
from hashlib import sha256

from helpers import REPO, isolated_workspace, snapshot_paths
from test_mcp import call, initialize, wire
from test_v14_recovery import build_package, case, execute, rows, write

RELEASES = {
    "1.3.0": "ef78add5a61ef170f144310f3a66ac86b94c601d",
    "1.3.1": "26d7630674a378ec230d0cbcb429a9af04247ffe",
}
LEGACY = {
    "research": ("10-research", ["调研问题", "发现与证据", "结论"]),
    "decision": ("20-decisions", ["背景", "决策与理由", "影响"]),
    "playbook": ("30-playbooks", ["适用条件", "操作步骤", "结果验证"]),
    "concept": ("40-concepts", ["定义", "使用场景", "示例"]),
    "kit": ("50-kits", ["适用场景", "使用方法", "结构与占位符说明"]),
}


def checkout(ws, version):
    # Read only the pinned release files, without changing the developer's index.
    folder = ws.home / ".local/share/memkb/versions" / ("v" + version)
    folder.mkdir(parents=True)
    archive = ws.root / "historical.tar"
    execute(ws, "git", "-C", REPO, "archive", "-o", archive, RELEASES[version],
            "bin", "assets", "memkb", "scripts")
    execute(ws, "tar", "-xf", archive, "-C", folder)
    if f'__version__ = "{version}"' not in (folder / "memkb/__init__.py").read_text():
        raise AssertionError("Unexpected historical release")
    return folder


def promote(ws, receipt, directory):
    path = ws.vault / receipt["rel_path"]
    path.write_text(path.read_text().replace('status: "draft"', 'status: "verified"'))
    return path.rename(ws.vault / directory / path.name)


def evidence(ws):
    return {
        "binding": json.loads((ws.state / "config.json").read_text()),
        "notes": {p.relative_to(ws.vault).as_posix(): sha256(p.read_bytes()).hexdigest()
                  for folder in LEGACY.values() for p in (ws.vault / folder[0]).glob("*.md")},
        "requests": rows(ws),
        "index": rows(ws, "kb-index.sqlite", "SELECT * FROM index_meta ORDER BY key"),
        "stats": rows(ws, "usage_stats.sqlite", "SELECT * FROM stats_meta"),
        "reads": rows(ws, "usage_stats.sqlite", "SELECT * FROM daily_reads ORDER BY note_key"),
        "observations": rows(ws, "usage_stats.sqlite", "SELECT * FROM note_observations ORDER BY note_key"),
    }


class HistoricalUpgrade(unittest.TestCase):
    def test_case_04_08_mode_03_replay_both_releases(self):
        for version in RELEASES:
            with self.subTest(version=version), isolated_workspace() as ws:
                old = checkout(ws, version)
                entry = old / "bin/memkb"
                tools = ws.root / "tools"
                tools.mkdir()
                (tools / "demo.py").write_text("# test\n")
                execute(ws, entry, "init", "--tools-root", tools)
                ws.skill.write_bytes((old / "assets/skill/memory-kb/SKILL.md").read_bytes())
                (ws.vault / "_assets/kits/example.md").write_text("原始模板")
                requests = []
                receipts = []
                for kind, (directory, headings) in LEGACY.items():
                    args = {
                        "request_id": "legacy-" + kind, "title": "历史试点 " + kind,
                        "doc_type": kind, "tags": ["历史", "试点"], "summary": "旧版正式笔记",
                        "source_note": "隔离实验", "body_md": "\n".join(f"## {h}\n历史记录。" for h in headings),
                    }
                    if kind == "kit":
                        args["template_files"] = ["_assets/kits/example.md"]
                    if kind == "playbook":
                        args["tool_entrypoint"] = "demo.py"
                    receipt = write(ws, args, entry=entry)
                    self.assertTrue(receipt["indexed"])
                    requests.append(args)
                    receipts.append(receipt)
                    promote(ws, receipt, directory)
                    execute(ws, entry, "kb", "read", "--target", receipt["note_id"])
                before = evidence(ws)
                self.assertEqual(5, len(before["notes"]))
                self.assertEqual([1] * 5, [row["read_count"] for row in before["reads"]])
                self.assertEqual(1, before["stats"][0]["schema_version"])
                self.assertEqual("1", {r["key"]: r["value"] for r in before["index"]}["index_schema_version"])
                self.assertEqual("1.1.0", before["binding"]["template_version"])
                board = ws.vault / "治理看板.base"
                asset_bytes = {name: (ws.vault / name).read_bytes() for name in ("INDEX.md", board.name)}
                package = build_package(ws.root)
                upgrade = [REPO / "scripts/upgrade.sh", package]
                snapshot = snapshot_paths(ws.home, ws.state, ws.vault)
                execute(ws, *upgrade, "--dry-run")
                self.assertEqual(snapshot, snapshot_paths(ws.home, ws.state, ws.vault))
                execute(ws, *upgrade)
                after = evidence(ws)
                for key in ("notes", "requests", "reads", "observations", "stats", "index"):
                    self.assertEqual(before[key], after[key])
                self.assertEqual(dict(before["binding"], template_version="1.4.0",
                                      updated_at=after["binding"]["updated_at"]), after["binding"])
                self.assertEqual(ws.entry.resolve(), ws.home / ".local/share/memkb/versions/v1.4.0/bin/memkb")
                for name, data in asset_bytes.items():
                    backup = ws.state / "backups/template-assets" / (sha256(data).hexdigest() + "-" + name)
                    self.assertEqual(data, backup.read_bytes())
                    self.assertEqual((REPO / "assets/vault" / name).read_bytes(), (ws.vault / name).read_bytes())
                doctor = json.loads(execute(ws, ws.entry, "doctor"))
                self.assertEqual("known_legacy", doctor["skill"]["match"])
                self.assertEqual("ready", doctor["command"]["status"])
                self.assertEqual("ready", doctor["vault_templates"]["status"])
                self.assertEqual([], doctor["vault"]["missing_directories"])
                mapping = json.loads(execute(ws, ws.entry, "kb", "map"))
                for args, receipt in zip(requests, receipts):
                    kind = args["doc_type"]
                    self.assertEqual(receipt, write(ws, args))
                    write(ws, dict(args, invocation_mode="auto"), error="IDEMPOTENCY_CONFLICT")
                    self.assertEqual(1, mapping["types"][kind]["verified_count"])
                    hits = json.loads(execute(ws, ws.entry, "kb", "search", "--query", "历史试点", "--doc-type", kind))
                    self.assertEqual([receipt["note_id"]], [r["target"] for r in hits["results"]])
                    note = json.loads(execute(ws, ws.entry, "kb", "read", "--target", receipt["note_id"]))
                    self.assertEqual((kind, "auto", args["body_md"]), (note["doc_type"], note["invocation_mode"], note["body_md"]))
                    stats = json.loads(execute(ws, ws.entry, "stats", "--json", "--type", kind))
                    self.assertNotEqual("vault_incomplete", stats["status"])
                    self.assertEqual([2], [r["read_count"] for r in stats["active_ranking"]])
                self.assertEqual(before["notes"], evidence(ws)["notes"])
                self.assertEqual(before["requests"], rows(ws))
                args = case("new")
                receipt = write(ws, args)
                self.assertEqual(receipt, write(ws, args))
                write(ws, dict(args, invocation_mode="auto"), error="IDEMPOTENCY_CONFLICT")
                args.pop("invocation_mode")
                write(ws, args, error="IDEMPOTENCY_CONFLICT")
                promote(ws, receipt, "60-cases")
                execute(ws, ws.entry, "kb", "read", "--target", receipt["note_id"])
                stats = json.loads(execute(ws, ws.entry, "stats", "--type", "case", "--json"))
                self.assertEqual([1], [r["read_count"] for r in stats["active_ranking"]])
                print("V14-HISTORY", json.dumps(dict(version=version, commit=RELEASES[version], arguments=requests,
                                                     before=before, upgraded=after["binding"], final=evidence(ws)),
                                               ensure_ascii=False))
                (ws.vault / "60-cases").rename(ws.root / "away")
                stats = json.loads(execute(ws, ws.entry, "stats", "--json"))
                self.assertEqual("vault_incomplete", stats["status"])
                (ws.root / "away").rename(ws.vault / "60-cases")
                execute(ws, *upgrade, "--sync-skill")
                backup, = (ws.state / "backups").glob("SKILL*.bak")
                self.assertEqual((old / "assets/skill/memory-kb/SKILL.md").read_bytes(), backup.read_bytes())
                self.assertEqual((REPO / "assets/skill/memory-kb/SKILL.md").read_bytes(), ws.skill.read_bytes())
                current = evidence(ws)
                execute(ws, upgrade[0], "--rollback", "v" + version, "--restore-skill", backup)
                self.assertEqual(entry, ws.entry.resolve())
                self.assertEqual(backup.read_bytes(), ws.skill.read_bytes())
                self.assertEqual(current, evidence(ws))

    def test_case_06_same_mcp_process_before_refusal_and_after_adoption(self):
        with isolated_workspace() as ws:
            old = checkout(ws, "1.3.1")
            execute(ws, old / "bin/memkb", "init")
            directory = ws.vault / "60-cases"
            directory.mkdir()
            (directory / "example.md").write_text("---\nid: unique\ntitle: 独有样本\ntype: case\n---\n证据")
            (ws.vault / "00-inbox/in.md").write_text("---\nid: draft\ntitle: 收件箱\ntype: case\n---\n内容")
            (ws.vault / "40-concepts/alias.md").symlink_to(directory / "example.md")
            (ws.vault / "40-concepts/old.md").write_text(
                "---\nid: active\ntitle: Old\ntype: concept\nstatus: verified\ntags: [a]\n"
                "updated_at: 2026-12-01\nsummary: historical\n---\nold")
            install = [REPO / "scripts/install.sh", "--upgrade-templates"]
            with subprocess.Popen([ws.entry, "mcp"], cwd=ws.working_directory, env=ws.env,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
                try:
                    def send(message):
                        process.stdin.write(wire(message))
                        process.stdin.flush()
                        self.assertTrue(select.select([process.stdout], [], [], 15)[0])
                        return json.loads(process.stdout.readline())["result"]

                    def invoke(tool, **params):
                        return json.loads(send(call(1, tool, params))["content"][0]["text"])

                    def verify(enabled):
                        cli = json.loads(execute(ws, ws.entry, "kb", "search", "--query", "独有样本"))
                        self.assertEqual(cli, invoke("kb_search", query="独有样本"))
                        self.assertEqual(["unique"] if enabled else [], [r["target"] for r in cli["results"]])
                        mapping = invoke("kb_map", include_drafts=True)
                        self.assertEqual(mapping, json.loads(execute(ws, ws.entry, "kb", "map", "--include-drafts")))
                        self.assertEqual(int(not enabled), mapping["untyped_drafts"]["count"])
                        group = mapping["types"]["case"]
                        self.assertEqual((int(enabled), int(enabled)), (group["unmarked_formal_count"], group["draft_count"]))
                        for target, kind in (("unique", "id"), ("60-cases/example.md", "path"), ("40-concepts/alias.md", "path")):
                            note = invoke("kb_read", target=target, target_kind=kind)
                            if enabled:
                                self.assertEqual("unmarked_formal", note["effective_status"])
                            else:
                                self.assertIn("code", note)
                                self.assertNotIn("body_md", note)
                        report = json.loads(execute(ws, ws.entry, "doctor"))
                        self.assertEqual(enabled, "60-cases/example.md" in json.dumps(report["vault"]))
                        execute(ws, ws.entry, "reindex")
                        docs = rows(ws, "kb-index.sqlite", "SELECT rel_path, doc_type FROM kb_docs")
                        self.assertEqual(int(enabled), sum(r["rel_path"].startswith("60-cases/") for r in docs))
                        if not enabled:
                            self.assertEqual("VAULT_UNAVAILABLE", invoke("kb_write_draft", **case("denied"))["code"])
                            self.assertEqual([], rows(ws))

                    # Wait for startup preference checks before taking the dry-run snapshot.
                    self.assertIn("preferences", invoke("pref_read"))
                    previous = snapshot_paths(ws.home, ws.state, ws.vault)
                    preview = execute(ws, *install, "--dry-run")
                    self.assertIn(str(directory), preview)
                    self.assertEqual(previous, snapshot_paths(ws.home, ws.state, ws.vault))
                    verify(False)
                    execute(ws, *install, error="INSTALL_CONFLICT")
                    verify(False)
                    self.assertEqual("old", invoke("kb_read", target="active")["body_md"])
                    self.assertEqual([1], [r["read_count"] for r in rows(ws, "usage_stats.sqlite", "SELECT * FROM daily_reads")])
                    execute(ws, *install, "--adopt-existing-cases", ws.vault)
                    verify(True)
                    self.assertEqual([1], [r["read_count"] for r in rows(ws, "usage_stats.sqlite",
                                                                      "SELECT * FROM daily_reads WHERE note_key LIKE '%active%'")])
                finally:
                    process.stdin.close()
                    process.wait(timeout=10)
            self.assertEqual(0, process.returncode)
            restarted = json.loads(execute(ws, ws.entry, "mcp", data=wire(initialize("2025-11-25")).decode()))
            self.assertEqual("1.4.0", restarted["result"]["serverInfo"]["version"])
