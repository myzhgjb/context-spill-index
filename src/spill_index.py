"""context-spill-index: 工具输出溢出卸载与本地倒排检索。

参考 mksglu/context-mode 的思路：工具输出超过阈值时不整段塞进 Agent 上下文，
而是把全文落入本机 SQLite 索引，仅回传句柄、摘要与检索提示；Agent 可通过
搜索、按行筛选、字段提取或状态块续接，按需取回少量片段。

纯 Python 标准库（sqlite3 + re + json），零第三方依赖。
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

TOKEN_RE = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]")
STOPWORDS = {"the", "a", "an", "of", "to", "in", "is", "and", "for", "on", "的", "了", "是", "在"}


def tokenize(text: str) -> List[str]:
    """中英混排切分：英文按词，中文按单字，保留可检索性。"""
    return [t for t in TOKEN_RE.findall(text.lower()) if t not in STOPWORDS]


def utc_now() -> float:
    return time.time()


@dataclass
class SpillConfig:
    max_inline_bytes: int = 4096
    max_snippet_chars: int = 480
    state_budget_bytes: int = 2048
    top_k: int = 3


@dataclass
class IngestResult:
    spilled: bool
    handle: str
    context_text: str
    raw_bytes: int
    context_bytes: int
    terms: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "spilled": self.spilled,
            "handle": self.handle,
            "raw_bytes": self.raw_bytes,
            "context_bytes": self.context_bytes,
            "saved_pct": round((1 - self.context_bytes / max(self.raw_bytes, 1)) * 100, 2),
            "terms": self.terms,
        }


@dataclass
class Hit:
    record_id: int
    handle: str
    tool: str
    score: float
    snippet: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "handle": self.handle,
            "tool": self.tool,
            "score": round(self.score, 3),
            "snippet": self.snippet,
        }


@dataclass
class SpillStore:
    """SQLite 持久化全文倒排索引 + BM25 排序。"""

    config: SpillConfig = field(default_factory=SpillConfig)
    db_path: str = ":memory:"

    def __post_init__(self) -> None:
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        cur = self.conn.cursor()
        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tool TEXT NOT NULL,
                raw TEXT NOT NULL,
                meta TEXT NOT NULL,
                created REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS postings (
                term TEXT NOT NULL,
                record_id INTEGER NOT NULL,
                tf INTEGER NOT NULL,
                PRIMARY KEY (term, record_id)
            );
            CREATE TABLE IF NOT EXISTS vocab (
                term TEXT PRIMARY KEY,
                df INTEGER NOT NULL
            );
            """
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # ---------- 写入与索引 ----------

    def _index(self, record_id: int, text: str) -> int:
        freq: Dict[str, int] = {}
        for tok in tokenize(text):
            freq[tok] = freq.get(tok, 0) + 1
        cur = self.conn.cursor()
        for term, tf in freq.items():
            cur.execute("INSERT INTO postings VALUES (?, ?, ?)", (term, record_id, tf))
            cur.execute(
                "INSERT INTO vocab VALUES (?, 1) ON CONFLICT(term) DO UPDATE SET df = df + 1",
                (term,),
            )
        self.conn.commit()
        return len(freq)

    def _summary(self, text: str, limit: int) -> str:
        lines = text.splitlines()
        if len(lines) <= 4:
            head = text[:limit]
            return head + ("..." if len(text) > limit else "")
        picked = lines[:2] + ["... (中间省略 %d 行) ..." % max(len(lines) - 4, 0)] + lines[-2:]
        summary = "\n".join(picked)
        if len(summary) > limit:
            summary = summary[:limit] + "..."
        return summary

    def ingest(self, tool: str, raw: str, meta: Optional[Dict[str, Any]] = None) -> IngestResult:
        """返回可进入上下文的最小表示；超阈值时卸载全文并给出句柄。"""
        raw_bytes = len(raw.encode("utf-8"))
        meta = meta or {}
        if raw_bytes <= self.config.max_inline_bytes:
            return IngestResult(False, "", raw, raw_bytes, raw_bytes, 0)

        cur = self.conn.cursor()
        cur.execute(
            "INSERT INTO records (tool, raw, meta, created) VALUES (?, ?, ?, ?)",
            (tool, raw, json.dumps(meta, ensure_ascii=False), utc_now()),
        )
        record_id = int(cur.lastrowid)
        self.conn.commit()
        term_count = self._index(record_id, tool + " " + raw)
        handle = f"ctx_get:{record_id}"
        summary = self._summary(raw, self.config.max_snippet_chars)
        context_text = (
            f"[{handle} tool={tool} bytes={raw_bytes} lines={len(raw.splitlines())}]\n"
            f"{summary}\n"
            f"提示: 用 search(关键词) / select_lines(正则) / extract_field(字段) 按需取回，"
            f"或 resume([{handle}]) 获取续接状态块。"
        )
        context_bytes = len(context_text.encode("utf-8"))
        return IngestResult(True, handle, context_text, raw_bytes, context_bytes, term_count)

    # ---------- 检索与按需取回 ----------

    def _total_records(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM records").fetchone()[0])

    def _best_lines(self, raw: str, terms: List[str], limit: int = 240) -> str:
        lines = raw.splitlines()
        scored: List[Tuple[int, int]] = []
        for idx, line in enumerate(lines):
            low = line.lower()
            score = sum(1 for t in terms if t in low)
            if score:
                scored.append((score, idx))
        scored.sort(key=lambda x: (-x[0], x[1]))
        chosen = sorted(idx for _, idx in scored[:3])
        if not chosen:
            return raw[:limit]
        return "\n".join(lines[i][:140] for i in chosen)[:limit]

    def search(self, query: str, k: Optional[int] = None) -> List[Hit]:
        """BM25 排序检索已卸载的工具输出，返回命中行片段。"""
        terms = tokenize(query)
        if not terms:
            return []
        n = max(self._total_records(), 1)
        avg_len = self._avg_length() or 1.0
        k1, b = 1.5, 0.75
        scores: Dict[int, float] = {}
        for term in terms:
            row = self.conn.execute("SELECT df FROM vocab WHERE term = ?", (term,)).fetchone()
            if row is None:
                continue
            df = int(row["df"])
            idf = __import__("math").log(1 + (n - df + 0.5) / (df + 0.5))
            for post in self.conn.execute(
                "SELECT p.record_id, p.tf, r.raw, r.tool FROM postings p "
                "JOIN records r ON r.id = p.record_id WHERE p.term = ?",
                (term,),
            ):
                rid = int(post["record_id"])
                tf = int(post["tf"])
                dl = len(post["raw"]) / avg_len
                norm = tf * (k1 + 1) / (tf + k1 * (1 - b + b * dl))
                scores[rid] = scores.get(rid, 0.0) + idf * norm

        limit = k or self.config.top_k
        hits: List[Hit] = []
        for rid, score in sorted(scores.items(), key=lambda x: -x[1])[:limit]:
            row = self.conn.execute("SELECT tool, raw FROM records WHERE id = ?", (rid,)).fetchone()
            hits.append(
                Hit(
                    record_id=rid,
                    handle=f"ctx_get:{rid}",
                    tool=row["tool"],
                    score=score,
                    snippet=self._best_lines(row["raw"], terms),
                )
            )
        return hits

    def _avg_length(self) -> float:
        row = self.conn.execute("SELECT AVG(LENGTH(raw)) FROM records").fetchone()
        return float(row[0] or 0.0)

    def get(self, handle: str, max_chars: int = 1200) -> str:
        rid = self._parse_handle(handle)
        row = self.conn.execute("SELECT raw FROM records WHERE id = ?", (rid,)).fetchone()
        if row is None:
            raise KeyError(f"句柄不存在: {handle}")
        raw = row["raw"]
        return raw if len(raw) <= max_chars else raw[:max_chars] + "..."

    def _parse_handle(self, handle: str) -> int:
        if not handle.startswith("ctx_get:"):
            raise ValueError(f"非法句柄格式: {handle}")
        return int(handle.split(":", 1)[1])

    def select_lines(self, handle: str, pattern: str, max_lines: int = 8) -> List[str]:
        """Code Mode 风格的确定性筛选：只把命中行送回上下文。"""
        rid = self._parse_handle(handle)
        row = self.conn.execute("SELECT raw FROM records WHERE id = ?", (rid,)).fetchone()
        if row is None:
            raise KeyError(f"句柄不存在: {handle}")
        regex = re.compile(pattern, re.IGNORECASE)
        return [line for line in row["raw"].splitlines() if regex.search(line)][:max_lines]

    def extract_field(self, handle: str, key: str) -> Any:
        """从卸载的 JSON 输出中只提取单个字段。"""
        rid = self._parse_handle(handle)
        row = self.conn.execute("SELECT raw FROM records WHERE id = ?", (rid,)).fetchone()
        if row is None:
            raise KeyError(f"句柄不存在: {handle}")
        try:
            obj = json.loads(row["raw"])
        except json.JSONDecodeError as exc:
            raise ValueError("卸载内容不是合法 JSON") from exc
        if isinstance(obj, dict) and key in obj:
            return obj[key]
        raise KeyError(f"字段不存在: {key}")

    def resume(self, handles: List[str]) -> Tuple[str, int]:
        """生成 ≤state_budget_bytes 字节的压缩状态块，保留续接指针。"""
        parts = ["# 会话压缩状态块（工具输出已卸载至本地索引）"]
        for handle in handles:
            rid = self._parse_handle(handle)
            row = self.conn.execute("SELECT tool, meta, created FROM records WHERE id = ?", (rid,)).fetchone()
            if row is None:
                continue
            parts.append(f"- {handle} tool={row['tool']} meta={row['meta']}")
        parts.append("恢复方式: search(query) 或 select_lines(handle, pattern)")
        text = "\n".join(parts).encode("utf-8")[: self.config.state_budget_bytes].decode("utf-8", "ignore")
        return text, len(text.encode("utf-8"))

    def stats(self) -> Dict[str, Any]:
        row = self.conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(LENGTH(CAST(raw AS BLOB))), 0) FROM records"
        ).fetchone()
        count, raw_sum = int(row[0]), int(row[1])
        vocab = int(self.conn.execute("SELECT COUNT(*) FROM vocab").fetchone()[0])
        return {
            "records": count,
            "raw_bytes": raw_sum,
            "vocab_terms": vocab,
            "config": {
                "max_inline_bytes": self.config.max_inline_bytes,
                "state_budget_bytes": self.config.state_budget_bytes,
            },
        }


