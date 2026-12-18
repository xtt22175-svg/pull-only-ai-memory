#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKEND="${BACKEND:-gemini}"
SUMMARIZE_FLAG=""
if [[ "${SUMMARIZE:-0}" == "1" ]]; then
  SUMMARIZE_FLAG="--summarize"
fi

echo "=== [1/2] Sync sanitized session corpus (v3) ==="
python3 "$REPO_ROOT/src/sync_corpus.py" $SUMMARIZE_FLAG "$@"

echo "=== [2/2] Update local v3 hybrid index (backend=$BACKEND) ==="
python3 "$REPO_ROOT/src/history_index.py" build --backend "$BACKEND"
