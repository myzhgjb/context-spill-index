# context-spill-index · 工具输出溢出索引

## 1. 项目介绍

编码 Agent 读文件、跑测试、抓接口时，动辄上万字节的工具输出会迅速挤爆上下文窗口。本项目把超出阈值的工具全文卸载到本机 SQLite 倒排索引，只回传一个 `ctx_get:<id>` 句柄、首尾摘要和检索提示；Agent 需要细节时再用 BM25 检索、正则筛选行、提取 JSON 字段或续接状态块按需取回。

## 2. 核心架构

- **SpillConfig / tokenize**：内联阈值、摘要长度与状态块预算；正则 `[a-z0-9]+|[\u4e00-\u9fff]` 中英统一切分，兼容中文单字。
- **SpillStore**：SQLite 三表结构 `records / postings / vocab`，写入时构建词频与文档频率，查询时按 BM25 公式排序。
- **按需取回**：`search` 返回最相关行片段；`select_lines` 提供 Code Mode 式确定性筛选，只把命中行送回上下文；`extract_field` 从卸载的 JSON 中只取单字段。
- **resume / stats**：生成不超过 `state_budget_bytes` 的会话压缩状态块，保留续接句柄；统计记录数、原始字节与词表规模。

## 3. 目录结构

```
context-spill-index/
  src/spill_index.py          # 核心实现（347 行，仅标准库 sqlite3/re/json）
  tests/test_spill_index.py   # 14 项 unittest
  tests/make_screenshots.py   # 微软雅黑中文截图脚本
  screenshots/                # 2 张真实运行截图
  README.md / .gitignore
```

## 4. 运行过程（真实实测）

```bash
python src/spill_index.py
python src/spill_index.py --db .work/context.db
python -m unittest discover -s tests
```

实测输出节选：

```
=== 工具输出溢出索引 · 真实运行 ===
小输出: {"spilled": false, "handle": "", "raw_bytes": 26, "context_bytes": 26, "saved_pct": 0.0, "terms": 0}
大输出: {"spilled": true, "handle": "ctx_get:1", "raw_bytes": 11337, "context_bytes": 459, "saved_pct": 95.95, "terms": 430}
检索命中:
  {"handle": "ctx_get:1", "tool": "run_tests", "score": 2.63, "snippet": "[ERROR] ... 连接超时 seq=0017 trace=ab0017cd\n..."}
Code Mode 行筛选: ['[ERROR] ... 连接超时 seq=0017 ...', '[ERROR] ... 连接超时 seq=0093 ...', '[ERROR] ... 连接超时 seq=0144 ...']
压缩状态块 (184 bytes):
# 会话压缩状态块（工具输出已卸载至本地索引）
- ctx_get:1 tool=run_tests meta={"command": "pytest -q"}
JSON 字段提取: ctx_get:2 -> agent-gateway
统计: {"records": 2, "raw_bytes": 22011, "vocab_terms": 983, ...}
```

测试：`python -m unittest discover -s tests` → Ran 14 tests, OK。

## 5. 截图说明

- `01-demo-output.png`：卸载压缩率、BM25 检索、行筛选、状态块与字段提取的真实输出。
- `02-unittest-result.png`：14 项 unittest 详细结果。

## 6. 与参考项目的差距

参考项目与出处：
- **mksglu/context-mode**（钩子拦截工具输出、SQLite FTS5 双表 + BM25/RRF、Code Mode 与 ≤2KB 压缩状态块）：https://github.com/mksglu/context-mode
- **cocoindex-io/cocomem**（日志即记忆、查询时检索而非写入时摘要）：https://github.com/cocoindex-io/cocomem
- **akitaonrails/ai-memory**（编译成 Markdown wiki、claim-once 交接）：https://github.com/akitaonrails/ai-memory

差距：本项目以独立库形式演示卸载与检索，未实现 Claude Code / Codex 的 PreToolUse/PostToolUse 钩子接入，也没有真正把脚本放进沙箱执行；SQLite 检索使用自维护倒排表与 BM25，未启用 FTS5 的 Porter 词干与 trigram 融合。优势是零外部依赖、压缩率与检索结果可直接断言验证。

## 许可

MIT License.
