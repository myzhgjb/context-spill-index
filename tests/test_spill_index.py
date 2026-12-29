import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from spill_index import SpillConfig, SpillStore, tokenize, _sample_log


class TestSpillIndex(unittest.TestCase):
    def setUp(self):
        self.store = SpillStore(SpillConfig(max_inline_bytes=256, max_snippet_chars=200, state_budget_bytes=512))

    def tearDown(self):
        self.store.close()

    def test_tokenize_chinese_and_english(self):
        terms = tokenize("Agent 工具 输出 溢出 索引 tool output")
        self.assertIn("agent", terms)
        self.assertIn("工", terms)
        self.assertIn("具", terms)
        self.assertIn("output", terms)
        self.assertNotIn("the", terms)

    def test_small_output_inline(self):
        res = self.store.ingest("read_file", "端口 8080")
        self.assertFalse(res.spilled)
        self.assertEqual(res.handle, "")
        self.assertEqual(res.context_text, "端口 8080")

    def test_large_output_spilled(self):
        res = self.store.ingest("run_tests", _sample_log(), {"command": "pytest -q"})
        self.assertTrue(res.spilled)
        self.assertTrue(res.handle.startswith("ctx_get:"))
        self.assertLess(res.context_bytes, res.raw_bytes * 0.2)
        self.assertGreater(res.terms, 50)

    def test_search_returns_error_lines(self):
        res = self.store.ingest("run_tests", _sample_log())
        hits = self.store.search("连接超时")
        self.assertTrue(hits)
        self.assertEqual(hits[0].handle, res.handle)
        self.assertIn("连接超时", hits[0].snippet)

    def test_search_empty_query(self):
        self.store.ingest("run_tests", _sample_log())
        self.assertEqual(self.store.search(""), [])

    def test_get_returns_raw_prefix(self):
        res = self.store.ingest("run_tests", _sample_log())
        text = self.store.get(res.handle, max_chars=100)
        self.assertTrue(text.startswith("[INFO]"))
        self.assertTrue(text.endswith("..."))

    def test_get_missing_handle(self):
        with self.assertRaises(KeyError):
            self.store.get("ctx_get:999")

    def test_invalid_handle(self):
        with self.assertRaises(ValueError):
            self.store.select_lines("bad-handle", "ERROR")

    def test_select_lines_code_mode(self):
        res = self.store.ingest("run_tests", _sample_log())
        rows = self.store.select_lines(res.handle, r"ERROR.*连接超时", max_lines=2)
        self.assertEqual(len(rows), 2)
        self.assertTrue(all("ERROR" in r for r in rows))

    def test_extract_field_json(self):
        payload = '{"service": "gateway", "items": [' + ",".join(str(i) for i in range(100)) + "]}"
        res = self.store.ingest("http_fetch", payload)
        self.assertEqual(self.store.extract_field(res.handle, "service"), "gateway")
        with self.assertRaises(KeyError):
            self.store.extract_field(res.handle, "missing")

    def test_extract_field_invalid_json(self):
        res = self.store.ingest("shell", "x" * 400)
        with self.assertRaises(ValueError):
            self.store.extract_field(res.handle, "k")

    def test_resume_state_budget(self):
        res = self.store.ingest("run_tests", _sample_log())
        block, size = self.store.resume([res.handle])
        self.assertIn(res.handle, block)
        self.assertLessEqual(size, self.store.config.state_budget_bytes)

    def test_stats(self):
        self.store.ingest("read_file", "hi")
        res = self.store.ingest("run_tests", _sample_log())
        stats = self.store.stats()
        self.assertEqual(stats["records"], 1)
        self.assertEqual(stats["raw_bytes"], res.raw_bytes)
        self.assertGreater(stats["vocab_terms"], 50)

    def test_persistent_db_reopen(self):
        db = Path(__file__).resolve().parents[1] / ".work" / "spill.db"
        db.parent.mkdir(exist_ok=True)
        if db.exists():
            db.unlink()
        s1 = SpillStore(SpillConfig(max_inline_bytes=128), db_path=str(db))
        res = s1.ingest("run_tests", _sample_log())
        s1.close()
        s2 = SpillStore(SpillConfig(max_inline_bytes=128), db_path=str(db))
        self.assertEqual(s2.get(res.handle, max_chars=50).splitlines()[0].startswith("[INFO]"), True)
        s2.close()
        db.unlink()


if __name__ == "__main__":
    unittest.main()
