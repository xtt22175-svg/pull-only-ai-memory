# pull-only-ai-memory

A local, pull-only hybrid search engine (SQLite FTS5 + NumPy `float16` vectors) for searching past AI sessions and workspace docs across **Claude Code**, **Codex CLI**, **Antigravity**, and **T3 Code**.

No background daemon, no resident MCP server, and no automatic memory injection into routine turns. It stays out of the way until you explicitly ask to look something up.

[English](./README.md) | [简体中文](./README.zh-CN.md)

## Positioning

Most open-source AI memory tools try to act as a resident "second brain" that extracts facts after every turn and injects them into future prompts. That works for small, stable user preferences, but in daily work it tends to leak stale decisions into unrelated tasks and gradually accumulate contradictory notes.

This project takes a narrower role: **a local search index over your own session history and project docs, invoked only on demand.**

### When this is useful

The deciding factor is not how many AI clients you use, but **how much information lives only in your chat history**:

- **Even with a single client (e.g., Codex or Claude Code)**: If you use an AI agent across office tasks, personal workflows, system setup, research, or miscellaneous chores, most of those sessions never land in `git` or formal docs. Native client history lists and raw `rg` over noisy JSONL transcripts break down once sessions pile up or when you only remember the gist rather than the exact wording.
- **Across multiple clients**: If you switch between Claude Code, Codex, Antigravity, and T3 Code, this aggregates them read-only into one searchable index alongside repository truth docs (`STATE.md`, `AGENTS.md`, `docs/`).
- **Clean active context**: If you want routine coding and problem-solving to stay free of unrequested historical snippets.

### When you probably do not need this

- Almost all of your work lives in one or two code repositories where conclusions are already captured in `git` and repo docs, and you rarely search past chats.
- You want companion-style memory that automatically recalls personal preferences on every turn (for that, bounded curated memory files like Hermes Agent's `MEMORY.md`/`USER.md` or an auto-memory plugin fit better).
- You need an entity knowledge graph (GraphRAG) or a desktop GUI app.

## How It Works

1. **Read-only ingestion & deduplication (`src/sync_corpus.py`)**
   - Reads local transcripts from T3 Code (SQLite `?mode=ro` + `PRAGMA query_only = ON`), Antigravity, Codex CLI, and Claude Code, plus configured workspace docs.
   - Strips tool-output noise into clean Markdown with optional LLM summary cards (`--summarize`).
   - Redacts 6 classes of common secrets (private keys, API tokens, JWTs, HTTP `Authorization`/`Cookie` headers, URL credentials, JSON/CLI/CJK passwords) before writing Markdown or sending text to external APIs.
   - Supports config-driven path exclusions and `isolated: true` project sandboxing.
   - Includes a source health check and a `> 30%` drop circuit breaker to prevent wiping the index if a client database is locked or temporarily unavailable.

2. **Decoupled dual-track index (`src/history_index.py`)**
   - **Full-text track (`SQLite FTS5`)**: Indexes 100% of cleaned passages (no tail truncation on long sessions), with camelCase/identifier tokenization, CJK 2-grams, configurable bilingual synonyms, and exact line ranges (`L<start>-L<end>`).
   - **Vector track (`NumPy float16 .npy`)**: Embeds selected high-signal chunks (summary anchor + head/tail passages) into a single generation-tagged `.npy` file for exact cosine search—no Docker, separate vector database, or native C extensions required.
   - **Atomic publish**: Single-writer lock, atomic SQLite + `.npy` swap, and 1-generation rollback.

3. **3-lane query router**
   - `identifier`: Error codes, filenames, and symbols run locally with zero network calls and exact literal pinning.
   - `current`: Queries asking about current setup or latest baseline prioritize live truth docs (`STATE.md`, `AGENTS.md`) over older chats.
   - `history`: Fuzzy natural-language or cross-lingual recall fuses FTS5 and vector search via document-level RRF (with optional `--rerank`).

## Evaluation & Characteristics

Measured on a real multi-client history corpus (ratios only):

| Metric | Value |
| --- | --- |
| Unique-identifier blind retrieval (Top-1 / Top-6) | `97.7%` / `99.8%` |
| Full-text passage coverage | `100%` |
| Sudden-drop circuit breaker threshold | `> 30%` |
| Automatic context injection during routine work | `0%` |

## Comparison with Other Approaches

| Approach | Typical Pattern | Trade-off vs. This Project |
| --- | --- | --- |
| **Auto-memory MCP / hooks** (e.g., Mem0, memory-mcp) | Background extraction + automatic prompt injection | Convenient for passive preferences; higher risk of stale context pollution, memory drift, and per-turn token overhead. |
| **Layered personal agents** (e.g., Hermes Agent) | Small bounded `MEMORY.md`/`USER.md` + on-demand SQLite FTS5 `session_search` | Same core separation of concerns; scoped to a single agent and keyword-only FTS5 by default. This project adds multi-client aggregation, semantic vectors, and 3-lane routing. |
| **Raw `rg` / native client history** | Direct grep over JSONL or chronological session list | Zero setup; struggles with noisy JSONL payloads, SQLite-backed clients, and fuzzy or cross-lingual queries. |

## Setup

### 1. Install dependencies (Python 3.11+)

```bash
pip install -r requirements.txt
```

### 2. Configure paths and privacy rules

```bash
cp config.example.json config.json
```

Edit `config.json` to match your local client paths, excluded directories, and optional project rules (`config.json` is gitignored).

### 3. Pick an embedding backend

- **Gemini API (`gemini`)**: Set `GEMINI_API_KEY` (best bilingual/semantic quality; uses `gemini-embedding-001` and optional `gemini-3.1-flash-lite` summaries).
- **Local Ollama (`ollama`)**: Pull `qwen3-embedding:0.6b` and build with `--backend ollama`.
- **Keyword-only (`none`)**: No model or network calls; pure SQLite FTS5 BM25 via `--backend none`.

### 4. Sync and build the index

Windows (`pwsh 7`):

```powershell
pwsh -NoProfile -File .\scripts\Update-HistoryIndex.ps1 -Summarize
```

macOS / Linux:

```bash
SUMMARIZE=1 BACKEND=gemini ./scripts/update_index.sh
```

Omit `-Summarize` / `SUMMARIZE=1` to skip LLM summary cards.

### 5. Search

```bash
# Default 3-lane hybrid search
python3 src/history_index.py search "how did we fix the proxy DNS leak" --top-k 6

# Local zero-network identifier lookup
python3 src/history_index.py search "Optimize-SqliteOffline" --mode bm25 --lane identifier

# JSON output for scripts or agents
python3 src/history_index.py search "database migration decision" --json
```

### 6. Optional: wire the pull-only Skill

Copy `skill/history-recall/` into your client's skills directory (for example `~/.claude/skills/`, `~/.codex/skills/`, or `~/.gemini/config/skills/`) and replace `<REPO>` with your local path.

## Privacy Notes

- `config.json`, `data/`, `corpus/`, `index/`, and `cloud-export/` are gitignored by default—do not commit them.
- Secret redaction is designed as an **outbound boundary** before text reaches external embedding/summary APIs or active LLM context; raw client databases on your disk remain untouched and read-only.
- Run `python3 -B -m unittest discover -s tests -v` to verify redaction, isolation, routing, and circuit breakers locally.

## License

[MIT](./LICENSE)
