# Pull-Only Local AI Memory（v3）

> **别再让「自动记忆插件」往你的开发上下文里倒垃圾了。**
>
> **0 常驻进程 · 0 日常 Token 税 · 0 上下文污染。**
> 平时完全隐身；你喊一声，2 秒跨四端捞出三个月前踩过的坑，精确到行号。

[English](./README.md) | [简体中文](./README.zh-CN.md)

---

## 为什么做这套方案？

重度多端 AI 开发者几乎都会被两件事折磨：

1. **多端割裂，记忆碎成渣**：周一在 **Claude Code** 调脚本，周三在 **Codex** 修 Bug，周五在 **Antigravity / T3 Code** 配环境。两周后同样的问题再来一次，你隐约记得“修过”，却想不起在哪个客户端、哪个会话里，翻半小时不如重踩一遍坑。
2. **自动记忆插件反过来污染主线任务**：常驻 MCP 或生命周期 Hook 每轮偷偷塞进半相关的旧记忆，不仅烧上下文预算，还经常把早已废弃的旧方案带回现场，把模型直接带偏。

**Pull-Only Local AI Memory** 反其道而行之：
- **90% 日常写代码、调优、排障时：存在感为 0、上下文税为 0**。
- 只有你明确说一句 *“查下上次怎么配的 / 翻下历史踩坑记录”*，Agent 才按一个不到 60 行的全局 Skill 显式调 CLI 检索。

---

## 核心特性

- **四端只读统一收口**：原生聚合 **T3 Code**（SQLite `?mode=ro`）、**Antigravity**、**Codex CLI**、**Claude Code** 的本地会话并自动跨端去重，同时纳入各仓库的 `STATE.md / AGENTS.md / docs/` 真源文档。
- **拒绝重型向量库，用「SQLite + 15 MB 向量」打穿精度**：
  - **全文轨（`SQLite FTS5`）**：100% 段落全覆盖（超长会话结尾结论绝不截断），支持驼峰拆分、复合标识符、CJK 二元分词与可配置中英同义词，保留精确行号 `L<start>-L<end>`。
  - **语义轨（`NumPy float16`）**：精选高信号分块（语义卡片锚点 + 头尾保底段落）存为单个带代号 `.npy` 文件（近千篇会话仅 ~15 MB），毫秒级精确余弦检索——零 Docker、零 Qdrant/Chroma、零 GPU/Vulkan 崩溃坑。
- **三车道智能路由**：
  - `identifier` 车道：报错码、脚本名、函数符号 → **0 联网纯本地精确置顶**，自动过滤纯扩展名误报。
  - `current` 车道：问“现在怎么配 / 最新基线” → **真源快车道**让最新 `STATE.md / AGENTS.md` 压过过时聊天记录。
  - `history` 车道：模糊中文口语或跨语言回溯 → BM25 + 768d 语义文档级 Top-1 保护 RRF 融合（支持按需 `--rerank`）。
- **隐私与数据安全铁壁**：
  - 落盘与出站前自动执行 **6 类凭据脱敏**（私钥、主流 API Key、JWT、HTTP `Authorization`/`Cookie`、URL 密码、JSON/CLI/中文口令）。
  - 全配置化的敏感目录排除（`private-vault` 等）与隔离项目标签（`isolated: true` 默认不混入全局检索与云端导出）。
  - 源健康校验 + **源跌超 30% 防误删熔断** + 单写锁 + 原子切换与 1 代回滚。
- **极低成本（或纯本地 $0 运行）**：
  - Google AI Studio Paid Tier（`gemini-embedding-001` + `gemini-3.1-flash-lite` 关闭思考）：~900 篇冷启动约 `$1.5`，1,000 次语义检索约 `$0.006`，日常增量约 `$0.5 / 月`。
  - 原生支持纯本地退化：`--backend ollama`（`qwen3-embedding:0.6b`）或 `--backend none`（纯 FTS5 BM25 零外网）。

---

## 真实实测数据

基于真实多端开发环境实测（`911` 篇文档 / `16,345` 全文段落 / `9,673` 精选向量分块）：

| 指标 | 实测表现 |
| --- | --- |
| 426 道唯一标识符盲测 | **Top-1 `97.7%`** · **Top-6 `99.8%`** |
| 向量矩阵体量（`float16 .npy`） | **14.86 MB** |
| 无变更增量刷新耗时 | **`< 0.5 秒`** |
| 常驻内存 / 日常编码上下文税 | **0 MB / 0 Token** |

---

## 5 分钟快速上手

### 1. 安装依赖（Python 3.11+）
```bash
pip install -r requirements.txt
```

### 2. 生成本机配置
复制模板并按需修改路径、隐私排除规则和项目映射（`config.json` 已在 `.gitignore` 中排除）：
```bash
cp config.example.json config.json
```

### 3. 选择向量后端
- **最高中英语义精度（推荐）**：配置环境变量 `GEMINI_API_KEY`（Google AI Studio Paid Tier）。
- **100% 纯本地语义（Ollama）**：执行 `ollama pull qwen3-embedding:0.6b`，构建时传 `--backend ollama`。
- **100% 零模型纯全文（BM25）**：构建时传 `--backend none`。

### 4. 首次建库 / 日常增量同步
Windows（`pwsh 7`）：
```powershell
pwsh -NoProfile -File .\scripts\Update-HistoryIndex.ps1 -Summarize
```
macOS / Linux：
```bash
SUMMARIZE=1 BACKEND=gemini ./scripts/update_index.sh
```
> 若不需要 LLM 摘要卡片，去掉 `-Summarize` / `SUMMARIZE=1` 即可。

### 5. 按需检索（Pull-Only）
```bash
# 默认三车道混合检索
python3 src/history_index.py search "上次怎么修代理 DNS 泄漏的" --top-k 6

# 0 联网纯本地精确查脚本/报错码
python3 src/history_index.py search "Optimize-SqliteOffline" --mode bm25 --lane identifier

# JSON 输出供 Agent / 脚本消费
python3 src/history_index.py search "数据库迁移决策" --json
```

### 6. 挂载全局 Pull-Only Skill
将 `skill/history-recall/` 复制到你的 AI 客户端 skills 目录（如 `~/.claude/skills/`、`~/.codex/skills/`、`~/.gemini/config/skills/`），把 `<REPO>` 替换为本仓库绝对路径即可。

---

## 适用边界（说大实话）

- **强烈推荐**：同时混用 2~4 个 AI 客户端、有大量跨项目运维/配置/调研避坑记录、且对开发上下文干净度有洁癖的重度用户。
- **没必要折腾**：只固定用 1 个客户端开发 1~2 个代码仓的用户——老老实实把仓库里的 `AGENTS.md` / `STATE.md` 写好，已经能解决 90% 的问题。

---

## 开源协议

[MIT](./LICENSE)
