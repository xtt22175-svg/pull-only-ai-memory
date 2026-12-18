#!/usr/bin/env python3
"""
Unified cross-platform configuration loader for Pull-Only Local AI Memory.
Zero personal paths or credentials are hardcoded; everything resolves from:
  1. Explicit `--config <path>` CLI argument
  2. `PULL_ONLY_MEMORY_CONFIG` environment variable
  3. `./config.json` (repo root)
  4. Portable home-directory defaults
"""

from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_CONFIG: dict[str, Any] = {
    "paths": {
        "corpus_dir": "./data/corpus",
        "index_dir": "./data/index",
        "cloud_export_dir": "./data/cloud-export",
        "projects_root": "",
    },
    "clients": {
        "t3_code": {
            "enabled": True,
            "db_path": "~/.t3/userdata/statev2.sqlite",
            "env_id": "",
        },
        "antigravity": {
            "enabled": True,
            "summaries_db": "~/.gemini/antigravity/conversation_summaries.db",
            "brain_glob": "~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl",
        },
        "codex": {
            "enabled": True,
            "sessions_glob": "~/.codex/sessions/**/*.jsonl",
        },
        "claude_code": {
            "enabled": True,
            "sessions_globs": [
                "~/.claude/projects/**/*.jsonl",
            ],
        },
    },
    "privacy": {
        "exclude_patterns": [
            "private-vault",
            "personal-vault",
            "passwordvault",
        ],
        "extra_doc_exclude_substrings": [
            "node_modules",
            ".git",
            "__pycache__",
            "/reviews/",
            "\\reviews\\",
            "/_archive/",
            "\\_archive\\",
        ],
    },
    "truth_docs": {
        "enabled": True,
        "extra_paths": [],
        "explicit_rel_paths": [
            "AGENTS.md",
            "PROJECTS_INDEX.md",
        ],
        "truth_filenames": [
            "state.md",
            "agents.md",
        ],
    },
    "projects": {
        "rules": [],
        "category_aliases": {},
    },
    "search": {
        "bilingual_synonyms": {
            "反重力": ["antigravity", "agy"],
            "antigravity": ["反重力", "agy"],
        },
        "current_state_cues": [
            "现在",
            "当前",
            "目前",
            "现行",
            "最新基线",
            "怎么配",
            "如何配置",
            "current setup",
            "latest baseline",
        ],
    },
    "models": {
        "summary_model": "gemini-3.1-flash-lite",
        "gemini_embed_model": "gemini-embedding-001",
        "gemini_embed_dim": 768,
        "gemini_rerank_model": "gemini-3.1-flash-lite",
        "ollama_embed_model": "qwen3-embedding:0.6b",
        "ollama_url": "http://127.0.0.1:11434/api/embed",
    },
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def expand_path(raw: str, base_dir: Path | None = None) -> Path:
    """Expand `~`, env vars, and relative paths against `base_dir` (default: repo root)."""
    s = os.path.expandvars(os.path.expanduser(str(raw or "").strip()))
    p = Path(s)
    if not p.is_absolute():
        p = (base_dir or REPO_ROOT) / p
    return p


def expand_glob(raw: str, base_dir: Path | None = None) -> str:
    """Expand `~` and env vars inside a glob pattern without losing wildcards."""
    s = os.path.expandvars(os.path.expanduser(str(raw or "").strip()))
    if not s:
        return ""
    if not os.path.isabs(s) and not s.startswith(("/", "\\")) and not (len(s) >= 2 and s[1] == ":"):
        return str((base_dir or REPO_ROOT) / s)
    return s


def get_env_secret(name: str) -> str:
    """Read an environment variable (with Windows User Registry fallback on win32)."""
    val = os.environ.get(name, "").strip()
    if val:
        return val
    if sys.platform == "win32":
        try:
            import winreg  # type: ignore

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as k:
                v, _ = winreg.QueryValueEx(k, name)
                return str(v).strip()
        except OSError:
            return ""
    return ""


def load_config(config_path: Path | str | None = None) -> tuple[dict[str, Any], Path]:
    """
    Load and merge config JSON. Returns (config_dict, base_dir_for_relative_paths).
    """
    chosen: Path | None = None
    if config_path:
        chosen = Path(config_path).expanduser().resolve()
        if not chosen.exists():
            raise FileNotFoundError(f"Config file not found: {chosen}")
    else:
        env_cfg = os.environ.get("PULL_ONLY_MEMORY_CONFIG", "").strip()
        if env_cfg:
            p = Path(env_cfg).expanduser().resolve()
            if p.exists():
                chosen = p
        if chosen is None:
            local_cfg = REPO_ROOT / "config.json"
            if local_cfg.exists():
                chosen = local_cfg

    if chosen is not None:
        raw = json.loads(chosen.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"Config JSON root must be an object: {chosen}")
        merged = _deep_merge(DEFAULT_CONFIG, raw)
        return merged, chosen.parent

    return copy.deepcopy(DEFAULT_CONFIG), REPO_ROOT
