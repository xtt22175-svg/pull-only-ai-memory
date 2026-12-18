#!/usr/bin/env python3
"""
sync_corpus.py (v3)
Read-only incremental exporter from local AI coding clients
(T3 Code, Antigravity, Codex CLI, Claude Code) into a sanitized, deduplicated
Markdown corpus for Pull-Only hybrid history recall.

Highlights:
- Strictly read-only against client databases (`?mode=ro` + `PRAGMA query_only = ON`).
- Source health & >30% sudden-drop circuit breaker prevents accidental history pruning.
- 6-class secret redaction before writing to disk or calling any cloud API.
- Config-driven privacy exclusions, canonical project IDs, and isolated project tagging.
- Optional semantic header card distillation via Gemini Flash-Lite (`thinkingBudget: 0`).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import glob
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from config_loader import expand_glob, expand_path, get_env_secret, load_config  # noqa: E402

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
    # HTTP Authorization headers (Bearer / Basic / Digest / Token)
    (re.compile(r"(?i)(Authorization\s*:\s*(?:Basic|Bearer|Digest|Token)\s+)([^\s'\"`,;]{6,})"), r"\1[REDACTED_AUTH]"),
    (re.compile(r"(?i)(Bearer\s+)([A-Za-z0-9\-._~+/]{16,}=*)"), r"\1[REDACTED_TOKEN]"),
    # HTTP Cookie / Set-Cookie headers
    (re.compile(r"(?im)^(\s*(?:Set-)?Cookie\s*:\s*)([^\r\n]+)$"), r"\1[REDACTED_COOKIE]"),
    (re.compile(r"(?i)((?:Set-)?Cookie\s*:\s*)([A-Za-z0-9_.%-]+=[^\s'\"`;]{4,})"), r"\1[REDACTED_COOKIE]"),
    # URL embedded credentials: scheme://user:pass@host
    (re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]{1,64}:)([^/\s@]{3,128})(@)"), r"\1[REDACTED]\3"),
    # JSON quoted secrets
    (
        re.compile(
            r'(?i)("(?:[a-z0-9_-]*?(?:api[_-]?key|secret(?:[_-]?key)?|token|password|passwd|pwd|client[_-]?secret|cookie))"\s*:\s*")([^"\r\n]{4,})(")'
        ),
        r"\1[REDACTED]\3",
    ),
    # CLI flags: --password / --api-key / --token / --secret
    (
        re.compile(
            r"(?i)((?:--password|--passwd|--api-key|--apikey|--[a-z0-9-]*token|--secret)(?:\s+|=)['\"]?)([^\s'\"`]{4,})"
        ),
        r"\1[REDACTED]",
    ),
    # Generic key-value assignments
    (
        re.compile(
            r"(?i)(\b(?:[a-z0-9_]*?(?:api[_-]?key|apikey|secret(?:[_-]?key)?|token|password|passwd|pwd))\s*[:=]\s*['\"]?)([^\s'\"`,;]{6,})"
        ),
        r"\1[REDACTED]",
    ),
    # Chinese credential labels
    (
        re.compile(
            r"((?:密码|口令|密钥|私钥|访问令牌|授权码|管理员Key)\s*[：:=]\s*['\"]?)([^\s'\"`，,；;]{4,})"
        ),
        r"\1[REDACTED]",
    ),
    (re.compile(r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=]{100,}"), "[REDACTED_BASE64_IMAGE]"),
]

SYSTEM_BLOCK_RE = re.compile(
    r"<(?:SYSTEM_MESSAGE|environment_context|INSTRUCTIONS|user_rules|skills)>[\s\S]*?</(?:SYSTEM_MESSAGE|environment_context|INSTRUCTIONS|user_rules|skills)>",
    re.IGNORECASE,
)


def parse_project_rules(cfg: dict[str, Any]) -> list[tuple[str, str, bool, tuple[str, ...]]]:
    rules: list[tuple[str, str, bool, tuple[str, ...]]] = []
    for item in (cfg.get("projects") or {}).get("rules") or []:
        pid = str(item.get("id") or "").strip()
        dname = str(item.get("name") or pid).strip()
        iso = bool(item.get("isolated", False))
        toks = tuple(str(t).strip().lower() for t in (item.get("match_tokens") or []) if str(t).strip())
        if pid and toks:
            rules.append((pid, dname, iso, toks))
    return rules


def resolve_project_meta(
    raw_project: str,
    workspace: str,
    title: str,
    project_rules: list[tuple[str, str, bool, tuple[str, ...]]],
    projects_root: Path | None = None,
) -> tuple[str, str, bool]:
    """Return (project_id, canonical_display_name, isolated)."""
    p_low = (raw_project or "").lower().strip()
    w_low = urllib.parse.unquote(workspace or "").lower().replace("\\", "/")
    t_low = (title or "").lower()

    primary_hay = f"{p_low} {w_low}"
    for pid, dname, iso, toks in project_rules:
        if any(tok in primary_hay for tok in toks):
            return pid, dname, iso

    # Secondary check on title for isolated projects (fail-safe isolation)
    for pid, dname, iso, toks in project_rules:
        if iso and any(tok in t_low for tok in toks):
            return pid, dname, True

    if projects_root is not None:
        root_norm = str(projects_root).lower().replace("\\", "/").rstrip("/")
        if root_norm and w_low.rstrip("/") == root_norm:
            return "root-workspace", "Workspace Root", False

    if p_low in ("", "no project", "general", "codex", "antigravity", "claudecode"):
        return "general", raw_project or "General", False

    slug = re.sub(r"[^a-z0-9_-]+", "-", p_low).strip("-")[:48] or "general"
    return slug, raw_project or "General", False


def redact_text(text: str) -> str:
    if not text:
        return ""
    out = SYSTEM_BLOCK_RE.sub("", text)
    for pat, repl in REDACT_PATTERNS:
        out = pat.sub(repl, out)
    out = re.sub(r"\n{4,}", "\n\n\n", out)
    return out.strip()


def redact_inline(text: str, max_len: int = 160) -> str:
    clean = re.sub(r"\s+", " ", redact_text(text)).strip()
    return clean[:max_len]


def normalize_path_text(raw: str) -> str:
    if not raw:
        return ""
    decoded = urllib.parse.unquote(raw)
    pieces = [decoded]
    for cand in re.findall(r"(?:file:///|[A-Za-z]:[/\\]|/[^\s\"'<>|,;]+)[^\s\"'<>|,;]*", decoded):
        local = cand
        if local.lower().startswith("file:///"):
            local = local[8:]
        try:
            if os.path.exists(local):
                pieces.append(os.path.realpath(local))
        except OSError:
            pass
    return " ".join(pieces).lower()


def is_excluded(project: str, workspace: str, title: str, excludes: list[str]) -> bool:
    if not excludes:
        return False
    hay = f"{normalize_path_text(project)} {normalize_path_text(workspace)} {normalize_path_text(title)}"
    return any(p in hay for p in excludes)


def trim_long_turn(text: str, max_chars: int = 32000) -> str:
    """Cap extreme >32KB raw terminal dumps while preserving 20KB head + 10KB tail."""
    text = text.strip()
    if len(text) <= max_chars:
        return text
    head = text[:20000].rstrip()
    tail = text[-10000:].lstrip()
    omitted = len(text) - 30000
    return f"{head}\n\n... [omitted {omitted} chars from oversized single turn] ...\n\n{tail}"


def safe_filename(raw_id: str) -> str:
    s = re.sub(r"[^0-9A-Za-z._-]+", "_", raw_id).strip("_")
    if len(s) > 96:
        h = hashlib.sha1(raw_id.encode("utf-8")).hexdigest()[:10]
        s = f"{s[:80]}_{h}"
    return s or "unknown"


def fmt_date(raw: Any) -> str:
    if not raw:
        return ""
    if isinstance(raw, (int, float)):
        ts = raw / 1000.0 if raw > 1e12 else float(raw)
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().strftime("%Y-%m-%d")
        except Exception:
            return ""
    s = str(raw).strip()
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", s)
    return m.group(1) if m else s[:10]


def fmt_dt(raw: Any) -> str:
    if not raw:
        return ""
    if isinstance(raw, (int, float)):
        ts = raw / 1000.0 if raw > 1e12 else float(raw)
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
        except Exception:
            return ""
    s = str(raw).strip()
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})", s)
    return f"{m.group(1)} {m.group(2)}" if m else s[:16]


def yaml_quote(val: str) -> str:
    s = (val or "").replace("\\", "\\\\").replace('"', '\\"').replace("\r", " ").replace("\n", " ").strip()
    return f'"{s}"'


def extract_content_blocks(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("type", "") in ("text", "input_text", "output_text"):
                    t = item.get("text") or item.get("content") or ""
                    if isinstance(t, str) and t.strip():
                        parts.append(t)
        return "\n".join(parts)
    if isinstance(content, dict):
        t = content.get("text") or content.get("content")
        if isinstance(t, str):
            return t
    return ""


def _sqlite_ro_uri(db_path: Path) -> str:
    p = str(db_path.resolve()).replace("\\", "/")
    if not p.startswith("/"):
        p = "/" + p
    return f"file:{p}?mode=ro"


# ---- Source 1: T3 Code (Read-Only SQLite) ----
def load_t3_sessions(
    t3_cfg: dict[str, Any],
    base_dir: Path,
    corpus_dir: Path,
    excludes: list[str],
    project_rules: list[tuple[str, str, bool, tuple[str, ...]]],
    projects_root: Path | None,
) -> tuple[list[dict[str, Any]], set[str], set[str], int, bool]:
    sessions: list[dict[str, Any]] = []
    valid_codex_ids: set[str] = set()
    valid_agy_ids: set[str] = set()
    excluded_count = 0

    if not t3_cfg.get("enabled", True):
        return sessions, valid_codex_ids, valid_agy_ids, excluded_count, False

    db_path = expand_path(t3_cfg.get("db_path", ""), base_dir)
    env_id = str(t3_cfg.get("env_id") or "").strip()

    if not db_path.exists() or not db_path.is_file():
        return sessions, valid_codex_ids, valid_agy_ids, excluded_count, False

    uri = _sqlite_ro_uri(db_path)
    con = None
    for attempt in range(3):
        try:
            con = sqlite3.connect(uri, uri=True, timeout=3.0)
            con.execute("PRAGMA query_only = ON;")
            break
        except sqlite3.OperationalError:
            if attempt == 2:
                print(f"[WARN] T3 DB busy ({db_path}); skipping T3 sync this run.", file=sys.stderr)
                return sessions, valid_codex_ids, valid_agy_ids, excluded_count, False
            time.sleep(0.5)

    assert con is not None
    try:
        projects: dict[str, tuple[str, str]] = {}
        for pid, ptitle, wroot in con.execute(
            "SELECT project_id, title, workspace_root FROM projection_projects"
        ):
            projects[pid] = (ptitle or "", wroot or "")

        threads = con.execute(
            """
            SELECT thread_id, project_id, title, default_provider, created_at, updated_at, archived_at
            FROM orchestration_v2_projection_threads
            WHERE deleted_at IS NULL
            ORDER BY updated_at DESC
            """
        ).fetchall()

        msgs_by_thread: dict[str, list[tuple[str, str, str]]] = {}
        for tid, role, created_at, search_text, payload_json in con.execute(
            """
            SELECT thread_id, role, created_at, search_text, payload_json
            FROM orchestration_v2_projection_messages
            WHERE role IN ('user', 'assistant')
            ORDER BY thread_id, created_at ASC, rowid ASC
            """
        ):
            text = (search_text or "").strip()
            if not text and payload_json:
                try:
                    p = json.loads(payload_json)
                    text = extract_content_blocks(p.get("text") or p.get("content") or p.get("parts") or "")
                except Exception:
                    text = ""
            if text:
                msgs_by_thread.setdefault(tid, []).append((role, fmt_dt(created_at), text))
    except Exception as e:
        print(f"[WARN] T3 read failed: {e}", file=sys.stderr)
        return sessions, valid_codex_ids, valid_agy_ids, excluded_count, False
    finally:
        con.close()

    for tid, pid, title, provider, created_at, updated_at, archived_at in threads:
        ptitle_raw, wroot = projects.get(pid or "", ("No project", ""))
        if is_excluded(ptitle_raw, wroot, title or "", excludes):
            excluded_count += 1
            if tid.startswith("import:codex:"):
                valid_codex_ids.add(tid.split("import:codex:", 1)[1])
            elif tid.startswith("import:antigravity:"):
                valid_agy_ids.add(tid.split("import:antigravity:", 1)[1])
            continue

        turns = msgs_by_thread.get(tid, [])
        clean_turns: list[tuple[str, str, str]] = []
        for role, dt, raw_text in turns:
            cleaned = trim_long_turn(redact_text(raw_text))
            if cleaned:
                clean_turns.append((role, dt, cleaned))

        if not clean_turns:
            continue

        if tid.startswith("import:codex:"):
            valid_codex_ids.add(tid.split("import:codex:", 1)[1])
        elif tid.startswith("import:antigravity:"):
            valid_agy_ids.add(tid.split("import:antigravity:", 1)[1])

        clean_title = redact_inline(title or "Untitled T3 Thread", 140)
        raw_proj = redact_inline(ptitle_raw or "No project", 80)
        proj_id, _, isolated = resolve_project_meta(raw_proj, wroot, clean_title, project_rules, projects_root)
        out_md = corpus_dir / "t3" / f"{safe_filename(tid)}.md"
        link = f"t3-thread://v2/{env_id}/{tid}" if env_id else f"file:///{str(out_md.resolve()).replace(chr(92), '/')}"

        sessions.append({
            "source": "t3-code",
            "subdir": "t3",
            "doc_id": f"t3:{tid}",
            "thread_id": tid,
            "t3_link": link,
            "project": raw_proj,
            "project_id": proj_id,
            "isolated": isolated,
            "workspace": wroot,
            "provider": provider or "",
            "title": clean_title,
            "created_at": fmt_date(created_at),
            "updated_at": fmt_date(updated_at or created_at),
            "archived": bool(archived_at),
            "turns": clean_turns,
        })

    return sessions, valid_codex_ids, valid_agy_ids, excluded_count, True


# ---- Source 2: Codex CLI JSONL ----
def load_codex_sessions(
    codex_cfg: dict[str, Any],
    base_dir: Path,
    imported_ids: set[str],
    excludes: list[str],
    project_rules: list[tuple[str, str, bool, tuple[str, ...]]],
    projects_root: Path | None,
) -> tuple[list[dict[str, Any]], int, bool]:
    sessions: list[dict[str, Any]] = []
    excluded_count = 0
    had_read_error = False

    if not codex_cfg.get("enabled", True):
        return sessions, excluded_count, False

    pattern = expand_glob(codex_cfg.get("sessions_glob", ""), base_dir)
    if not pattern:
        return sessions, excluded_count, False

    matched_files = sorted(glob.glob(pattern, recursive=True))
    for fpath in matched_files:
        p = Path(fpath)
        if not p.is_file():
            had_read_error = True
            continue
        session_id = p.stem
        cwd = ""
        created_at = ""
        turns: list[tuple[str, str, str]] = []

        try:
            with p.open("r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    otype = obj.get("type")
                    payload = obj.get("payload") or {}
                    ts = obj.get("timestamp")
                    if otype == "session_meta":
                        session_id = payload.get("session_id") or payload.get("id") or session_id
                        cwd = payload.get("cwd") or cwd
                        created_at = created_at or fmt_date(payload.get("timestamp") or ts)
                    elif otype == "response_item" and payload.get("type") == "message":
                        role = payload.get("role")
                        if role in ("user", "assistant"):
                            raw = extract_content_blocks(payload.get("content"))
                            cleaned = trim_long_turn(redact_text(raw))
                            if cleaned and not cleaned.startswith("# AGENTS.md"):
                                turns.append((role, fmt_dt(ts), cleaned))
        except OSError:
            had_read_error = True
            continue

        if session_id in imported_ids or not turns:
            continue

        title = ""
        for role, _, txt in turns:
            if role == "user":
                first_line = txt.splitlines()[0].strip()
                if first_line:
                    title = first_line[:100]
                    break
        title = redact_inline(title or f"Codex Session {session_id[:12]}", 140)
        proj = redact_inline(Path(cwd).name if cwd else "Codex", 80)

        if is_excluded(proj, cwd, title, excludes):
            excluded_count += 1
            continue

        proj_id, _, isolated = resolve_project_meta(proj, cwd, title, project_rules, projects_root)
        mtime = p.stat().st_mtime
        sessions.append({
            "source": "codex",
            "subdir": "codex",
            "doc_id": f"codex:{session_id}",
            "thread_id": session_id,
            "t3_link": f"codex://threads/{session_id}",
            "project": proj,
            "project_id": proj_id,
            "isolated": isolated,
            "workspace": cwd,
            "provider": "codex",
            "title": title,
            "created_at": created_at or fmt_date(mtime),
            "updated_at": fmt_date(mtime),
            "archived": False,
            "turns": turns,
        })

    return sessions, excluded_count, (not had_read_error)


# ---- Source 3: Claude Code JSONL ----
def load_claude_sessions(
    claude_cfg: dict[str, Any],
    base_dir: Path,
    excludes: list[str],
    corpus_dir: Path,
    project_rules: list[tuple[str, str, bool, tuple[str, ...]]],
    projects_root: Path | None,
) -> tuple[list[dict[str, Any]], int, bool]:
    best_by_id: dict[str, dict[str, Any]] = {}
    excluded_count = 0
    had_read_error = False

    if not claude_cfg.get("enabled", True):
        return [], excluded_count, False

    files: list[str] = []
    for raw_pat in claude_cfg.get("sessions_globs") or []:
        pat = expand_glob(raw_pat, base_dir)
        if pat:
            files.extend(glob.glob(pat, recursive=True))

    for fpath in sorted(set(files)):
        p = Path(fpath)
        if not p.is_file():
            had_read_error = True
            continue
        session_id = p.stem
        custom_title = ""
        cwd = ""
        created_at = ""
        turns: list[tuple[str, str, str]] = []

        try:
            with p.open("r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if obj.get("isSidechain"):
                        continue
                    session_id = obj.get("sessionId") or session_id
                    cwd = obj.get("cwd") or cwd
                    otype = obj.get("type")
                    ts = obj.get("timestamp")
                    if otype == "custom-title" and obj.get("customTitle"):
                        custom_title = str(obj["customTitle"]).strip()
                    elif otype in ("user", "assistant"):
                        created_at = created_at or fmt_date(ts)
                        msg = obj.get("message") or {}
                        raw = extract_content_blocks(msg.get("content"))
                        cleaned = trim_long_turn(redact_text(raw))
                        if cleaned:
                            turns.append((otype, fmt_dt(ts), cleaned))
        except OSError:
            had_read_error = True
            continue

        if not turns:
            continue

        title = custom_title
        if not title:
            for role, _, txt in turns:
                if role == "user":
                    title = txt.splitlines()[0].strip()[:100]
                    break
        title = redact_inline(title or f"Claude Session {session_id[:12]}", 140)
        proj = redact_inline(Path(cwd).name if cwd else "ClaudeCode", 80)

        if is_excluded(proj, cwd, title, excludes):
            excluded_count += 1
            best_by_id.pop(session_id, None)
            continue

        proj_id, _, isolated = resolve_project_meta(proj, cwd, title, project_rules, projects_root)
        mtime = p.stat().st_mtime
        out_md = corpus_dir / "claude" / f"{safe_filename(session_id)}.md"
        cand = {
            "source": "claude-code",
            "subdir": "claude",
            "doc_id": f"claude:{session_id}",
            "thread_id": session_id,
            "t3_link": f"file:///{str(out_md.resolve()).replace(chr(92), '/')}",
            "project": proj,
            "project_id": proj_id,
            "isolated": isolated,
            "workspace": cwd,
            "provider": "claude",
            "title": title,
            "created_at": created_at or fmt_date(mtime),
            "updated_at": fmt_date(mtime),
            "archived": False,
            "turns": turns,
        }
        prev = best_by_id.get(session_id)
        if prev is None or len(turns) > len(prev["turns"]):
            best_by_id[session_id] = cand

    return list(best_by_id.values()), excluded_count, (not had_read_error)


# ---- Source 4: Standalone Antigravity Sessions ----
def load_agy_sessions(
    agy_cfg: dict[str, Any],
    base_dir: Path,
    imported_ids: set[str],
    excludes: list[str],
    project_rules: list[tuple[str, str, bool, tuple[str, ...]]],
    projects_root: Path | None,
) -> tuple[list[dict[str, Any]], int, bool]:
    sessions: list[dict[str, Any]] = []
    excluded_count = 0

    if not agy_cfg.get("enabled", True):
        return sessions, excluded_count, False

    summaries_db = expand_path(agy_cfg.get("summaries_db", ""), base_dir)
    brain_glob = expand_glob(agy_cfg.get("brain_glob", ""), base_dir)
    if not summaries_db.exists() or not summaries_db.is_file() or not brain_glob:
        return sessions, excluded_count, False

    meta_map: dict[str, dict[str, Any]] = {}
    try:
        con = sqlite3.connect(_sqlite_ro_uri(summaries_db), uri=True, timeout=3.0)
        con.execute("PRAGMA query_only = ON;")
        for cid, title, preview, lmt, wuris in con.execute(
            "SELECT conversation_id, title, preview, last_modified_time, workspace_uris FROM conversation_summaries"
        ):
            meta_map[cid] = {
                "title": title or "",
                "preview": preview or "",
                "last_modified_time": lmt,
                "workspace_uris": wuris or "",
            }
        con.close()
    except Exception as e:
        print(f"[WARN] Antigravity summaries DB unreadable ({e}); failing closed for AGY.", file=sys.stderr)
        return sessions, excluded_count, False

    had_read_error = False
    for fpath in sorted(glob.glob(brain_glob)):
        p = Path(fpath)
        if not p.is_file():
            had_read_error = True
            continue
        cid = p.parents[2].name
        if cid in imported_ids:
            continue

        meta = meta_map.get(cid)
        if meta is None:
            continue

        wuri = str(meta.get("workspace_uris") or "")
        title_raw = str(meta.get("title") or "").strip()

        turns: list[tuple[str, str, str]] = []
        created_at = ""
        try:
            with p.open("r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    otype = obj.get("type") or ""
                    src = obj.get("source") or ""
                    ts = obj.get("created_at")
                    if otype in ("USER_INPUT", "USER_MESSAGE") or src == "USER":
                        raw = extract_content_blocks(obj.get("content") or obj.get("text") or "")
                        cleaned = trim_long_turn(redact_text(raw))
                        if cleaned:
                            created_at = created_at or fmt_date(ts)
                            turns.append(("user", fmt_dt(ts), cleaned))
                    elif otype == "PLANNER_RESPONSE":
                        raw = extract_content_blocks(obj.get("response") or obj.get("content") or "")
                        cleaned = trim_long_turn(redact_text(raw))
                        if cleaned:
                            turns.append(("assistant", fmt_dt(ts), cleaned))
        except OSError:
            had_read_error = True
            continue

        if not turns and meta.get("preview"):
            turns.append(("assistant", fmt_date(meta.get("last_modified_time")), redact_text(str(meta["preview"]))))
        if not turns:
            continue

        if not title_raw:
            title_raw = turns[0][2].splitlines()[0].strip()[:100]
        title = redact_inline(title_raw or f"Antigravity {cid[:12]}", 140)

        if is_excluded("Antigravity", wuri, title, excludes):
            excluded_count += 1
            continue

        proj_id, _, isolated = resolve_project_meta("Antigravity", wuri, title, project_rules, projects_root)
        mtime = p.stat().st_mtime
        sessions.append({
            "source": "antigravity",
            "subdir": "agy",
            "doc_id": f"agy:{cid}",
            "thread_id": cid,
            "t3_link": f"conversation://{cid}",
            "project": "Antigravity",
            "project_id": proj_id,
            "isolated": isolated,
            "workspace": wuri,
            "provider": "antigravity",
            "title": title,
            "created_at": created_at or fmt_date(mtime),
            "updated_at": fmt_date(mtime),
            "archived": False,
            "turns": turns,
        })

    return sessions, excluded_count, (not had_read_error)


# ---- Optional Semantic Header Summarizer (Google Gemini API) ----
SUMMARY_PROMPT_TEMPLATE = """You are a local engineering archivist. Distill this sanitized AI session transcript into a compact, high-signal JSON retrieval card for future lookup.

