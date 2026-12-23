"""AT-18 500-note search and rebuild performance acceptance."""

import os
import sys
import unittest
from time import perf_counter
from unittest.mock import patch

from helpers import isolated_workspace
from memkb import kb_store, ops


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
