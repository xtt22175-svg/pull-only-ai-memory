# Pull-Only Local AI Memory (v3)

> **Stop letting "auto-memory" plugins dump stale context into your active coding sessions.**
>
> **0 resident processes · 0 daily token tax · 0 context pollution.**
> Ask once, and pull exact decisions, root causes, and line numbers across **4 local AI clients** in under 2 seconds.

[English](./README.md) | [简体中文](./README.zh-CN.md)

---

## Why This Exists

Heavy AI-assisted developers run into two painful problems:

1. **Fragmented Multi-Client History**: You debugged something in **Claude Code** on Monday, configured infra in **Codex** on Wednesday, and tuned scripts in **Antigravity** or **T3 Code** on Friday. Two weeks later the same issue returns—you know you solved it, but cannot remember which client or thread holds the answer.
2. **Auto-Memory Pollution**: Resident MCP memory servers and lifecycle hooks inject loosely related past snippets into every coding turn. That burns context tokens and routinely misleads models with obsolete architectures.

**Pull-Only Local AI Memory** flips the model:
- **Invisible during 90% of daily coding** (no daemon, no resident MCP schema tax, no automatic prompt injection).
- **Explicitly summoned via a <60-line Skill** only when you ask to recall past sessions or cross-project decisions.

---

## Key Highlights

- **4-Client Read-Only Aggregation**: Unified ingestion from **T3 Code** (SQLite `?mode=ro`), **Antigravity**, **Codex CLI**, and **Claude Code** JSONL logs, plus your active project truth docs (`STATE.md` / `AGENTS.md` / `docs/`).
- **Decoupled Dual-Track Engine (No Heavy Vector DB)**:
  - **Full-Text Track (`SQLite FTS5`)**: 100% passage coverage (no cutoff on long sessions), camelCase + compound identifier splitting, CJK 2-gram + configurable bilingual synonyms, exact line ranges (`L<start>-L<end>`).
  - **Semantic Track (`NumPy float16`)**: Curated high-signal chunks (`Chunk 0` summary/decisions/artifacts + head & tail body passages) stored as a single generation-tagged `.npy` (~15 MB per ~1,000 sessions). Exact cosine search runs in milliseconds—no Docker, Qdrant, Chroma, or GPU driver headaches.
- **3-Lane Intent Router**:
  - `identifier`: Error codes, filenames, symbols → **0 network calls**, exact literal pinning, drops extension-only false positives.
  - `current`: *"how is X currently configured?"* → dedicated `truth-doc` fast lane ensures `STATE.md` / `AGENTS.md` always outrank outdated chats.
  - `history`: Fuzzy natural-language or cross-lingual recall → Top-1-protected RRF across FTS5 + 768d vectors (plus optional `--rerank`).
- **Privacy & Safety First**:
  - 6-class secret redaction (private keys, API keys, JWTs, HTTP `Authorization`/`Cookie`, URL credentials, JSON/CLI/CJK passwords) **before** writing Markdown or calling any API.
  - Config-driven directory exclusion (`private-vault`, etc.) and `isolated: true` project sandboxing.
  - Source health check + `>30%` sudden-drop circuit breaker blocks accidental pruning when a client DB is busy or unmounted.
  - Atomic SQLite + `.npy` publish with single-writer lock and 1-generation rollback.
- **Ultra-Low Cost (or $0 Pure Local)**:
  - With Google AI Studio Paid Tier (`gemini-embedding-001` + `gemini-3.1-flash-lite` with `thinkingBudget: 0`): ~$1.5 one-time cold start for ~900 sessions, ~$0.006 per 1,000 queries, ~$0.5/month incremental.
  - Fully offline options built in: `--backend ollama` (`qwen3-embedding:0.6b`) or `--backend none` (pure FTS5 BM25).

---

## Verified Benchmarks

Measured on a real multi-client workspace (~911 docs / 16,345 full-text passages / 9,673 vector chunks):

| Metric | Result |
| --- | --- |
| 426 unique-identifier blind retrieval test | **Top-1 `97.7%`** · **Top-6 `99.8%`** |
| Vector matrix footprint (`float16 .npy`) | **14.86 MB** |
| No-op incremental rebuild time | **`< 0.5s`** |
| Resident memory / routine coding context tax | **0 MB / 0 tokens** |

---

## Quick Start (5 Minutes)

### 1. Install Dependencies
Python 3.11+ required:
```bash
pip install -r requirements.txt
```

### 2. Create Your Local Config
Copy the template and edit your paths, privacy exclusions, and optional project rules (`config.json` is gitignored):
```bash
cp config.example.json config.json
```

### 3. Choose Your Embedding Backend
- **Best accuracy (Gemini Paid Tier)**: Set `GEMINI_API_KEY` in your environment.
- **100% local vectors (Ollama)**: Run `ollama pull qwen3-embedding:0.6b` and pass `--backend ollama`.
- **100% local zero-model (BM25 only)**: Pass `--backend none`.

### 4. Sync & Build the Index
Windows (`pwsh 7`):
```powershell
pwsh -NoProfile -File .\scripts\Update-HistoryIndex.ps1 -Summarize
```
macOS / Linux:
```bash
SUMMARIZE=1 BACKEND=gemini ./scripts/update_index.sh
```
*(Omit `-Summarize` / `SUMMARIZE=1` for fast local-only sync without LLM summary cards.)*

### 5. Search (Pull-Only)
```bash
# Default 3-lane hybrid search
python3 src/history_index.py search "how did we fix the proxy DNS leak" --top-k 6

# Zero-network exact identifier lookup
python3 src/history_index.py search "Optimize-SqliteOffline" --mode bm25 --lane identifier

# JSON output for agents/scripts
python3 src/history_index.py search "database migration decision" --json
```

### 6. Wire the Pull-Only Skill into Your AI Clients
Copy `skill/history-recall/` into your client's skills folder (e.g., `~/.claude/skills/`, `~/.codex/skills/`, or `~/.gemini/config/skills/`) and replace `<REPO>` with your local path.

---

## Comparison

| Dimension | Auto-Memory / Resident MCP | Heavy Local Vector DB RAG | **Pull-Only Local AI Memory** |
| --- | :---: | :---: | :---: |
| Routine coding context pollution | Frequent | Depends on hooks | **Strictly 0** |
| Multi-client aggregation (4 clients) | Single vendor | DIY ETL | **Built-in + dedup** |
| Exact error codes vs. fuzzy Chinese/English | Weak on one side | Fragile CJK tokenization | **3-lane router (97.7% Top-1)** |
| Stale chat vs. current `STATE.md` | Often regresses | Similarity-only | **Truth-doc fast lane** |
| Ops & footprint | Vendor lock-in | Docker / GPU / RAM heavy | **2 Python scripts, ~15 MB vectors** |

---

## Privacy Notice Before Publishing Your Own Fork

- Never commit `config.json`, `data/`, `corpus/`, `index/`, or `cloud-export/` (all pre-listed in `.gitignore`).
- Run `pytest` or `python3 tests/test_template_smoke.py` to verify redaction, isolation, and circuit breakers before use.

## License

[MIT](./LICENSE)