def _sample_log() -> str:
    lines = ["[INFO] 服务启动完成，开始加载检索索引"]
    for i in range(1, 161):
        level = "ERROR" if i in (17, 93, 144) else ("WARN" if i % 13 == 0 else "INFO")
        subject = "连接超时" if level == "ERROR" else ("缓存未命中" if level == "WARN" else "心跳正常")
        lines.append(f"[{level}] 2026-12-29 18:{i % 60:02d} worker-{i % 4} {subject} seq={i:04d} trace=ab{i:04d}cd")
    lines.append("[INFO] 日志导出结束，共 160 条记录")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="工具输出溢出卸载与检索演示")
    parser.add_argument("--db", default=":memory:", help="SQLite 文件路径，默认内存库")
    args = parser.parse_args()
    store = SpillStore(db_path=args.db)
    try:
        demo_with_store(store)
    finally:
        store.close()


def demo_with_store(store: SpillStore) -> None:
    """复用外部 store 运行完整演示，便于测试与持久化。"""
    print("=== 工具输出溢出索引 · 真实运行 ===")
    small = store.ingest("read_file", "# 配置说明\n端口 8080", {"path": "config.md"})
    print("小输出:", json.dumps(small.to_dict(), ensure_ascii=False))
    big = store.ingest("run_tests", _sample_log(), {"command": "pytest -q"})
    print("大输出:", json.dumps(big.to_dict(), ensure_ascii=False))
    print("回传上下文节选:\n" + big.context_text[:300] + "\n...")
    hits = store.search("连接超时 worker-4")
    print("检索命中:")
    for hit in hits:
        print(" ", json.dumps(hit.to_dict(), ensure_ascii=False))
    filtered = store.select_lines(big.handle, r"ERROR.*连接超时", max_lines=3)
    print("Code Mode 行筛选:", filtered)
    state, state_bytes = store.resume([big.handle])
    print(f"压缩状态块 ({state_bytes} bytes):\n{state}")
    payload = json.dumps(
        {"service": "agent-gateway", "items": [{"id": i, "score": i * 2} for i in range(400)]},
        ensure_ascii=False,
    )
    js = store.ingest("http_fetch", payload, {"url": "https://api.local/items"})
    print("JSON 字段提取:", js.handle, "->", store.extract_field(js.handle, "service"))
    print("统计:", json.dumps(store.stats(), ensure_ascii=False))


if __name__ == "__main__":
    main()
