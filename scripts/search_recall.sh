#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ $# -lt 1 ]]; then
  echo "Usage: $0 \"<query>\" [extra history_index.py search flags]" >&2
  exit 2
fi

QUERY="$1"
shift
exec python3 "$REPO_ROOT/src/history_index.py" search "$QUERY" "$@"
