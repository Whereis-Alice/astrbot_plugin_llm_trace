"""使用临时数据库验证记录与全文索引，测试不访问 AstrBot 的数据目录。"""

import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from astrbot_plugin_llm_trace.storage import Storage


def sample(i, *, changed=True):
    return {
        "id": str(i),
        "ts": time.time(),
        "input": {
            "prompt": f"prompt-{i} 小猫眨眼{i}",
            "plugin_changes": [{"plugin": "example"}] if changed else [],
        },
        "session": {"umo": "demo"},
        "output": {"text": f"response-{i}", "usage": {"output": 10}},
        "tool_turns": [{"tool": "demo"}] if changed else [],
    }


class StorageTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cfg = {"storage_dir": folder.name}
        self.store = Storage(None, self.cfg)
        self.addCleanup(self.store.close)

    def assert_consistent(self):
        with sqlite3.connect(self.store.db_path) as db:
            self.addCleanup(db.close)
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone(), ("ok",))
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            if self.store._has_fts5:
                db.execute("INSERT INTO records_fts(records_fts, rank) VALUES('integrity-check', 1)")

    def test_delete_ids(self):
        for i in range(3):
            self.store.write(sample(i))
        self.assertEqual(self.store.delete(["0", "0", "2", "missing"]), 2)
        self.assertEqual(self.store.query(keyword="小猫眨眼0")[1], 0)
        self.assertEqual(self.store.query(keyword="小猫眨眼1")[1], 1)
        self.assertEqual(self.store.query(plugin="example")[1], 1)
        self.assertEqual(self.store.delete(["0"]), 0)
        self.assert_consistent()

    def test_delete_batch_and_replacement(self):
        with self.store._connect(write=True) as db:
            db.execute("BEGIN")
            for i in range(505):
                self.store._insert_record_in_tx(db, sample(i))
            db.commit()
        self.store.write({**sample(505, changed=False), "id": "504"})
        self.assertEqual(self.store.delete([str(i) for i in range(503)]), 503)
        self.assertEqual(self.store.query(keyword="prompt-504")[1], 0)
        self.assertEqual(self.store.query(keyword="prompt-505")[1], 1)
        self.assertEqual(self.store.query(plugin="example")[1], 1)
        self.assert_consistent()

    def test_filters_and_delete(self):
        self.store.write(sample(1))
        self.store.write(sample(2, changed=False))
        for key in ("has_tools", "has_changes"):
            for value, expected in ((True, "1"), (False, "2")):
                rows, total = self.store.query(**{key: value})
                self.assertEqual((total, rows[0]["id"]), (1, expected))
        self.assertEqual(self.store.delete(filters={"keyword": "  "}), 0)
        self.assertEqual(self.store.delete(filters={"has_tools": False}), 1)
        self.assertEqual(self.store.query()[0][0]["id"], "1")
        self.assert_consistent()

    def test_retention_and_vacuum(self):
        self.cfg.update(retention_days=7, max_records=1)
        for i, age in enumerate((1, 9, 0)):
            self.store.write({**sample(i), "ts": time.time() - 86400 * age})
        self.assertEqual(self.store.cleanup(), {"expired": 1, "trimmed": 1})
        self.store.vacuum()
        self.assertEqual(self.store.query(keyword="prompt-2")[1], 1)
        self.assert_consistent()
        self.assertEqual(self.store.delete(clear_all=True), 1)
        self.assert_consistent()

    def test_no_fts(self):
        self.store._has_fts5 = False
        self.store.write(sample(1))
        self.assertEqual(self.store.query(keyword="小猫眨眼")[1], 1)
        self.assertEqual(self.store.delete(["1"]), 1)
        self.assertEqual(self.store.query()[1], 0)

    def test_oversize_prompt(self):
        text = "🐱用户输入" * 16000
        rec = sample(4)
        rec["input"].update(
            prompt=text,
            prompt_before=text,
            prompt_annotations=[{"start": 2, "end": len(text), "fragment": text[2:]}],
        )
        self.store.write(rec)
        self.assertEqual(rec["input"]["prompt"], text)
        saved = self.store.get_record("4")
        self.assertTrue(saved["truncated"])
        self.assertLessEqual(len(json.dumps(saved, ensure_ascii=False).encode()), 200 * 1024)
        self.assertEqual(saved["output"], rec["output"])
        inp = saved["input"]
        self.assertTrue(inp["prompt"].startswith("🐱用户输入"))
        for a in inp.get("prompt_annotations", []):
            self.assertLessEqual(a["end"], len(inp["prompt"]))
            self.assertEqual(a["fragment"], inp["prompt"][a["start"] : a["end"]])

    def test_budget_applies_to_tool_arguments_and_metadata(self):
        self.cfg.update(max_record_size_kb=2, compress=False)
        rec = sample(5)
        rec["tool_turns"][0]["args"] = {"huge": "abc" * 15000}
        rec["input"]["available_tools"] = [{"name": "tool"}] * 500
        self.store.write(rec)
        saved = self.store.get_record("5")
        self.assertEqual(saved["id"], "5")
        self.assertEqual(saved["output"]["usage"], {"output": 10})
        self.assertTrue(saved["truncated"])
        self.assertLessEqual(self.store.query(summary=True)[0][0]["raw_bytes"], 2048)

    def test_legacy_reimport(self):
        old_dir = Path(self.cfg["storage_dir"]) / "records"
        old_dir.mkdir()
        path = old_dir / "old.jsonl"
        line = json.dumps(sample(1)) + "\n"
        path.write_text(line, encoding="utf-8")
        self.assertEqual(self.store.migrate_legacy_files(), 1)
        self.assertEqual(self.store.migrate_legacy_files(), 0)
        path.write_text(line + json.dumps(sample(2)) + "\n", encoding="utf-8")
        self.assertEqual(self.store.migrate_legacy_files(), 1)
        self.assertEqual(self.store.query(keyword="小猫眨眼")[1], 2)
        self.assert_consistent()

    def test_export_stream(self):
        for i in range(4):
            self.cfg["compress"] = bool(i % 2)
            rec = sample(i)
            rec["input"]["prompt"] += "\n第二行"
            self.store.write(rec)
        rows, total = self.store.query(keyword="小猫", page_size=3, sort="ts_asc")
        args = {"limit": 3, "keyword": "小猫", "sort": "ts_asc"}
        data = json.loads(b"".join(self.store.iter_export(fmt="json", **args)))
        self.assertEqual((data["total"], data["count"], data["items"]), (total, 3, rows))
        data = b"".join(self.store.iter_export(fmt="jsonl", **args))
        self.assertEqual([json.loads(line) for line in data.splitlines()], rows)
        empty = self.store.iter_export(fmt="json", limit=1, keyword="nothing-here")
        self.assertEqual(json.loads(b"".join(empty))["items"], [])

    def test_export_keeps_one_snapshot(self):
        self.store.write(sample(1))
        stream = self.store.iter_export(fmt="json", limit=10)
        header = next(stream)
        self.store.write(sample(2))
        exported = json.loads(header + b"".join(stream))
        self.assertEqual(exported["total"], 1)
        self.assertEqual([r["id"] for r in exported["items"]], ["1"])
        self.assertEqual(self.store.query()[1], 2)


if __name__ == "__main__":
    unittest.main()
