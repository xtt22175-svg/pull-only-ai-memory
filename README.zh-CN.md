# pull-only-ai-memory

一个本地、按需触发（Pull-Only）的 AI 会话与文档混合搜索引擎，基于 SQLite FTS5 和 NumPy `float16` 向量，支持聚合 **Claude Code**、**Codex CLI**、**Antigravity** 和 **T3 Code** 的本地历史记录。

没有常驻后台进程、没有 MCP 常驻服务，也不会在日常对话里自动往上下文塞旧记忆。平时完全隐身，只有你明确需要翻旧账时再查。

[English](./README.md) | [简体中文](./README.zh-CN.md)

## 定位

目前多数开源 AI 记忆方案在做“常驻自动大脑”——每轮对话结束自动提炼事实，下次对话自动召回并注入提示词。这种做法适合记住少量稳定的个人偏好，但在高频多任务干活时，很容易把过时或无关的历史片段混进当前上下文，时间一长还会出现新旧记忆互相打架。

这个项目的定位更收敛：**它只是一个本地历史与文档搜索引擎，不替你主动注入记忆，只在被明确调用时返回带行号的原始证据。**

### 适合哪些场景

决定需不需要它，核心不是用了几个客户端，而是**你的聊天记录里沉淀了多少不会进 `git` 的信息**：

- **哪怕只用单个客户端（如只用 Codex 或 Claude Code）**：如果你拿 AI 处理办公事务、生活安排、电脑配置、资料调研或各种杂活，这些过程不会写进代码仓，也很少有人手动归档。会话攒多以后，客户端自带的时间列表基本翻不动，直接用 `rg` 搜原始 JSONL 又容易被工具日志噪声刷屏，而且记错词就搜不到。
- **在多个客户端之间切换**：如果平时混用 Claude Code、Codex、Antigravity、T3 Code，可以把四端历史和各项目里的 `STATE.md` / `AGENTS.md` / `docs/` 只读聚合到同一个索引里统一检索。
- **希望日常工作台保持干净**：写代码、排障、办新事时不希望后台静默塞进历史记录，需要查的时候再主动查。

### 哪些场景不太适合

- 绝大多数工作都在一两个代码仓里，结论都已落到 `git` 和项目文档，平时很少回头翻聊天记录。
- 想要“伴侣式主动记忆”，希望每轮对话不用提醒就能自动记住你的固定偏好（这类需求更适合用极小限长的个人画像文件，例如 Hermes Agent 的 `MEMORY.md`/`USER.md`，或者主动记忆插件）。
- 需要实体关系图谱自动推理（GraphRAG），或者需要带图形界面的桌面端软件。

## 工作原理

1. **只读采集与清洗去重（`src/sync_corpus.py`）**
   - 只读读取 T3 Code（SQLite `?mode=ro` + `PRAGMA query_only = ON`）、Antigravity、Codex CLI、Claude Code 的本地历史及配置好的项目文档，不修改原客户端数据。
   - 剥离工具调用日志噪声，导出为干净的 Markdown，可选生成轻量摘要卡片（`--summarize`）。
   - 在写盘和调用外部 API 前，对 6 类常见凭据做脱敏处理（私钥、常见 API Key、JWT、HTTP `Authorization`/`Cookie`、URL 内凭据、JSON/CLI/中文口令）。
   - 支持按配置排除隐私目录，以及对指定项目打 `isolated: true` 标签（默认不混入全局检索）。
   - 内置源健康检查与 `> 30%` 数量骤降熔断机制，防止客户端锁库或目录未挂载时误删已有索引。

2. **全文与向量分离的轻量索引（`src/history_index.py`）**
   - **全文轨（`SQLite FTS5`）**：100% 覆盖清洗后的所有段落（不截断长会话末尾），支持驼峰/复合标识符拆分、CJK 二元分词与可配置中英同义词，结果保留精确行号 `L<start>-L<end>`。
   - **语义轨（`NumPy float16 .npy`）**：对高信号分块（摘要锚点 + 首尾段落）生成向量并存为单个带代号的 `.npy` 文件，直接做精确余弦检索——不依赖 Docker、独立向量数据库或难编译的 C 扩展。
   - **原子发布**：单写锁、SQLite 与 `.npy` 原子切换，并保留 1 代回滚文件。