Output STRICT valid JSON (no markdown code fence) with exactly 4 fields:
- "summary": string (1-2 concise sentences, <= 90 chars in the session's primary language) stating the core problem and final outcome/decision.
- "decisions": string[] (up to 3 items, <= 50 chars each) recording final adopted solutions/parameters and explicitly rejected dead ends (empty array if none).
- "keywords": string[] (6-12 bilingual search keywords covering tool names, error codes, synonyms, and technical terms).
- "artifacts": string[] (up to 5 key file paths, script names, or config identifiers; empty array if none).

Session Title: {title}
Project: {project}
Excerpt:
{excerpt}
"""


def build_excerpt_for_summary(turns: list[tuple[str, str, str]], max_chars: int = 6500) -> str:
    if len(turns) <= 5:
        per = max(800, max_chars // max(1, len(turns)))
        return redact_text("\n\n".join(f"[{r.upper()}] {txt[:per]}" for r, _, txt in turns)[:max_chars])

    tail_budget = int(max_chars * 0.55)
    head_budget = max_chars - tail_budget - 80

    head_turns = turns[:2]
    tail_turns = turns[-3:]

    def _pack(group: list[tuple[str, str, str]], budget: int, prefer_tail: bool) -> list[str]:
        per = max(500, budget // len(group))
        out: list[str] = []
        rem = budget
        for role, _, txt in group:
            take = min(per, rem)
            if take <= 100:
                break
            body = txt[-take:] if (prefer_tail and len(txt) > take) else txt[:take]
            piece = f"[{role.upper()}] {body}"
            out.append(piece)
            rem -= len(piece)
        return out

    head_parts = _pack(head_turns, head_budget, prefer_tail=False)
    tail_parts = _pack(tail_turns, tail_budget, prefer_tail=True)
    omitted = len(turns) - 5
    return redact_text("\n\n".join(head_parts + [f"... [omitted {omitted} intermediate turns] ..."] + tail_parts))


def summarize_with_gemini(
    client: Any,
    api_key: str,
    model: str,
    title: str,
    project: str,
    turns: list[tuple[str, str, str]],
) -> dict[str, Any] | None:
    excerpt = build_excerpt_for_summary(turns)
    prompt = redact_text(
        SUMMARY_PROMPT_TEMPLATE.format(
            title=redact_inline(title),
            project=redact_inline(project),
            excerpt=excerpt,
        )
    )
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

    gen_cfg: dict[str, Any] = {
        "temperature": 0.1,
        "maxOutputTokens": 600,
        "responseMimeType": "application/json",
        "thinkingConfig": {"thinkingBudget": 0},
    }

    for attempt in range(3):
        try:
            r = client.post(
                url,
                headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                json={"contents": [{"parts": [{"text": prompt}]}], "generationConfig": gen_cfg},
                timeout=35.0,
            )
            if r.status_code == 400 and "thinkingConfig" in gen_cfg:
                gen_cfg = {k: v for k, v in gen_cfg.items() if k != "thinkingConfig"}
                continue
            if r.status_code == 200:
                data = r.json()
                cands = data.get("candidates") or []
                if not cands:
                    return None
                parts = (cands[0].get("content") or {}).get("parts") or []
                raw_text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
                raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.DOTALL).strip()
                parsed = json.loads(raw_text)
                if isinstance(parsed, dict) and parsed.get("summary"):
                    return {
                        "summary": redact_inline(str(parsed.get("summary", "")), 240),
                        "decisions": [redact_inline(str(x), 140) for x in (parsed.get("decisions") or [])[:4] if str(x).strip()],
                        "keywords": [redact_inline(str(x), 50) for x in (parsed.get("keywords") or [])[:14] if str(x).strip()],
                        "artifacts": [redact_inline(str(x), 140) for x in (parsed.get("artifacts") or [])[:6] if str(x).strip()],
                    }
                return None
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(1.5 * (attempt + 1))
                continue
            return None
        except Exception:
            time.sleep(1.0 * (attempt + 1))
    return None


def compute_turns_hash(sess: dict[str, Any]) -> str:
    h = hashlib.sha256()
    h.update(
        f"v3|{sess['title']}|{sess['project']}|{sess.get('project_id','')}|{sess.get('isolated',False)}|"
        f"{sess.get('archived',False)}|{sess.get('updated_at','')}|{sess.get('t3_link','')}\n".encode("utf-8")
    )
    for role, _, txt in sess["turns"]:
        h.update(f"{role}:{txt}\n".encode("utf-8"))
    return h.hexdigest()[:16]


def render_markdown(sess: dict[str, Any], card: dict[str, Any] | None) -> str:
    summary_line = (card or {}).get("summary", "")
    keywords = (card or {}).get("keywords", []) or []
    decisions = (card or {}).get("decisions", []) or []
    artifacts = (card or {}).get("artifacts", []) or []

    lines = [
        "---",
        f"doc_id: {yaml_quote(sess['doc_id'])}",
        f"source: {yaml_quote(sess['source'])}",
        f"thread_id: {yaml_quote(sess['thread_id'])}",
        f"t3_link: {yaml_quote(sess['t3_link'])}",
        f"project: {yaml_quote(sess['project'])}",
        f"project_id: {yaml_quote(sess.get('project_id', 'general'))}",
        f"isolated: {'true' if sess.get('isolated') else 'false'}",
        f"title: {yaml_quote(sess['title'])}",
        f"created_at: {yaml_quote(sess['created_at'])}",
        f"updated_at: {yaml_quote(sess['updated_at'])}",
        f"archived: {'true' if sess['archived'] else 'false'}",
        f"summary: {yaml_quote(summary_line)}",
        f"decisions: {json.dumps(decisions, ensure_ascii=False)}",
        f"artifacts: {json.dumps(artifacts, ensure_ascii=False)}",
        f"keywords: {json.dumps(keywords, ensure_ascii=False)}",
        "---",
        "",
        f"# {sess['title']}",
        "",
    ]

    if card and summary_line:
        lines.append("## 语义摘要卡片")
        lines.append(f"- **核心结论**：{summary_line}")
        if decisions:
            lines.append("- **关键决策与避坑**：")
            for d in decisions:
                lines.append(f"  - {d}")
        if keywords:
            lines.append(f"- **双语关键词**：{', '.join(keywords)}")
        if artifacts:
            lines.append(f"- **关联资产**：{', '.join(artifacts)}")
        lines.append("")

    lines.append("## 对话记录")
    lines.append("")
    turns = sess["turns"]
    if len(turns) > 250:
        turns_to_write = (
            turns[:25]
            + [("note", "", f"[omitted {len(turns) - 225} middle turns from oversized session]")]
            + turns[-200:]
        )
    else:
        turns_to_write = turns

    for role, dt, txt in turns_to_write:
        if role == "note":
            lines.append(f"> {txt}")
            lines.append("")
            continue
        heading = "User" if role == "user" else "Assistant"
        ts_part = f" ({dt})" if dt else ""
        lines.append(f"### {heading}{ts_part}")
        lines.append(txt)
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Incrementally sync local AI sessions into a sanitized Markdown corpus (v3)."
    )
    parser.add_argument("--config", type=Path, default=None, help="Path to config.json")
    parser.add_argument("--corpus-dir", type=Path, default=None)
    parser.add_argument("--summarize", action="store_true", help="Generate/update semantic header cards via Gemini API")
    parser.add_argument("--summary-model", default="")
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Limit sessions exported (requires --dry-run or non-default --corpus-dir)",
    )
    parser.add_argument("--full", action="store_true", help="Rewrite Markdown files while keeping cached summary cards")
    parser.add_argument("--dry-run", action="store_true", help="Scan and report counts without writing files or calling API")
    parser.add_argument("--allow-mass-prune", action="store_true", help="Allow pruning even when a source drops by >30%")
    parser.add_argument("--exclude-project", action="append", default=[], help="Extra project/path substrings to exclude")
    args = parser.parse_args()

    cfg, base_dir = load_config(args.config)
    default_corpus_dir = expand_path(cfg["paths"]["corpus_dir"], base_dir)
    corpus_dir: Path = args.corpus_dir.expanduser() if args.corpus_dir else default_corpus_dir

    projects_root_raw = str((cfg.get("paths") or {}).get("projects_root") or "").strip()
    projects_root = expand_path(projects_root_raw, base_dir) if projects_root_raw else None
    project_rules = parse_project_rules(cfg)

    summary_model = args.summary_model or str((cfg.get("models") or {}).get("summary_model") or "gemini-3.1-flash-lite")

    if args.limit > 0 and not args.dry_run and corpus_dir.resolve() == default_corpus_dir.resolve():
        print("[ERROR] --limit on the production corpus dir is blocked unless --dry-run is set.", file=sys.stderr)
        return 2

    cfg_excludes = [str(x).lower() for x in ((cfg.get("privacy") or {}).get("exclude_patterns") or []) if str(x).strip()]
    excludes = cfg_excludes + [x.lower() for x in args.exclude_project]

    clients_cfg = cfg.get("clients") or {}
    t3_list, imported_codex, imported_agy, ex_t3, ok_t3 = load_t3_sessions(
        clients_cfg.get("t3_code") or {}, base_dir, corpus_dir, excludes, project_rules, projects_root
    )
    codex_list, ex_codex, ok_codex = load_codex_sessions(
        clients_cfg.get("codex") or {}, base_dir, imported_codex, excludes, project_rules, projects_root
    )
    claude_list, ex_claude, ok_claude = load_claude_sessions(
        clients_cfg.get("claude_code") or {}, base_dir, excludes, corpus_dir, project_rules, projects_root
    )
    agy_list, ex_agy, ok_agy = load_agy_sessions(
        clients_cfg.get("antigravity") or {}, base_dir, imported_agy, excludes, project_rules, projects_root
    )

    all_sessions = t3_list + agy_list + codex_list + claude_list
    all_sessions.sort(key=lambda s: s.get("updated_at") or "", reverse=True)
    if args.limit > 0:
        all_sessions = all_sessions[: args.limit]

    total_excluded = ex_t3 + ex_codex + ex_claude + ex_agy
    isolated_count = sum(1 for s in all_sessions if s.get("isolated"))
    print(
        f"[SCAN] total={len(all_sessions)} (t3={len(t3_list)}, agy={len(agy_list)}, "
        f"codex={len(codex_list)}, claude={len(claude_list)}) | isolated={isolated_count} | privacy_excluded={total_excluded}"
    )

    if args.dry_run:
        return 0

    corpus_dir.mkdir(parents=True, exist_ok=True)
    state_path = corpus_dir / ".sync-state.json"

    state: dict[str, Any] = {}
    if state_path.exists():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            state = {}

    api_key = ""
    if args.summarize:
        api_key = get_env_secret("GEMINI_API_KEY")
        if not api_key:
            print("[WARN] GEMINI_API_KEY not found; skipping --summarize.", file=sys.stderr)
            args.summarize = False

    to_write: list[tuple[dict[str, Any], str, Path, dict[str, Any] | None, bool]] = []
    active_doc_ids: set[str] = set()
    active_paths: set[Path] = set()
    skipped = 0

    for sess in all_sessions:
        doc_id = sess["doc_id"]
        content_hash = compute_turns_hash(sess)
        out_path = corpus_dir / sess["subdir"] / f"{safe_filename(sess['thread_id'])}.md"
        active_doc_ids.add(doc_id)
        active_paths.add(out_path.resolve())

        prev = state.get(doc_id) or {}
        same_content = prev.get("hash") == content_hash
        same_revision = bool(prev.get("card")) and (
            same_content
            or (prev.get("updated_at") == sess["updated_at"] and prev.get("turn_count", len(sess["turns"])) == len(sess["turns"]))
        )
        prev_card = prev.get("card") if same_revision else None
        if prev_card:
            prev_card = {
                "summary": redact_inline(str(prev_card.get("summary", "")), 240),
                "decisions": [redact_inline(str(x), 140) for x in (prev_card.get("decisions") or []) if str(x).strip()],
                "keywords": [redact_inline(str(x), 50) for x in (prev_card.get("keywords") or []) if str(x).strip()],
                "artifacts": [redact_inline(str(x), 140) for x in (prev_card.get("artifacts") or []) if str(x).strip()],
            }

        need_summary = bool(args.summarize and not prev_card)

        if (
            not args.full
            and same_content
            and prev.get("schema") == "v3"
            and out_path.exists()
            and not need_summary
        ):
            skipped += 1
            continue

        to_write.append((sess, content_hash, out_path, prev_card, need_summary))

    need_sum_items = [item for item in to_write if item[4]]
    cards_map: dict[str, dict[str, Any] | None] = {}
    sum_ok = 0
    sum_fail = 0

    if need_sum_items and api_key:
        import httpx

        print(f"[SUMMARIZE] generating semantic header cards for {len(need_sum_items)} sessions via {summary_model} ...")
        with httpx.Client() as client:
            def _worker(item: tuple[dict[str, Any], str, Path, dict[str, Any] | None, bool]) -> tuple[str, dict[str, Any] | None]:
                sess = item[0]
                card = summarize_with_gemini(client, api_key, summary_model, sess["title"], sess["project"], sess["turns"])
                return sess["doc_id"], card

            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
                futs = [pool.submit(_worker, item) for item in need_sum_items]
                done = 0
                for fut in concurrent.futures.as_completed(futs):
                    doc_id, card = fut.result()
                    cards_map[doc_id] = card
                    if card:
                        sum_ok += 1
                    else:
                        sum_fail += 1
                    done += 1
                    if done % 50 == 0 or done == len(need_sum_items):
                        print(f"  progress: {done}/{len(need_sum_items)} (ok={sum_ok}, fail={sum_fail})")

    prev_counts_by_prefix = {
        "t3:": sum(1 for k in state if k.startswith("t3:")),
        "agy:": sum(1 for k in state if k.startswith("agy:")),
        "codex:": sum(1 for k in state if k.startswith("codex:")),
        "claude:": sum(1 for k in state if k.startswith("claude:")),
    }

    written = 0
    for sess, content_hash, out_path, prev_card, need_summary in to_write:
        doc_id = sess["doc_id"]
        card = cards_map.get(doc_id) if need_summary else prev_card
        md_text = render_markdown(sess, card)
        atomic_write_text(out_path, md_text)
        state[doc_id] = {
            "schema": "v3",
            "hash": content_hash,
            "path": str(out_path),
            "updated_at": sess["updated_at"],
            "project_id": sess.get("project_id", "general"),
            "isolated": bool(sess.get("isolated")),
            "turn_count": len(sess["turns"]),
            "card": card,
        }
        written += 1

    # Prune stale/deleted/newly-excluded files ONLY on healthy scans passing the >30% drop guard
    pruned = 0
    if args.limit == 0:
        source_checks = [
            ("t3:", "t3", ok_t3, len(t3_list)),
            ("agy:", "agy", ok_agy, len(agy_list)),
            ("codex:", "codex", ok_codex, len(codex_list)),
            ("claude:", "claude", ok_claude, len(claude_list)),
        ]
        for prefix, subdir, is_healthy, curr_cnt in source_checks:
            if not is_healthy:
                continue
            prev_cnt = prev_counts_by_prefix.get(prefix, 0)
            if not args.allow_mass_prune and prev_cnt >= 5 and curr_cnt < int(prev_cnt * 0.7):
                print(
                    f"[WARN] Mass drop guard triggered for {prefix} ({prev_cnt} -> {curr_cnt}); skipping prune.",
                    file=sys.stderr,
                )
                continue

            sub_root = (corpus_dir / subdir).resolve()
            for doc_id in list(state.keys()):
                if doc_id.startswith(prefix) and doc_id not in active_doc_ids:
                    raw_old = state[doc_id].get("path", "")
                    if raw_old:
                        old_path = Path(raw_old)
                        try:
                            if old_path.exists() and old_path.resolve().is_relative_to(sub_root):
                                old_path.unlink()
                                pruned += 1
                        except OSError:
                            pass
                    del state[doc_id]
            if sub_root.exists():
                for md in sub_root.glob("*.md"):
                    try:
                        if md.resolve() not in active_paths:
                            md.unlink()
                            pruned += 1
                    except OSError:
                        pass

    atomic_write_text(state_path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    print(
        f"[DONE] written={written}, skipped_unchanged={skipped}, pruned_stale={pruned}, "
        f"summarized_ok={sum_ok}, summarized_fail={sum_fail}, corpus={corpus_dir}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
