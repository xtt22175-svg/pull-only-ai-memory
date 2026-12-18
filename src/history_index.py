#!/usr/bin/env python3
"""
history_index.py (v3)
Decoupled local full-text (SQLite FTS5) + curated vector (NumPy float16) hybrid search engine
for Pull-Only AI session memory and project truth documents.

Architecture:
1. Decoupled Full-Text vs. Vector Storage:
   - `passages` + `passages_fts`: 100% full-text coverage (no 18-chunk cutoff, respects
     headings/turns/code fences, preserves exact `L<start>-L<end>` line numbers).
   - `vec_chunks` + `vectors_<gen>.npy`: Curated high-signal chunks (Chunk 0 anchor +
     head/tail body passages) with cross-generation hash reuse & atomic publish.
2. 3-Lane Intent Router:
   - `identifier` lane: 0 network calls, literal exact-match pinning, drops extension-only noise.
   - `current` lane: dedicated truth-doc fast lane (`STATE.md` / `AGENTS.md`) beats stale chats.
   - `history` lane: Top-1-protected RRF across FTS5 + 768d cosine similarity + optional `--rerank`.
3. Privacy, Isolation & Safety:
   - Config-driven exclusion patterns and `isolated` project tagging.
   - Single-writer `.build.lock`; `--backend none` writes `history_index_fts.sqlite` without
     ever overwriting or deleting existing `.npy` vector matrices; keeps 1 rollback generation.
   - Optional `<2MB` sanitized personal cards JSON export (`personal_cards_index.json`).
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from config_loader import expand_path, get_env_secret, load_config  # noqa: E402

INDEX_SCHEMA_VERSION = "3"
TOKENIZER_VERSION = "v3.1"

NON_TRUTH_FILENAME_CUES = (
    "roadmap",
    "improvement_plan",
    "session-log",
    "session_log",
    "incident_log",
    "changelog",
    "archive",
    "draft",
    "backup",
)

COMMON_EXTENSIONS = {
    "py", "ps1", "psm1", "md", "txt", "json", "jsonl", "yaml", "yml", "toml",
    "js", "mjs", "cjs", "ts", "tsx", "jsx", "go", "rs", "sh", "bash", "cmd",
    "bat", "vbs", "exe", "dll", "sql", "sqlite", "db", "html", "css", "xml",
    "ini", "cfg", "conf", "log", "env", "lock",
}

CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:+-]{0,79}")
CAMEL_SPLIT_RE = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\d|\b)|\d+")
FRONTMATTER_RE = re.compile(r"^---\r?\n([\s\S]*?)\r?\n---\r?\n?", re.MULTILINE)
SEMANTIC_CARD_RE = re.compile(r"##\s+语义摘要卡片[\s\S]*?(?=\n##\s+对话记录|\Z)")

IDENTIFIER_LIKE_RE = re.compile(
    r"(?:[A-Za-z0-9_.-]+\.(?:py|ps1|md|sh|js|mjs|cjs|ts|tsx|go|rs|json|yaml|yml|toml|sql|sqlite|cmd|bat|exe)\b"
    r"|\b[A-Za-z][A-Za-z0-9]*_[A-Za-z0-9_]+\b"
    r"|\b[a-z]+(?:[A-Z][a-z0-9]+)+\b"
    r"|\b(?:[A-Z][a-z0-9]+){2,}\b"
    r"|\b[A-Za-z]{2,20}\.[A-Za-z]{2,25}\b"
    r"|(?:^|\s)--[A-Za-z0-9][A-Za-z0-9-]+\b)"
)

# ---- Unified Hardened Secret Redaction Patterns ----
REDACT_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (re.compile(r"\bAIza[0-9A-Za-z\-_]{30,}\b"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"\bAQ\.[A-Za-z0-9\-_]{30,}\b"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"\bsk-(?:proj-|ant-|live-|test-|or-)?[0-9A-Za-z\-_]{16,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bgh[pousr]_[0-9A-Za-z]{25,}\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\bgithub_pat_[0-9A-Za-z_]{30,}\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}\b"), "[REDACTED_JWT]"),
    (re.compile(r"(?i)(Authorization\s*:\s*(?:Basic|Bearer|Digest|Token)\s+)([^\s'\"`,;]{6,})"), r"\1[REDACTED_AUTH]"),
    (re.compile(r"(?i)(Bearer\s+)([A-Za-z0-9\-._~+/]{16,}=*)"), r"\1[REDACTED_TOKEN]"),
    (re.compile(r"(?im)^(\s*(?:Set-)?Cookie\s*:\s*)([^\r\n]+)$"), r"\1[REDACTED_COOKIE]"),
    (re.compile(r"(?i)((?:Set-)?Cookie\s*:\s*)([A-Za-z0-9_.%-]+=[^\s'\"`;]{4,})"), r"\1[REDACTED_COOKIE]"),
    (re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]{1,64}:)([^/\s@]{3,128})(@)"), r"\1[REDACTED]\3"),
    (
        re.compile(
            r'(?i)("(?:[a-z0-9_-]*?(?:api[_-]?key|secret(?:[_-]?key)?|token|password|passwd|pwd|client[_-]?secret|cookie))"\s*:\s*")([^"\r\n]{4,})(")'
        ),
        r"\1[REDACTED]\3",
    ),
    (
        re.compile(
            r"(?i)((?:--password|--passwd|--api-key|--apikey|--[a-z0-9-]*token|--secret)(?:\s+|=)['\"]?)([^\s'\"`]{4,})"
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"(?i)(\b(?:[a-z0-9_]*?(?:api[_-]?key|apikey|secret(?:[_-]?key)?|token|password|passwd|pwd))\s*[:=]\s*['\"]?)([^\s'\"`,;]{6,})"
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"((?:密码|口令|密钥|私钥|访问令牌|授权码|管理员Key)\s*[：:=]\s*['\"]?)([^\s'\"`，,；;]{4,})"
        ),
        r"\1[REDACTED]",
    ),
]


class RuntimeContext:
    """Resolved runtime settings derived strictly from config JSON + CLI flags."""

    def __init__(self, cfg: dict[str, Any], base_dir: Path) -> None:
        self.cfg = cfg
        self.base_dir = base_dir
        paths = cfg.get("paths") or {}
        self.corpus_dir = expand_path(paths.get("corpus_dir", "./data/corpus"), base_dir)
        self.index_dir = expand_path(paths.get("index_dir", "./data/index"), base_dir)
        self.cloud_export_dir = expand_path(paths.get("cloud_export_dir", "./data/cloud-export"), base_dir)
        raw_proot = str(paths.get("projects_root") or "").strip()
        self.projects_root = expand_path(raw_proot, base_dir) if raw_proot else None

        priv = cfg.get("privacy") or {}
        self.exclude_substrings = [
            str(x).lower()
            for x in (priv.get("exclude_patterns") or []) + (priv.get("extra_doc_exclude_substrings") or [])
            if str(x).strip()
        ]

        td = cfg.get("truth_docs") or {}
        self.truth_docs_enabled = bool(td.get("enabled", True))
        self.extra_truth_docs = [expand_path(p, base_dir) for p in (td.get("extra_paths") or []) if str(p).strip()]
        self.explicit_truth_rel = {str(p).replace("\\", "/") for p in (td.get("explicit_rel_paths") or []) if str(p).strip()}
        self.truth_filenames = {str(x).lower() for x in (td.get("truth_filenames") or ["state.md", "agents.md"]) if str(x).strip()}

        projs = cfg.get("projects") or {}
        self.project_rules: list[tuple[str, str, bool, tuple[str, ...]]] = []
        for item in projs.get("rules") or []:
            pid = str(item.get("id") or "").strip()
            dname = str(item.get("name") or pid).strip()
            iso = bool(item.get("isolated", False))
            toks = tuple(str(t).strip().lower() for t in (item.get("match_tokens") or []) if str(t).strip())
            if pid and toks:
                self.project_rules.append((pid, dname, iso, toks))
        self.category_aliases: dict[str, list[str]] = {
            str(k).lower(): [str(v) for v in vals]
            for k, vals in (projs.get("category_aliases") or {}).items()
            if isinstance(vals, list)
        }

        scfg = cfg.get("search") or {}
        self.bilingual_synonyms: dict[str, tuple[str, ...]] = {
            str(k).lower(): tuple(str(x).lower() for x in v if str(x).strip())
            for k, v in (scfg.get("bilingual_synonyms") or {}).items()
            if isinstance(v, list)
        }
        cues = [re.escape(str(x)) for x in (scfg.get("current_state_cues") or []) if str(x).strip()]
        self.current_state_re = re.compile("|".join(cues), re.IGNORECASE) if cues else None

        mcfg = cfg.get("models") or {}
        self.gemini_embed_model = str(mcfg.get("gemini_embed_model") or "gemini-embedding-001")
        self.gemini_embed_dim = int(mcfg.get("gemini_embed_dim") or 768)
        self.gemini_rerank_model = str(mcfg.get("gemini_rerank_model") or "gemini-3.1-flash-lite")
        self.ollama_embed_model = str(mcfg.get("ollama_embed_model") or "qwen3-embedding:0.6b")
        self.ollama_url = str(mcfg.get("ollama_url") or "http://127.0.0.1:11434/api/embed")


def redact_text(text: str) -> str:
    if not text:
        return ""
    out = text
    for pat, repl in REDACT_PATTERNS:
        out = pat.sub(repl, out)
    return out


def is_path_excluded(path: Path, ctx: RuntimeContext) -> bool:
    candidates = [str(path), urllib.parse.unquote(str(path))]
    try:
        candidates.append(os.path.realpath(str(path)))
    except OSError:
        pass
    hay = " ".join(candidates).lower()
    return any(ex in hay for ex in ctx.exclude_substrings)


def resolve_project_meta(raw_project: str, path_or_ws: str, title: str, ctx: RuntimeContext) -> tuple[str, str, bool]:
    p_low = (raw_project or "").lower().strip()
    w_low = urllib.parse.unquote(path_or_ws or "").lower().replace("\\", "/")
    t_low = (title or "").lower()

    primary_hay = f"{p_low} {w_low}"
    for pid, dname, iso, toks in ctx.project_rules:
        if any(tok in primary_hay for tok in toks):
            return pid, dname, iso

    for pid, dname, iso, toks in ctx.project_rules:
        if iso and any(tok in t_low for tok in toks):
            return pid, dname, True

    if p_low in ("", "no project", "general", "codex", "antigravity", "claudecode"):
        return "general", raw_project or "General", False

    slug = re.sub(r"[^a-z0-9_-]+", "-", p_low).strip("-")[:48] or "general"
    return slug, raw_project or "General", False


def resolve_project_filter(project_arg: str, ctx: RuntimeContext) -> tuple[list[str], str, bool]:
    q = (project_arg or "").strip().lower()
    if not q:
        return [], "", False

    if q in ctx.category_aliases:
        return list(ctx.category_aliases[q]), q, False

    matched_pids: list[str] = []
    targets_isolated = False
    for pid, dname, iso, toks in ctx.project_rules:
        if q == pid.lower() or q in dname.lower() or any(q in tok or tok in q for tok in toks):
            matched_pids.append(pid)
            if iso:
                targets_isolated = True

    return matched_pids, q, targets_isolated


def escape_sql_like(raw: str) -> str:
    return raw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _sqlite_ro_uri(db_path: Path) -> str:
    p = str(db_path.resolve()).replace("\\", "/")
    if not p.startswith("/"):
        p = "/" + p
    return f"file:{p}?mode=ro"


# ---- Tokenization (CamelCase + Compound Identifiers + CJK 2-grams) ----
def extract_ascii_tokens(text: str, include_extensions: bool = True) -> list[str]:
    tokens: list[str] = []
    for m in ASCII_TOKEN_RE.finditer(text):
        orig = m.group(0).strip("._/:+-")
        if not orig:
            continue
        low = orig.lower()
        norm = re.sub(r"[^a-z0-9]+", "_", low).strip("_")
        if norm:
            tokens.append(norm)

        raw_parts = [p for p in re.split(r"[^A-Za-z0-9]+", orig) if p]
        if len(raw_parts) > 1:
            for p in raw_parts:
                pl = p.lower()
                if len(pl) >= 2 and (include_extensions or pl not in COMMON_EXTENSIONS):
                    tokens.append(pl)

        for part in raw_parts:
            camel_subs = [s.lower() for s in CAMEL_SPLIT_RE.findall(part) if len(s) >= 2]
            if len(camel_subs) > 1:
                tokens.extend(camel_subs)
    return tokens


def extract_cjk_tokens(text: str) -> list[str]:
    tokens: list[str] = []
    for m in CJK_RUN_RE.finditer(text):
        run = m.group(0)
        if len(run) == 1:
            tokens.append(run)
        else:
            for i in range(len(run) - 1):
                tokens.append(run[i : i + 2])
    return tokens


def to_fts_tokens(text: str, synonyms: dict[str, tuple[str, ...]]) -> str:
    if not text:
        return ""
    ascii_toks = extract_ascii_tokens(text, include_extensions=True)
    cjk_toks = extract_cjk_tokens(text)
    extra: list[str] = []
    low = text.lower()
    for k, syns in synonyms.items():
        if k in low:
            for syn in syns:
                extra.extend(extract_ascii_tokens(syn) if syn.isascii() else extract_cjk_tokens(syn))
    return " ".join(ascii_toks + cjk_toks + extra)


def parse_frontmatter(raw: str) -> tuple[dict[str, Any], str, int]:
    """Return (meta_dict, body_after_frontmatter, body_start_line_1based)."""
    m = FRONTMATTER_RE.match(raw)
    if not m:
        return {}, raw, 1
    fm_text = m.group(1)
    prefix_lines = raw[: m.end()].count("\n")
    body = raw[m.end() :]
    meta: dict[str, Any] = {}
    for line in fm_text.splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        k = k.strip()
        v = v.strip()
        if not k:
            continue
        if (v.startswith('"') and v.endswith('"')) or (v.startswith("[") and v.endswith("]")):
            try:
                meta[k] = json.loads(v)
            except Exception:
                meta[k] = v.strip('"')
        elif v in ("true", "false"):
            meta[k] = v == "true"
        else:
            meta[k] = v
    return meta, body, prefix_lines + 1


def extract_card_lists_from_body(body: str) -> tuple[list[str], list[str]]:
    m = SEMANTIC_CARD_RE.search(body)
    if not m:
        return [], []
    card_txt = m.group(0)
    decisions: list[str] = []
    artifacts: list[str] = []
    in_dec = False
    for line in card_txt.splitlines():
        s = line.strip()
        if s.startswith("- **关键决策与避坑**"):
            in_dec = True
            continue
        if s.startswith("- **关联资产**："):
            in_dec = False
            rest = s.split("：", 1)[1].strip()
            if rest:
                artifacts = [x.strip() for x in rest.split(",") if x.strip()]
            continue
        if s.startswith("- **"):
            in_dec = False
            continue
        if in_dec and s.startswith("- "):
            decisions.append(s[2:].strip())
    return decisions, artifacts


# ---- Structure-Aware Full-Text Passage Splitting + Curated Vector Selection ----
def split_into_passages_and_vec_chunks(
    title: str,
    project: str,
    project_id: str,
    summary: str,
    decisions: list[str],
    artifacts: list[str],
    keywords: list[str],
    body: str,
    body_start_line: int,
) -> tuple[list[dict[str, Any]], list[tuple[int, str]]]:
    header_lines = [f"Title: {title}", f"Project: {project} ({project_id})"]
    if summary:
        header_lines.append(f"Summary: {summary}")
    if decisions:
        header_lines.append("Decisions: " + "; ".join(decisions))
    if artifacts:
        header_lines.append("Artifacts: " + ", ".join(artifacts))
    if keywords:
        header_lines.append("Keywords: " + ", ".join(keywords))

    lines = body.splitlines()
    idx = 0
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    if idx < len(lines) and lines[idx].startswith("# "):
        idx += 1
        while idx < len(lines) and not lines[idx].strip():
            idx += 1

    if idx < len(lines) and lines[idx].strip().startswith("## 语义摘要卡片"):
        idx += 1
        while idx < len(lines) and not lines[idx].strip().startswith("## 对话记录"):
            idx += 1
        if idx < len(lines) and lines[idx].strip().startswith("## 对话记录"):
            idx += 1

    raw_blocks: list[tuple[int, int, str]] = []
    in_fence = False
    cur_start = body_start_line + idx
    cur_lines: list[str] = []

    def _flush_block(end_ln: int) -> None:
        nonlocal cur_lines
        if not cur_lines:
            return
        txt = "\n".join(cur_lines).strip()
        if txt:
            raw_blocks.append((cur_start, max(cur_start, end_ln), txt))
        cur_lines = []

    for rel_i in range(idx, len(lines)):
        ln_no = body_start_line + rel_i
        line = lines[rel_i]
        stripped = line.strip()

        if stripped.startswith("```"):
            in_fence = not in_fence

        is_boundary = (not in_fence) and (
            stripped.startswith("### User")
            or stripped.startswith("### Assistant")
            or stripped.startswith("## ")
            or stripped.startswith("### ")
        )

        if is_boundary and cur_lines and sum(len(x) for x in cur_lines) >= 240:
            _flush_block(ln_no - 1)
            cur_start = ln_no

        cur_lines.append(line)

        cur_chars = sum(len(x) + 1 for x in cur_lines)
        if (not in_fence and cur_chars >= 1200) or (in_fence and cur_chars >= 2600):
            _flush_block(ln_no)
            cur_start = ln_no + 1

    _flush_block(body_start_line + len(lines) - 1)

    intro_preview = raw_blocks[0][2][:420].strip() if raw_blocks else ""
    anchor_text = ("\n".join(header_lines) + (f"\n\n{intro_preview}" if intro_preview else ""))[:1800]

    passages: list[dict[str, Any]] = [
        {
            "passage_idx": 0,
            "start_line": 1,
            "end_line": max(1, body_start_line),
            "text": anchor_text,
        }
    ]

    for p_idx, (s_ln, e_ln, blk_txt) in enumerate(raw_blocks, start=1):
        passages.append(
            {
                "passage_idx": p_idx,
                "start_line": s_ln,
                "end_line": e_ln,
                "text": f"[{title} | {project}]\n{blk_txt}",
            }
        )

    vec_selections: list[tuple[int, str]] = [(0, anchor_text)]
    body_passages = passages[1:]
    if len(body_passages) <= 17:
        chosen = body_passages
    else:
        chosen = body_passages[:11] + body_passages[-6:]
    for bp in chosen:
        vec_selections.append((bp["passage_idx"], bp["text"]))

    return passages, vec_selections


# ---- Document Discovery (Truth-Doc Whitelist vs. Secondary Project Docs) ----
def classify_repo_doc(md_path: Path, ctx: RuntimeContext, skip_roots: list[Path]) -> str | None:
    if is_path_excluded(md_path, ctx) or not md_path.is_file():
        return None
    try:
        if md_path.stat().st_size > 350_000:
            return None
    except OSError:
        return None

    resolved = md_path.resolve()
    for sr in skip_roots:
        try:
            if resolved.is_relative_to(sr):
                return None
        except OSError:
            pass

    for extra in ctx.extra_truth_docs:
        try:
            if resolved == extra.resolve():
                return "truth-doc"
        except OSError:
            pass

    if ctx.projects_root is None:
        return None

    try:
        rel = resolved.relative_to(ctx.projects_root.resolve()).as_posix()
    except ValueError:
        return None

    if rel in ctx.explicit_truth_rel:
        return "truth-doc"

    fname_low = resolved.name.lower()
    if fname_low in ctx.truth_filenames:
        return "truth-doc"

    if any(cue in fname_low for cue in NON_TRUTH_FILENAME_CUES):
        return "project-doc"

    return "project-doc"


def discover_repo_docs(ctx: RuntimeContext, corpus_dir: Path, index_dir: Path, cloud_dir: Path) -> list[tuple[Path, str]]:
    if not ctx.truth_docs_enabled:
        return []

    skip_roots = [p.resolve() for p in (corpus_dir, index_dir, cloud_dir)]
    found: dict[Path, str] = {}

    if ctx.projects_root and ctx.projects_root.exists():
        proot = ctx.projects_root
        patterns = [
            str(proot / "*.md"),
            str(proot / "*" / "*.md"),
            str(proot / "*" / "docs" / "**" / "*.md"),
            str(proot / "*" / "*" / "*.md"),
            str(proot / "*" / "*" / "docs" / "**" / "*.md"),
        ]
        for pat in patterns:
            for fp in glob.glob(pat, recursive=True):
                p = Path(fp)
                if p.name.upper() == "AI_SESSIONS.MD":
                    continue
                role = classify_repo_doc(p, ctx, skip_roots)
                if role:
                    found[p.resolve()] = role

    for extra in ctx.extra_truth_docs:
        role = classify_repo_doc(extra, ctx, skip_roots)
        if role:
            found[extra.resolve()] = role

    return sorted(found.items(), key=lambda x: str(x[0]))


# ---- Embedding & Optional Reranking ----
def l2_normalize(arr: Any) -> Any:
    import numpy as np

    norms = np.linalg.norm(arr, axis=-1, keepdims=True)
    norms = np.where(norms == 0, 1.0, norms)
    return arr / norms


def embed_batch_gemini(
    client: Any,
    api_key: str,
    items: list[tuple[str, str]],
    model: str,
    dim: int,
    task_type: str = "RETRIEVAL_DOCUMENT",
) -> Any:
    import httpx
    import numpy as np

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:batchEmbedContents"
    requests_body = []
    for title, text in items:
        safe_title = redact_text(title)[:120]
        safe_text = redact_text(text)[:6000]
        req: dict[str, Any] = {
            "model": f"models/{model}",
            "content": {"parts": [{"text": safe_text}]},
            "taskType": task_type,
            "outputDimensionality": dim,
        }
        if task_type == "RETRIEVAL_DOCUMENT" and safe_title:
            req["title"] = safe_title
        requests_body.append(req)

    for attempt in range(6):
        try:
            r = client.post(
                url,
                headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                json={"requests": requests_body},
                timeout=60.0,
            )
            if r.status_code == 200:
                embs = [e["values"] for e in r.json()["embeddings"]]
                arr = np.asarray(embs, dtype=np.float32)
                return l2_normalize(arr).astype(np.float16)
            if r.status_code in (429, 500, 502, 503, 504):
                retry_after = r.headers.get("retry-after")
                wait_s = float(retry_after) if (retry_after and retry_after.isdigit()) else min(45.0, 4.0 * (2 ** attempt))
                print(f"  [RETRY] HTTP {r.status_code}, sleeping {wait_s:.1f}s (attempt {attempt + 1}/6)...", file=sys.stderr)
                time.sleep(wait_s)
                continue
            raise RuntimeError(f"Gemini embed HTTP {r.status_code}: {r.text[:240]}")
        except httpx.HTTPError as e:
            if attempt == 5:
                raise
            wait_s = min(30.0, 3.0 * (attempt + 1))
            print(f"  [RETRY] {type(e).__name__}, sleeping {wait_s:.1f}s...", file=sys.stderr)
            time.sleep(wait_s)
    raise RuntimeError("Gemini batchEmbedContents failed after retries")


def embed_query_gemini(api_key: str, query: str, model: str, dim: int) -> Any:
    import httpx
    import numpy as np

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:embedContent"
    r = httpx.post(
        url,
        headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
        json={
            "content": {"parts": [{"text": redact_text(query)}]},
            "taskType": "RETRIEVAL_QUERY",
            "outputDimensionality": dim,
        },
        timeout=15.0,
    )
    if r.status_code != 200:
        raise RuntimeError(f"Gemini query embed HTTP {r.status_code}: {r.text[:200]}")
    vec = np.asarray(r.json()["embedding"]["values"], dtype=np.float32)
    return l2_normalize(vec)


def embed_batch_ollama(client: Any, items: list[tuple[str, str]], model: str, ollama_url: str) -> Any:
    import numpy as np

    texts = [redact_text(f"{t}\n{txt}"[:4000] if t else txt[:4000]) for t, txt in items]
    r = client.post(ollama_url, json={"model": model, "input": texts}, timeout=120.0)
    if r.status_code != 200:
        raise RuntimeError(f"Ollama embed HTTP {r.status_code}: {r.text[:200]}")
    arr = np.asarray(r.json()["embeddings"], dtype=np.float32)
    return l2_normalize(arr).astype(np.float16)


def embed_query_ollama(query: str, model: str, ollama_url: str) -> Any:
    import httpx
    import numpy as np

    r = httpx.post(ollama_url, json={"model": model, "input": [redact_text(query)]}, timeout=30.0)
    if r.status_code != 200:
        raise RuntimeError(f"Ollama query embed HTTP {r.status_code}: {r.text[:200]}")
    vec = np.asarray(r.json()["embeddings"][0], dtype=np.float32)
    return l2_normalize(vec)


def rerank_candidates_gemini(
    api_key: str, query: str, candidates: list[dict[str, Any]], model: str
) -> list[dict[str, Any]]:
    if len(candidates) <= 1:
        return candidates
    import httpx

    items_payload = []
    for idx, c in enumerate(candidates[:15]):
        items_payload.append(
            f"[{idx}] ({c['doc_role']} | {c['project']} | {c['updated_at']}) {c['title']}\n"
            f"Summary: {c['summary'][:160]}\nSnippet: {c['snippet'][:180]}"
        )
    prompt = (
        "You are a technical search reranker. Score each candidate's true relevance to the query from 0 to 10.\n"
        'Return STRICT JSON array: [{"idx": 0, "score": 9.5}, ...]\n\n'
        f"Query: {redact_text(query)}\n\nCandidates:\n" + "\n\n".join(items_payload)
    )
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    try:
        r = httpx.post(
            url,
            headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.0,
                    "maxOutputTokens": 400,
                    "responseMimeType": "application/json",
                    "thinkingConfig": {"thinkingBudget": 0},
                },
            },
            timeout=12.0,
        )
        if r.status_code != 200:
            return candidates
        parts = ((r.json().get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
        raw_txt = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
        arr = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_txt, flags=re.DOTALL).strip())
        rr_scores = {int(item["idx"]): float(item["score"]) / 10.0 for item in arr if "idx" in item and "score" in item}
        top_slice = candidates[:15]
        max_orig = max((c["score"] for c in top_slice), default=1.0) or 1.0
        for i, c in enumerate(top_slice):
            norm_orig = c["score"] / max_orig
            rr = rr_scores.get(i, norm_orig * 0.5)
            w_orig = 0.72 if i < 3 else (0.55 if i < 8 else 0.40)
            c["rerank_score"] = round(rr, 3)
            c["score"] = round(w_orig * norm_orig + (1.0 - w_orig) * rr, 5)
        return sorted(top_slice, key=lambda x: (x["score"], x["updated_at"]), reverse=True) + candidates[15:]
    except Exception:
        return candidates


def load_vector_matrix(index_dir: Path, meta: dict[str, str]) -> Any | None:
    import numpy as np

    vec_file = meta.get("vec_file", "")
    if vec_file:
        p = index_dir / vec_file
        if p.exists():
            if p.suffix == ".npy":
                return np.load(str(p), allow_pickle=False)
            if p.suffix == ".npz":
                return np.load(str(p), allow_pickle=False)["vectors"]
    return None


# ---- Single-Writer File Lock ----
class BuildLock:
    def __init__(self, lock_path: Path):
        self.lock_path = lock_path
        self.acquired = False

    def __enter__(self) -> "BuildLock":
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        if self.lock_path.exists():
            try:
                age = time.time() - self.lock_path.stat().st_mtime
                if age < 900:
                    raise RuntimeError(f"Another index build is active ({self.lock_path}, age={age:.0f}s)")
                self.lock_path.unlink()
            except OSError:
                pass
        self.lock_path.write_text(f"{os.getpid()}|{int(time.time())}", encoding="utf-8")
        self.acquired = True
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self.acquired and self.lock_path.exists():
            try:
                self.lock_path.unlink()
            except OSError:
                pass


# ---- Sanitized `<2MB` Personal Card Index Exporter ----
def export_personal_cloud_index(docs: list[dict[str, Any]], export_dir: Path) -> tuple[Path, float, int]:
    export_dir.mkdir(parents=True, exist_ok=True)
    records: list[dict[str, Any]] = []
    for d in docs:
        if d.get("isolated"):
            continue
        rec: dict[str, Any] = {
            "id": d["doc_id"],
            "role": d["doc_role"],
            "src": d["source"],
            "pid": d["project_id"],
            "proj": redact_text(d["project"]),
            "title": redact_text(d["title"]),
            "date": d["updated_at"],
            "sum": redact_text(d["summary"]),
        }
        if d["decisions"]:
            rec["dec"] = [redact_text(x) for x in d["decisions"][:4]]
        if d["artifacts"]:
            rec["art"] = [redact_text(x) for x in d["artifacts"][:6]]
        if d["keywords"]:
            rec["kw"] = [redact_text(x) for x in d["keywords"][:12]]
        if d["doc_role"] == "truth-doc" and d.get("passages"):
            rec["head"] = redact_text(d["passages"][0]["text"][:700])
        records.append(rec)

    payload = {
        "schema": "personal-cards-v3",
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "scope_note": "Sanitized non-isolated cards and truth docs (privacy exclusions applied).",
        "count": len(records),
        "items": records,
    }
    out_file = export_dir / "personal_cards_index.json"
    tmp_file = out_file.with_suffix(".tmp.json")
    tmp_file.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp_file, out_file)
    mb = out_file.stat().st_size / (1024 * 1024)
    return out_file, mb, len(records)


# ---- Incremental Document Loader ----
def load_cached_v3_docs(db_path: Path, embed_tag: str) -> tuple[dict[str, str], dict[str, dict[str, Any]], dict[str, Any]]:
    old_meta: dict[str, str] = {}
    doc_cache: dict[str, dict[str, Any]] = {}
    cached_vecs: dict[str, Any] = {}

    if not db_path.exists():
        return old_meta, doc_cache, cached_vecs

    try:
        con = sqlite3.connect(_sqlite_ro_uri(db_path), uri=True)
        old_meta = dict(con.execute("SELECT k, v FROM meta").fetchall())
        old_schema = old_meta.get("schema_version", "")

        if old_meta.get("embed_tag") == embed_tag and old_meta.get("vec_file"):
            old_mat = load_vector_matrix(db_path.parent, old_meta)
            if old_mat is not None:
                tbl = "vec_chunks" if old_schema == "3" else "chunks"
                old_hashes = [r[0] for r in con.execute(f"SELECT chunk_hash FROM {tbl} ORDER BY vec_idx ASC")]
                if len(old_hashes) == old_mat.shape[0]:
                    for h, v in zip(old_hashes, old_mat):
                        cached_vecs[h] = v

        if old_schema == "3" and old_meta.get("tokenizer_version") == TOKENIZER_VERSION:
            passages_by_doc: dict[str, list[dict[str, Any]]] = {}
            for pid_row in con.execute(
                "SELECT doc_id, passage_idx, start_line, end_line, text, fts_text FROM passages ORDER BY passage_id ASC"
            ):
                passages_by_doc.setdefault(pid_row[0], []).append(
                    {
                        "passage_idx": pid_row[1],
                        "start_line": pid_row[2],
                        "end_line": pid_row[3],
                        "text": pid_row[4],
                        "fts_text": pid_row[5],
                    }
                )

            vchunks_by_doc: dict[str, list[tuple[int, str, str]]] = {}
            for vc_row in con.execute(
                "SELECT doc_id, passage_idx, chunk_hash, text FROM vec_chunks ORDER BY vec_idx ASC"
            ):
                vchunks_by_doc.setdefault(vc_row[0], []).append((vc_row[1], vc_row[2], vc_row[3]))

            for drow in con.execute(
                """
                SELECT doc_id, source, doc_role, project, project_id, isolated, title, updated_at,
                       summary, decisions_json, artifacts_json, keywords_json, path, link,
                       file_mtime_ns, file_size
                FROM docs
                """
            ):
                did = drow[0]
                doc_cache[did] = {
                    "doc_id": did,
                    "source": drow[1],
                    "doc_role": drow[2],
                    "project": drow[3],
                    "project_id": drow[4],
                    "isolated": bool(drow[5]),
                    "title": drow[6],
                    "updated_at": drow[7],
                    "summary": drow[8],
                    "decisions": json.loads(drow[9] or "[]"),
                    "artifacts": json.loads(drow[10] or "[]"),
                    "keywords": json.loads(drow[11] or "[]"),
                    "path": drow[12],
                    "link": drow[13],
                    "file_mtime_ns": drow[14],
                    "file_size": drow[15],
                    "passages": passages_by_doc.get(did, []),
                    "vec_cached_rows": vchunks_by_doc.get(did, []),
                }
        con.close()
    except Exception:
        pass

    return old_meta, doc_cache, cached_vecs


def collect_and_prepare_documents(
    corpus_dir: Path,
    index_dir: Path,
    cloud_dir: Path,
    ctx: RuntimeContext,
    include_docs: bool,
    embed_tag: str,
    doc_cache: dict[str, dict[str, Any]],
    force: bool = False,
) -> tuple[list[dict[str, Any]], int, int]:
    docs: list[dict[str, Any]] = []
    reused_docs = 0
    parsed_docs = 0
    cache_by_path = {
        os.path.normcase(str(Path(v["path"]).resolve())): v
        for v in doc_cache.values()
        if v.get("path") and v.get("passages")
    }

    def _try_reuse_by_path(p: Path, st: os.stat_result, expected_role: str) -> dict[str, Any] | None:
        if force:
            return None
        c = cache_by_path.get(os.path.normcase(str(p.resolve())))
        if c and c["file_mtime_ns"] == st.st_mtime_ns and c["file_size"] == st.st_size and c["doc_role"] == expected_role:
            return c
        return None

    def _try_reuse(doc_id: str, st: os.stat_result, expected_role: str) -> dict[str, Any] | None:
        if force or doc_id not in doc_cache:
            return None
        c = doc_cache[doc_id]
        if (
            c["file_mtime_ns"] == st.st_mtime_ns
            and c["file_size"] == st.st_size
            and c["doc_role"] == expected_role
            and c["passages"]
        ):
            return c
        return None

    # 1. Sanitized session Markdown corpus
    if corpus_dir.exists():
        for md in sorted(corpus_dir.rglob("*.md")):
            if is_path_excluded(md, ctx):
                continue
            try:
                st = md.stat()
            except OSError:
                continue

            fast_hit = _try_reuse_by_path(md, st, "session")
            if fast_hit is not None:
                docs.append(fast_hit)
                reused_docs += 1
                continue

            raw = md.read_text(encoding="utf-8", errors="ignore")
            meta, body, body_start_ln = parse_frontmatter(raw)
            doc_id = str(meta.get("doc_id") or f"corpus:{md.relative_to(corpus_dir).as_posix()}")

            cached = _try_reuse(doc_id, st, "session")
            if cached is not None:
                docs.append(cached)
                reused_docs += 1
                continue

            title = redact_text(str(meta.get("title") or md.stem))
            raw_proj = redact_text(str(meta.get("project") or "General"))
            source = str(meta.get("source") or "session")
            updated_at = str(meta.get("updated_at") or "")
            summary = redact_text(str(meta.get("summary") or ""))
            keywords = meta.get("keywords") if isinstance(meta.get("keywords"), list) else []
            decisions = meta.get("decisions") if isinstance(meta.get("decisions"), list) else []
            artifacts = meta.get("artifacts") if isinstance(meta.get("artifacts"), list) else []
            if not decisions and not artifacts:
                fb_dec, fb_art = extract_card_lists_from_body(body)
                decisions = fb_dec
                artifacts = fb_art
            decisions = [redact_text(str(x)) for x in decisions if str(x).strip()]
            artifacts = [redact_text(str(x)) for x in artifacts if str(x).strip()]
            keywords = [redact_text(str(x)) for x in keywords if str(x).strip()]

            t3_link = str(meta.get("t3_link") or "")
            proj_id_fm = str(meta.get("project_id") or "")
            pid, _, iso_calc = resolve_project_meta(raw_proj, str(md), title, ctx)
            project_id = proj_id_fm if (proj_id_fm and proj_id_fm != "general") else pid
            isolated = bool(meta.get("isolated")) or iso_calc

            clean_body = redact_text(body)
            passages, vec_sels = split_into_passages_and_vec_chunks(
                title, raw_proj, project_id, summary, decisions, artifacts, keywords, clean_body, body_start_ln
            )
            for p in passages:
                p["fts_text"] = to_fts_tokens(f"{title} {raw_proj} {project_id} {p['text']}", ctx.bilingual_synonyms)

            vec_rows = [
                (p_idx, hashlib.sha256(f"{embed_tag}|{title}|{ctxt}".encode("utf-8")).hexdigest()[:20], ctxt)
                for p_idx, ctxt in vec_sels
            ]

            docs.append({
                "doc_id": doc_id,
                "source": source,
                "doc_role": "session",
                "project": raw_proj,
                "project_id": project_id,
                "isolated": isolated,
                "title": title,
                "updated_at": updated_at,
                "summary": summary,
                "decisions": decisions,
                "artifacts": artifacts,
                "keywords": keywords,
                "path": str(md),
                "link": t3_link,
                "file_mtime_ns": st.st_mtime_ns,
                "file_size": st.st_size,
                "passages": passages,
                "vec_cached_rows": vec_rows,
            })
            parsed_docs += 1

    # 2. Repo Truth Docs & Secondary Project Docs
    if include_docs:
        for md, doc_role in discover_repo_docs(ctx, corpus_dir, index_dir, cloud_dir):
            try:
                st = md.stat()
            except OSError:
                continue
            if ctx.projects_root is not None:
                try:
                    rel = md.relative_to(ctx.projects_root.resolve()).as_posix()
                    parts = md.relative_to(ctx.projects_root.resolve()).parts
                    proj_hint = "/".join(parts[:2]) if len(parts) >= 2 else parts[0]
                except ValueError:
                    rel = f"{md.parent.name}/{md.name}"
                    proj_hint = md.parent.name
            else:
                rel = f"{md.parent.name}/{md.name}"
                proj_hint = md.parent.name

            doc_id = f"truth:{rel}" if doc_role == "truth-doc" else f"doc:{rel}"
            cached = _try_reuse(doc_id, st, doc_role)
            if cached is not None:
                docs.append(cached)
                reused_docs += 1
                continue

            try:
                raw = redact_text(md.read_text(encoding="utf-8", errors="ignore"))
            except OSError:
                continue

            first_heading = ""
            for line in raw.splitlines()[:20]:
                if line.startswith("# "):
                    first_heading = line[2:].strip()
                    break
            title = first_heading or rel
            project_id, canon_proj, isolated = resolve_project_meta(proj_hint, str(md), title, ctx)
            mtime_str = time.strftime("%Y-%m-%d", time.localtime(st.st_mtime))
            role_label = "[truth-doc]" if doc_role == "truth-doc" else "[project-doc]"
            summary = f"{role_label} {rel}"

            passages, vec_sels = split_into_passages_and_vec_chunks(
                title, canon_proj, project_id, summary, [], [rel], [project_id, md.name], raw, 1
            )
            for p in passages:
                p["fts_text"] = to_fts_tokens(f"{title} {canon_proj} {project_id} {rel} {p['text']}", ctx.bilingual_synonyms)

            vec_rows = [
                (p_idx, hashlib.sha256(f"{embed_tag}|{title}|{ctxt}".encode("utf-8")).hexdigest()[:20], ctxt)
                for p_idx, ctxt in vec_sels
            ]

            docs.append({
                "doc_id": doc_id,
                "source": doc_role,
                "doc_role": doc_role,
                "project": canon_proj,
                "project_id": project_id,
                "isolated": isolated,
                "title": title,
                "updated_at": mtime_str,
                "summary": summary,
                "decisions": [],
                "artifacts": [rel],
                "keywords": [project_id, md.name],
                "path": str(md),
                "link": f"file:///{str(md).replace(chr(92), '/')}",
                "file_mtime_ns": st.st_mtime_ns,
                "file_size": st.st_size,
                "passages": passages,
                "vec_cached_rows": vec_rows,
            })
            parsed_docs += 1

    return docs, reused_docs, parsed_docs


def compute_v3_fingerprint(docs: list[dict[str, Any]], embed_tag: str) -> str:
    h = hashlib.sha256()
    h.update(f"schema={INDEX_SCHEMA_VERSION}|tok={TOKENIZER_VERSION}|embed={embed_tag}\n".encode("utf-8"))
    for d in docs:
        h.update(
            f"{d['doc_id']}|{d['doc_role']}|{d['project_id']}|{int(d['isolated'])}|"
            f"{d['file_mtime_ns']}|{d['file_size']}|{len(d['passages'])}\n".encode("utf-8")
        )
    return h.hexdigest()[:24]


# ---- Build Command ----
def cmd_build(args: argparse.Namespace, ctx: RuntimeContext) -> int:
    corpus_dir: Path = args.corpus_dir.expanduser() if args.corpus_dir else ctx.corpus_dir
    index_dir: Path = args.index_dir.expanduser() if args.index_dir else ctx.index_dir
    cloud_dir: Path = args.cloud_export_dir.expanduser() if args.cloud_export_dir else ctx.cloud_export_dir
    index_dir.mkdir(parents=True, exist_ok=True)
    backend = args.backend

    db_name = "history_index_fts.sqlite" if backend == "none" else "history_index.sqlite"
    db_path = index_dir / db_name
    seed_db_path = db_path if db_path.exists() else (index_dir / "history_index.sqlite")

    embed_tag = (
        f"gemini:{ctx.gemini_embed_model}:{ctx.gemini_embed_dim}"
        if backend == "gemini"
        else (f"ollama:{ctx.ollama_embed_model}" if backend == "ollama" else "none")
    )

    api_key = ""
    if backend == "gemini":
        api_key = get_env_secret("GEMINI_API_KEY")
        if not api_key:
            print("[ERROR] GEMINI_API_KEY not found in environment. Set GEMINI_API_KEY or use --backend ollama|none.", file=sys.stderr)
            return 2

    with BuildLock(index_dir / ".build.lock"):
        old_meta, doc_cache, cached_vecs = load_cached_v3_docs(seed_db_path, embed_tag)
        docs, reused_docs, parsed_docs = collect_and_prepare_documents(
            corpus_dir,
            index_dir,
            cloud_dir,
            ctx,
            include_docs=not args.no_truth_docs,
            embed_tag=embed_tag,
            doc_cache=doc_cache,
            force=args.force,
        )
        total_passages = sum(len(d["passages"]) for d in docs)
        total_vchunks = sum(len(d["vec_cached_rows"]) for d in docs)
        print(
            f"[BUILD] docs={len(docs)} (reused_cached={reused_docs}, parsed={parsed_docs}), "
            f"fulltext_passages={total_passages}, vec_chunks={total_vchunks}"
        )

        fingerprint = compute_v3_fingerprint(docs, embed_tag)
        if (
            not args.force
            and db_path.exists()
            and old_meta.get("fingerprint") == fingerprint
            and old_meta.get("schema_version") == INDEX_SCHEMA_VERSION
            and old_meta.get("tokenizer_version") == TOKENIZER_VERSION
            and (backend == "none" or (old_meta.get("vec_file") and (index_dir / old_meta["vec_file"]).exists()))
        ):
            print(f"[SKIP] index already up to date (docs={len(docs)}, passages={total_passages}, fp={fingerprint[:10]})")
            if not args.no_cloud_export:
                cf, cmb, ccnt = export_personal_cloud_index(docs, cloud_dir)
                print(f"[CLOUD-EXPORT] {cf} ({cmb:.2f} MB, personal_items={ccnt})")
            return 0

        ckpt_path = index_dir / f"embed_ckpt_{hashlib.sha1(embed_tag.encode('utf-8')).hexdigest()[:8]}.npz"
        if backend != "none" and ckpt_path.exists():
            try:
                import numpy as np

                ck = np.load(str(ckpt_path), allow_pickle=False)
                for h, v in zip(ck["hashes"].tolist(), ck["vectors"]):
                    if str(h) not in cached_vecs:
                        cached_vecs[str(h)] = v
            except Exception:
                pass

        unique_need: list[tuple[str, str, str]] = []
        seen_h: set[str] = set()
        if backend != "none":
            for d in docs:
                for _pidx, chash, ctxt in d["vec_cached_rows"]:
                    if chash not in cached_vecs and chash not in seen_h:
                        seen_h.add(chash)
                        unique_need.append((chash, d["title"], ctxt))

        print(f"[EMBED] total_vec_chunks={total_vchunks}, unique_missing={len(unique_need)}, backend={embed_tag}")

        new_vecs: dict[str, Any] = {}
        if backend != "none" and unique_need:
            import httpx
            import numpy as np

            def _flush_ckpt() -> None:
                if not new_vecs:
                    return
                merged = {**{k: v for k, v in cached_vecs.items() if k in seen_h}, **new_vecs}
                hs = list(merged.keys())
                vs = np.vstack([merged[h] for h in hs]).astype(np.float16)
                tmp_ck = ckpt_path.with_suffix(".tmp.npz")
                np.savez(str(tmp_ck), hashes=np.asarray(hs), vectors=vs)
                os.replace(tmp_ck, ckpt_path)

            batch_size = 50 if backend == "gemini" else 16
            done = 0
            with httpx.Client() as client:
                for start in range(0, len(unique_need), batch_size):
                    batch = unique_need[start : start + batch_size]
                    pairs = [(t, txt) for _, t, txt in batch]
                    if backend == "gemini":
                        mat = embed_batch_gemini(
                            client,
                            api_key,
                            pairs,
                            model=ctx.gemini_embed_model,
                            dim=ctx.gemini_embed_dim,
                            task_type="RETRIEVAL_DOCUMENT",
                        )
                        if len(unique_need) > 250:
                            time.sleep(0.25)
                    else:
                        mat = embed_batch_ollama(client, pairs, model=ctx.ollama_embed_model, ollama_url=ctx.ollama_url)
                    for (h, _, _), vec in zip(batch, mat):
                        new_vecs[h] = vec
                    done += len(batch)
                    if done % 400 == 0:
                        _flush_ckpt()
                    if done % 200 == 0 or done == len(unique_need):
                        print(f"  embedded: {done}/{len(unique_need)}")
            _flush_ckpt()

        gen_id = f"{int(time.time())}_{os.getpid()}"
        vec_file_name = ""
        vec_rows_cnt = 0
        vec_dim = 0
        vec_mb = 0.0

        if backend != "none" and total_vchunks > 0:
            import numpy as np

            ordered_vecs = []
            for d in docs:
                for _pidx, chash, _ctxt in d["vec_cached_rows"]:
                    ordered_vecs.append(cached_vecs[chash] if chash in cached_vecs else new_vecs[chash])
            final_mat = np.vstack(ordered_vecs).astype(np.float16)
            vec_rows_cnt, vec_dim = int(final_mat.shape[0]), int(final_mat.shape[1])
            vec_file_name = f"vectors_{gen_id}.npy"
            vec_target = index_dir / vec_file_name
            np.save(str(vec_target), final_mat)
            vec_mb = vec_target.stat().st_size / (1024 * 1024)

        tmp_db = index_dir / f"{db_name}.{gen_id}.tmp"
        con = sqlite3.connect(str(tmp_db))
        con.execute("PRAGMA journal_mode = DELETE;")
        con.execute("PRAGMA synchronous = NORMAL;")
        con.executescript(
            """
            CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE docs (
                doc_id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                doc_role TEXT NOT NULL,
                project TEXT NOT NULL,
                project_id TEXT NOT NULL,
                isolated INTEGER NOT NULL DEFAULT 0,
                title TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                summary TEXT NOT NULL,
                decisions_json TEXT NOT NULL,
                artifacts_json TEXT NOT NULL,
                keywords_json TEXT NOT NULL,
                path TEXT NOT NULL,
                link TEXT NOT NULL,
                file_mtime_ns INTEGER NOT NULL,
                file_size INTEGER NOT NULL
            );
            CREATE INDEX idx_docs_proj_id ON docs(project_id);
            CREATE INDEX idx_docs_role ON docs(doc_role);
            CREATE INDEX idx_docs_isolated ON docs(isolated);

            CREATE TABLE passages (
                passage_id INTEGER PRIMARY KEY,
                doc_id TEXT NOT NULL,
                passage_idx INTEGER NOT NULL,
                start_line INTEGER NOT NULL,
                end_line INTEGER NOT NULL,
                text TEXT NOT NULL,
                fts_text TEXT NOT NULL
            );
            CREATE INDEX idx_passages_doc ON passages(doc_id);
            CREATE VIRTUAL TABLE passages_fts USING fts5(fts_text, tokenize='unicode61 tokenchars _');

            CREATE TABLE vec_chunks (
                vec_idx INTEGER PRIMARY KEY,
                doc_id TEXT NOT NULL,
                passage_id INTEGER NOT NULL,
                passage_idx INTEGER NOT NULL,
                chunk_idx INTEGER NOT NULL,
                chunk_hash TEXT NOT NULL,
                text TEXT NOT NULL
            );
            CREATE INDEX idx_vec_doc ON vec_chunks(doc_id);
            """
        )

        personal_cnt = sum(1 for d in docs if not d["isolated"])
        isolated_cnt = sum(1 for d in docs if d["isolated"])

        con.executemany(
            "INSERT INTO meta (k, v) VALUES (?, ?)",
            [
                ("schema_version", INDEX_SCHEMA_VERSION),
                ("tokenizer_version", TOKENIZER_VERSION),
                ("fingerprint", fingerprint),
                ("embed_tag", embed_tag),
                ("vec_file", vec_file_name),
                ("vec_rows", str(vec_rows_cnt)),
                ("vec_dim", str(vec_dim)),
                ("built_at", time.strftime("%Y-%m-%d %H:%M:%S")),
                ("doc_count", str(len(docs))),
                ("personal_doc_count", str(personal_cnt)),
                ("isolated_doc_count", str(isolated_cnt)),
                ("passage_count", str(total_passages)),
                ("chunk_count", str(total_vchunks)),
            ],
        )

        doc_rows = []
        passage_rows = []
        fts_rows = []
        vec_table_rows = []

        next_pid = 0
        next_vidx = 0
        for d in docs:
            doc_rows.append((
                d["doc_id"],
                d["source"],
                d["doc_role"],
                d["project"],
                d["project_id"],
                1 if d["isolated"] else 0,
                d["title"],
                d["updated_at"],
                d["summary"],
                json.dumps(d["decisions"], ensure_ascii=False),
                json.dumps(d["artifacts"], ensure_ascii=False),
                json.dumps(d["keywords"], ensure_ascii=False),
                d["path"],
                d["link"],
                d["file_mtime_ns"],
                d["file_size"],
            ))
            pidx_to_pid: dict[int, int] = {}
            for p in d["passages"]:
                pid_val = next_pid
                next_pid += 1
                pidx_to_pid[p["passage_idx"]] = pid_val
                passage_rows.append((
                    pid_val,
                    d["doc_id"],
                    p["passage_idx"],
                    p["start_line"],
                    p["end_line"],
                    p["text"],
                    p["fts_text"],
                ))
                fts_rows.append((pid_val, p["fts_text"]))

            if backend != "none":
                for c_idx, (p_idx, chash, ctxt) in enumerate(d["vec_cached_rows"]):
                    vec_table_rows.append((
                        next_vidx,
                        d["doc_id"],
                        pidx_to_pid.get(p_idx, pidx_to_pid[0]),
                        p_idx,
                        c_idx,
                        chash,
                        ctxt,
                    ))
                    next_vidx += 1

        con.executemany("INSERT INTO docs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", doc_rows)
        con.executemany("INSERT INTO passages VALUES (?, ?, ?, ?, ?, ?, ?)", passage_rows)
        con.executemany("INSERT INTO passages_fts (rowid, fts_text) VALUES (?, ?)", fts_rows)
        if vec_table_rows:
            con.executemany("INSERT INTO vec_chunks VALUES (?, ?, ?, ?, ?, ?, ?)", vec_table_rows)

        con.commit()
        con.close()

        prev_vec_file = old_meta.get("vec_file", "") if backend != "none" else ""
        os.replace(tmp_db, db_path)

        if backend != "none":
            keep_names = {vec_file_name, prev_vec_file} - {""}
            for old_f in list(index_dir.glob("vectors_*.npy")):
                if old_f.name not in keep_names:
                    try:
                        old_f.unlink()
                    except OSError:
                        pass
            if ckpt_path.exists():
                try:
                    ckpt_path.unlink()
                except OSError:
                    pass

        db_mb = db_path.stat().st_size / (1024 * 1024)
        print(
            f"[OK] v3 index ready: db={db_mb:.2f} MB, vectors={vec_mb:.2f} MB ({vec_file_name or 'preserved/none'}), "
            f"docs={len(docs)} (personal={personal_cnt}, isolated={isolated_cnt}), passages={total_passages}"
        )

        if not args.no_cloud_export:
            cf, cmb, ccnt = export_personal_cloud_index(docs, cloud_dir)
            print(f"[CLOUD-EXPORT] {cf} ({cmb:.2f} MB, personal_items={ccnt})")

    return 0


# ---- Query Parsing, 3-Lane Intent Detection & Ranking ----
def extract_literal_identifiers(raw_query: str) -> list[str]:
    found: list[str] = []
    for m in IDENTIFIER_LIKE_RE.finditer(raw_query):
        tok = m.group(0).strip()
        if len(tok) >= 3 and tok.lower() not in found:
            found.append(tok)
    return found


def detect_query_lane(raw_query: str, requested_lane: str, scope: str, mode: str, ctx: RuntimeContext) -> str:
    if requested_lane != "auto":
        return requested_lane
    if scope == "docs":
        return "current"
    q = raw_query.strip()
    cjk_chars = len(CJK_RUN_RE.findall(q))
    idents = extract_literal_identifiers(q)
    if ctx.current_state_re and ctx.current_state_re.search(q):
        return "current"
    if mode == "bm25" and idents and cjk_chars == 0:
        return "identifier"
    if idents and cjk_chars == 0 and len(q.split()) <= 3:
        return "identifier"
    return "history"


def build_fts_query(raw_query: str, synonyms: dict[str, tuple[str, ...]]) -> str:
    ascii_toks = extract_ascii_tokens(raw_query, include_extensions=False)
    cjk_toks = extract_cjk_tokens(raw_query)

    low = raw_query.lower()
    syn_toks: list[str] = []
    for k, syns in synonyms.items():
        if k in low:
            for syn in syns:
                syn_toks.extend(extract_ascii_tokens(syn, include_extensions=False) if syn.isascii() else extract_cjk_tokens(syn))

    seen: set[str] = set()
    uniq: list[str] = []
    for t in ascii_toks + cjk_toks + syn_toks:
        if t and t not in seen:
            seen.add(t)
            uniq.append(t)
    if not uniq:
        fallback = extract_ascii_tokens(raw_query, include_extensions=True)
        uniq = list(dict.fromkeys(t for t in fallback if t))
    if not uniq:
        return ""
    escaped = ['"' + t.replace('"', "") + '"' for t in uniq[:36]]
    return " OR ".join(escaped)


def make_snippet(text: str, raw_query: str, max_len: int = 190) -> str:
    clean = re.sub(r"\s+", " ", redact_text(text)).strip()
    clean = re.sub(r"^\[[^\]]{1,140}\]\s*", "", clean)
    if len(clean) <= max_len:
        return clean

    idents = extract_literal_identifiers(raw_query)
    terms = idents + [t for t in re.findall(r"[A-Za-z0-9_.-]{3,}|[\u4e00-\u9fff]{2,}", raw_query) if t not in idents]

    pos = -1
    low = clean.lower()
    for t in terms:
        idx = low.find(t.lower())
        if idx >= 0:
            pos = idx
            break
    if pos < 0:
        return clean[:max_len].rstrip() + "..."
    start = max(0, pos - 45)
    end = min(len(clean), start + max_len)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(clean) else ""
    return prefix + clean[start:end].strip() + suffix


def cmd_search(args: argparse.Namespace, ctx: RuntimeContext) -> int:
    t0 = time.perf_counter()
    top_k = max(1, min(20, int(args.top_k)))
    safe_query_display = redact_text(args.query)
    index_dir: Path = args.index_dir.expanduser() if args.index_dir else ctx.index_dir

    db_path = index_dir / "history_index.sqlite"
    if not db_path.exists():
        fts_fallback = index_dir / "history_index_fts.sqlite"
        if fts_fallback.exists():
            db_path = fts_fallback
        else:
            print(f"[ERROR] Index not found at {db_path}. Run sync & build first.", file=sys.stderr)
            return 2

    con = sqlite3.connect(_sqlite_ro_uri(db_path), uri=True)
    meta = dict(con.execute("SELECT k, v FROM meta").fetchall())
    embed_tag = meta.get("embed_tag", "none")

    requested_lane = getattr(args, "lane", "auto") or "auto"
    include_isolated = bool(getattr(args, "include_isolated", False))
    do_rerank = bool(getattr(args, "rerank", False))

    lane = detect_query_lane(args.query, requested_lane, args.scope, args.mode, ctx)

    where_clauses: list[str] = []
    where_params: list[Any] = []

    if args.scope == "sessions":
        where_clauses.append("d.doc_role = 'session'")
    elif args.scope == "docs":
        where_clauses.append("d.doc_role IN ('truth-doc', 'project-doc')")

    matched_pids, raw_proj_sub, targets_isolated = resolve_project_filter(args.project, ctx)
    if args.project:
        esc = escape_sql_like(raw_proj_sub)
        if matched_pids:
            ph = ",".join("?" for _ in matched_pids)
            where_clauses.append(f"(d.project_id IN ({ph}) OR lower(d.project) LIKE ? ESCAPE '\\')")
            where_params.extend(matched_pids)
            where_params.append(f"%{esc}%")
        else:
            where_clauses.append("lower(d.project) LIKE ? ESCAPE '\\'")
            where_params.append(f"%{esc}%")

    if not include_isolated and not targets_isolated:
        where_clauses.append("d.isolated = 0")

    where_sql = (" AND " + " AND ".join(where_clauses)) if where_clauses else ""

    # ---- 1. Full-Text BM25 Lane ----
    bm25_doc_rank: dict[str, int] = {}
    bm25_doc_pid: dict[str, int] = {}
    bm25_doc_raw: dict[str, float] = {}
    literal_doc_pid: dict[str, int] = {}

    idents = extract_literal_identifiers(args.query)
    q_stripped_low = args.query.strip().lower()
    literal_probes = (
        [x.lower() for x in idents]
        if idents
        else ([q_stripped_low] if (len(q_stripped_low) >= 3 and " " not in q_stripped_low) else [])
    )

    fts_q = build_fts_query(args.query, ctx.bilingual_synonyms)
    if fts_q:
        inner_limit = 3500 if args.project else 900
        sql = f"""
            SELECT p.passage_id, p.doc_id, f.score, p.text, d.title, d.summary, d.artifacts_json
            FROM (
                SELECT rowid AS pid, bm25(passages_fts) AS score
                FROM passages_fts
                WHERE passages_fts MATCH ?
                ORDER BY score ASC
                LIMIT {inner_limit}
            ) f
            JOIN passages p ON p.passage_id = f.pid
            JOIN docs d ON d.doc_id = p.doc_id
            WHERE 1=1 {where_sql}
            ORDER BY f.score ASC, p.passage_idx ASC, d.doc_id ASC
        """
        rank = 0
        for pid_val, doc_id, raw_bm25, p_txt, d_title, d_sum, d_art in con.execute(sql, [fts_q] + where_params):
            if literal_probes and doc_id not in literal_doc_pid:
                hay_low = f"{d_title}\n{d_sum}\n{d_art}\n{p_txt}".lower()
                if all(lp in hay_low for lp in literal_probes) or (len(literal_probes) > 1 and any(lp in hay_low for lp in literal_probes)):
                    literal_doc_pid[doc_id] = pid_val

            if doc_id not in bm25_doc_rank:
                rank += 1
                bm25_doc_rank[doc_id] = rank
                bm25_doc_pid[doc_id] = pid_val
                bm25_doc_raw[doc_id] = abs(float(raw_bm25))
                if rank >= 80:
                    break

    # Dedicated Truth-Doc Fast Lane
    truth_lane_rank: dict[str, int] = {}
    if fts_q and args.scope != "sessions" and lane in ("current", "history"):
        t_sql = f"""
            SELECT p.passage_id, p.doc_id, bm25(passages_fts) AS score
            FROM passages_fts
            JOIN passages p ON p.passage_id = passages_fts.rowid
            JOIN docs d ON d.doc_id = p.doc_id
            WHERE passages_fts MATCH ? AND d.doc_role = 'truth-doc' {where_sql}
            ORDER BY score ASC, p.passage_idx ASC
            LIMIT 40
        """
        t_rank = 0
        for pid_val, doc_id, raw_bm25 in con.execute(t_sql, [fts_q] + where_params):
            if doc_id not in truth_lane_rank:
                t_rank += 1
                truth_lane_rank[doc_id] = t_rank
                if doc_id not in bm25_doc_pid:
                    bm25_doc_pid[doc_id] = pid_val
                    bm25_doc_raw[doc_id] = abs(float(raw_bm25))
                if t_rank >= 10:
                    break

    is_single_token_ident = (lane == "identifier") and (" " not in args.query.strip()) and bool(literal_probes)
    if is_single_token_ident and not literal_doc_pid:
        probe = literal_probes[0]
        esc_p = escape_sql_like(probe)
        direct_rows = con.execute(
            f"""
            SELECT p.passage_id, p.doc_id
            FROM passages p
            JOIN docs d ON d.doc_id = p.doc_id
            WHERE (lower(p.text) LIKE ? ESCAPE '\\' OR lower(d.title) LIKE ? ESCAPE '\\') {where_sql}
            ORDER BY p.passage_idx ASC, d.doc_id ASC
            LIMIT 20
            """,
            [f"%{esc_p}%", f"%{esc_p}%"] + where_params,
        ).fetchall()
        for pid_val, doc_id in direct_rows:
            if doc_id not in literal_doc_pid:
                literal_doc_pid[doc_id] = pid_val
            if doc_id not in bm25_doc_rank:
                bm25_doc_rank[doc_id] = len(bm25_doc_rank) + 1
                bm25_doc_pid[doc_id] = pid_val
                bm25_doc_raw[doc_id] = 10.0

        if not literal_doc_pid and any(ch in probe for ch in (".", "_", "/", "\\", "-")):
            bm25_doc_rank.clear()
            bm25_doc_pid.clear()

    # ---- 2. Vector Semantic Lane (Skipped on bm25 and identifier lane -> 0 network calls) ----
    vec_doc_rank: dict[str, int] = {}
    vec_doc_pid: dict[str, int] = {}
    vec_doc_sim: dict[str, float] = {}
    used_vector = False
    fallback_note = ""

    want_vec = (args.mode in ("auto", "semantic")) and (lane != "identifier" or args.mode == "semantic") and (embed_tag != "none")
    api_key = ""
    if want_vec or do_rerank:
        api_key = get_env_secret("GEMINI_API_KEY")

    if want_vec:
        try:
            import numpy as np

            mat_raw = load_vector_matrix(index_dir, meta)
            expected_rows = int(meta.get("vec_rows", "0") or "0")
            expected_dim = int(meta.get("vec_dim", "0") or "0")

            if mat_raw is None:
                fallback_note = "BM25-only (missing vector file)"
            elif (expected_rows and mat_raw.shape[0] != expected_rows) or (expected_dim and mat_raw.shape[1] != expected_dim):
                fallback_note = "BM25-only (vector shape mismatch)"
            else:
                q_vec = None
                if embed_tag.startswith("gemini:"):
                    if api_key:
                        q_vec = embed_query_gemini(api_key, args.query, model=ctx.gemini_embed_model, dim=ctx.gemini_embed_dim)
                    else:
                        fallback_note = "BM25-only (missing GEMINI_API_KEY)"
                elif embed_tag.startswith("ollama:"):
                    model = embed_tag.split(":", 1)[1]
                    q_vec = embed_query_ollama(args.query, model=model, ollama_url=ctx.ollama_url)

                if q_vec is not None:
                    sims = mat_raw.astype(np.float32) @ q_vec.astype(np.float32)

                    if where_clauses:
                        allowed = [
                            r[0]
                            for r in con.execute(
                                f"""
                                SELECT vc.vec_idx
                                FROM vec_chunks vc
                                JOIN docs d ON d.doc_id = vc.doc_id
                                WHERE 1=1 {where_sql}
                                """,
                                where_params,
                            )
                        ]
                        mask = np.full(sims.shape[0], -2.0, dtype=np.float32)
                        if allowed:
                            mask[np.asarray(allowed, dtype=np.int64)] = sims[np.asarray(allowed, dtype=np.int64)]
                        sims = mask

                    sim_floor = 0.34 if len(args.query.strip()) < 10 else 0.28
                    top_n = min(180, sims.shape[0])
                    if top_n > 0:
                        top_idx = np.argpartition(-sims, top_n - 1)[:top_n]
                        top_idx = top_idx[np.argsort(-sims[top_idx])]
                        valid_vidxs = [int(v) for v in top_idx if sims[v] >= sim_floor]

                        if valid_vidxs:
                            ph = ",".join("?" for _ in valid_vidxs)
                            vmap = {
                                r[0]: (r[1], r[2])
                                for r in con.execute(
                                    f"SELECT vec_idx, doc_id, passage_id FROM vec_chunks WHERE vec_idx IN ({ph})",
                                    valid_vidxs,
                                )
                            }
                            rank = 0
                            for vidx in valid_vidxs:
                                info = vmap.get(vidx)
                                if not info:
                                    continue
                                doc_id, p_id = info
                                if doc_id not in vec_doc_rank:
                                    rank += 1
                                    vec_doc_rank[doc_id] = rank
                                    vec_doc_pid[doc_id] = p_id
                                    vec_doc_sim[doc_id] = float(sims[vidx])
                                    if rank >= 60:
                                        break
                        used_vector = True
        except Exception as e:
            fallback_note = f"BM25-only fallback ({type(e).__name__})"

    # ---- 3. Lane-Aware Scoring & Evidence Passage Selection ----
    cand_docs = set(bm25_doc_rank.keys()) | set(vec_doc_rank.keys()) | set(truth_lane_rank.keys())
    if not cand_docs:
        con.close()
        built_at = meta.get("built_at", "unknown")
        if args.json:
            print(
                json.dumps(
                    {
                        "query": safe_query_display,
                        "mode": args.mode,
                        "lane": lane,
                        "built_at": built_at,
                        "used_vector": used_vector,
                        "fallback": fallback_note,
                        "results": [],
                    },
                    ensure_ascii=False,
                )
            )
        else:
            note = f" | fallback={fallback_note}" if fallback_note else ""
            print(f"[0 hits] query={safe_query_display!r} | lane={lane} | index_built={built_at}{note}")
        return 0

    rep_pids: dict[str, int] = {}
    for doc_id in cand_docs:
        if doc_id in literal_doc_pid:
            rep_pids[doc_id] = literal_doc_pid[doc_id]
        elif doc_id in bm25_doc_pid and (args.mode == "bm25" or lane == "identifier" or doc_id not in vec_doc_pid):
            rep_pids[doc_id] = bm25_doc_pid[doc_id]
        else:
            rep_pids[doc_id] = vec_doc_pid[doc_id]

    ph_docs = ",".join("?" for _ in cand_docs)
    doc_meta_map = {
        r[0]: r
        for r in con.execute(
            f"""
            SELECT doc_id, source, doc_role, project, project_id, isolated, title, updated_at,
                   summary, decisions_json, artifacts_json, path, link
            FROM docs WHERE doc_id IN ({ph_docs})
            """,
            list(cand_docs),
        )
    }

    needed_pids = list(set(rep_pids.values()))
    ph_pids = ",".join("?" for _ in needed_pids)
    passage_map = {
        r[0]: r
        for r in con.execute(
            f"SELECT passage_id, start_line, end_line, text FROM passages WHERE passage_id IN ({ph_pids})",
            needed_pids,
        )
    }
    con.close()

    k_rrf = 50.0
    w_bm25 = 1.0 if args.mode != "semantic" else 0.55
    w_vec = 1.25 if args.mode == "auto" else (1.75 if args.mode == "semantic" else 0.0)

    results: list[dict[str, Any]] = []
    for doc_id in cand_docs:
        drow = doc_meta_map.get(doc_id)
        prow = passage_map.get(rep_pids[doc_id])
        if not drow or not prow:
            continue
        (_did, source, doc_role, project, project_id, isolated, title, updated_at, summary, dec_j, art_j, path, link) = drow
        (_pid_val, s_ln, e_ln, p_text) = prow

        has_literal = doc_id in literal_doc_pid
        b_rank = bm25_doc_rank.get(doc_id)
        v_rank = vec_doc_rank.get(doc_id)

        score = 0.0
        if lane == "identifier" or (args.mode == "bm25" and lane != "current"):
            if b_rank is not None:
                score += 1.0 / (k_rrf + b_rank)
            if has_literal:
                score += 0.050
        else:
            if b_rank is not None:
                score += w_bm25 / (k_rrf + b_rank)
                if b_rank == 1:
                    score += 0.014
                elif b_rank <= 3:
                    score += 0.006
            if v_rank is not None:
                score += w_vec / (k_rrf + v_rank)
                if v_rank == 1:
                    score += 0.012
                elif v_rank <= 3:
                    score += 0.005
            if has_literal:
                score += 0.018
            t_rank = truth_lane_rank.get(doc_id)
            if lane == "current" and doc_role == "truth-doc" and t_rank is not None:
                score += 1.35 / (20.0 + t_rank)
                if t_rank == 1:
                    score += 0.018
            elif lane == "history" and doc_role == "truth-doc" and t_rank is not None and t_rank <= 3:
                score += 0.45 / (35.0 + t_rank)

        snippet = make_snippet(p_text, args.query, max_len=190)
        decisions = json.loads(dec_j or "[]")
        artifacts = json.loads(art_j or "[]")

        results.append({
            "doc_id": doc_id,
            "source": source,
            "doc_role": doc_role,
            "project": project,
            "project_id": project_id,
            "isolated": bool(isolated),
            "title": title,
            "updated_at": updated_at,
            "summary": summary,
            "decisions": decisions[:3],
            "artifacts": artifacts[:5],
            "path": path,
            "lines": f"L{s_ln}-L{e_ln}",
            "link": link,
            "score": round(score, 5),
            "exact_literal": has_literal,
            "bm25_rank": b_rank,
            "vec_rank": v_rank,
            "vec_sim": round(vec_doc_sim[doc_id], 3) if doc_id in vec_doc_sim else None,
            "snippet": snippet,
        })

    results.sort(
        key=lambda x: (
            -x["score"],
            -(int(x["updated_at"].replace("-", "") or "0") if x["updated_at"][:4].isdigit() else 0),
            x["doc_id"],
        )
    )

    if do_rerank and api_key and lane != "identifier":
        results = rerank_candidates_gemini(api_key, args.query, results, model=ctx.gemini_rerank_model)

    ranked = results[:top_k]
    elapsed_ms = int((time.perf_counter() - t0) * 1000)

    if args.json:
        print(
            json.dumps(
                {
                    "query": safe_query_display,
                    "mode": args.mode,
                    "lane": lane,
                    "built_at": meta.get("built_at", ""),
                    "used_vector": used_vector,
                    "reranked": bool(do_rerank and api_key and lane != "identifier"),
                    "fallback": fallback_note,
                    "elapsed_ms": elapsed_ms,
                    "results": ranked,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    mode_desc = f"hybrid({embed_tag})" if used_vector else (fallback_note or "bm25-only")
    print(
        f"[HistoryRecall v3] query={safe_query_display!r} | lane={lane} | engine={mode_desc} | "
        f"hits={len(ranked)} | {elapsed_ms}ms (built={meta.get('built_at', 'n/a')})"
    )
    for i, item in enumerate(ranked, start=1):
        tags = [item["doc_role"]]
        if item["exact_literal"]:
            tags.append("exact")
        if item["vec_sim"] is not None:
            tags.append(f"sim={item['vec_sim']}")
        if item["isolated"]:
            tags.append("ISOLATED")
        tag_str = ", ".join(tags)
        print(f"\n{i}. [{item['updated_at'] or '----'}] [{item['project']}] ({tag_str}) {item['title']}")
        if item["summary"]:
            print(f"   Summary: {item['summary']}")
        if item["decisions"]:
            print(f"   Decisions: {' | '.join(item['decisions'][:2])}")
        print(f"   Evidence({item['lines']}): {item['snippet']}")
        print(f"   Doc: {item['path']}")
        if item["link"] and item["link"] != item["path"]:
            print(f"   Link: {item['link']}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Local hybrid search index v3 for AI sessions and truth docs.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    pb = sub.add_parser("build", help="Build or incrementally update v3 hybrid index")
    pb.add_argument("--config", type=Path, default=None, help="Path to config.json")
    pb.add_argument("--corpus-dir", type=Path, default=None)
    pb.add_argument("--index-dir", type=Path, default=None)
    pb.add_argument("--cloud-export-dir", type=Path, default=None)
    pb.add_argument("--backend", choices=["gemini", "ollama", "none"], default="gemini")
    pb.add_argument("--no-truth-docs", action="store_true")
    pb.add_argument("--no-cloud-export", action="store_true")
    pb.add_argument("--force", action="store_true", help="Force full re-parse and index rebuild")

    ps = sub.add_parser("search", help="Search v3 hybrid index and print compact Top-K evidence cards")
    ps.add_argument("query", help="Search query (identifier / Chinese / English / mixed)")
    ps.add_argument("--config", type=Path, default=None, help="Path to config.json")
    ps.add_argument("--index-dir", type=Path, default=None)
    ps.add_argument("--mode", choices=["auto", "bm25", "semantic"], default="auto")
    ps.add_argument("--lane", choices=["auto", "identifier", "current", "history"], default="auto")
    ps.add_argument("--scope", choices=["all", "sessions", "docs"], default="all")
    ps.add_argument("--project", default="", help="Project ID, directory name, or display name filter")
    ps.add_argument("--include-isolated", action="store_true", help="Include projects tagged `isolated: true`")
    ps.add_argument("--rerank", action="store_true", help="Apply lightweight Flash-Lite reranking over top candidates")
    ps.add_argument("--top-k", type=int, default=8)
    ps.add_argument("--json", action="store_true")

    args = parser.parse_args()
    cfg, base_dir = load_config(args.config)
    ctx = RuntimeContext(cfg, base_dir)
    if args.cmd == "build":
        return cmd_build(args, ctx)
    return cmd_search(args, ctx)


if __name__ == "__main__":
    raise SystemExit(main())