3. **三路查询分流**
   - `identifier`：报错码、文件名、函数符号等精确标识符，纯本地零联网检索并精确置顶。
   - `current`：询问“当前怎么配 / 最新方案”时，优先命中项目真源文档（`STATE.md`、`AGENTS.md`），避免旧聊天记录盖过现状。
   - `history`：模糊中文描述或跨语言回忆，采用文档级 RRF 融合全文与向量结果（支持按需 `--rerank`）。

## 实测表现

在真实多端历史语料上的评估结果（仅列比例指标）：

| 指标 | 数值 |
| --- | --- |
| 唯一标识符盲测命中率（Top-1 / Top-6） | `97.7%` / `99.8%` |
| 全文段落覆盖率 | `100%` |
| 数据骤降防误删熔断阈值 | `> 30%` |
| 日常非检索场景上下文自动注入占比 | `0%` |

## 与常见方案的对比

| 方案类型 | 常见做法 | 与本项目的分工差异 |
| --- | --- | --- |
| **常驻自动记忆 MCP / Hook**（如 Mem0、memory-mcp） | 后台自动抽事实 + 每轮自动注入上下文 | 适合被动记住个人偏好；高频干活时容易出现旧上下文污染、新旧记忆冲突以及持续的 token 消耗。 |
| **分层个人助理**（如 Hermes Agent） | 严格限长的 `MEMORY.md`/`USER.md` + 按需 SQLite FTS5 `session_search` | 与本项目把“稳定偏好”和“海量历史按需检索”拆开的思路一致；前者侧重单端一体化管家且默认纯 FTS5 关键词检索，本项目补足跨客户端聚合、中英语义向量和三路分流。 |
| **原生历史列表 / 裸 `rg`** | 客户端时间列表或直接 grep 原始 JSONL | 零部署成本；面对大体积 JSONL 噪声、SQLite 存储客户端或只记得模糊意思的查询时效率较低。 |

## 快速开始

### 1. 安装依赖（Python 3.11+）

```bash
pip install -r requirements.txt
```

### 2. 生成本机配置

```bash
cp config.example.json config.json
```

按实际路径编辑 `config.json` 中的客户端目录、排除规则和项目映射（`config.json` 已加入 `.gitignore`）。

### 3. 选择向量后端

- **Gemini API（`gemini`）**：设置环境变量 `GEMINI_API_KEY`（中英语义效果最好，使用 `gemini-embedding-001`，可选 `gemini-3.1-flash-lite` 生成摘要卡）。
- **本地 Ollama（`ollama`）**：拉取 `qwen3-embedding:0.6b`，构建时传入 `--backend ollama`。
- **纯本地关键词（`none`）**：零模型、零联网，通过 `--backend none` 仅使用 SQLite FTS5 BM25。

### 4. 同步并构建索引

Windows（`pwsh 7`）：

```powershell
pwsh -NoProfile -File .\scripts\Update-HistoryIndex.ps1 -Summarize
```

macOS / Linux：

```bash
SUMMARIZE=1 BACKEND=gemini ./scripts/update_index.sh
```

不需要 LLM 摘要卡时，去掉 `-Summarize` / `SUMMARIZE=1` 即可。

### 5. 按需检索

```bash
# 默认三路混合检索
python3 src/history_index.py search "上次怎么修代理 DNS 泄漏的" --top-k 6

# 零联网精确查标识符或报错码
python3 src/history_index.py search "Optimize-SqliteOffline" --mode bm25 --lane identifier

# 输出 JSON 供 Agent 或脚本使用
python3 src/history_index.py search "数据库迁移决策" --json
```

### 6. 可选：接入全局 Pull-Only Skill

将 `skill/history-recall/` 复制到客户端的 skills 目录（如 `~/.claude/skills/`、`~/.codex/skills/`、`~/.gemini/config/skills/`），并将 `<REPO>` 替换为本地仓库路径。

## 隐私说明

- `config.json`、`data/`、`corpus/`、`index/`、`cloud-export/` 均已在 `.gitignore` 中排除，切勿提交到公开仓库。
- 脱敏规则定位为**外发边界保护**（防止凭据进入云端 Embedding/摘要 API 或混入无关的活跃上下文），本机原始客户端数据库保持只读不动。
- 使用前可运行 `python3 -B -m unittest discover -s tests -v` 做脱敏、隔离、路由与熔断自检。

## 开源协议

[MIT](./LICENSE)
