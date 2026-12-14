#!/usr/bin/env bash
# Wrapper for transcribe.py: runs it with the dedicated .venv-transcribe (see its docstring).
# No LD_LIBRARY_PATH setup: crisperwhisper preloads the pip-installed CUDA 12 cuBLAS itself.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$SCRIPT_DIR/../.venv-transcribe"
PYTHON="$VENV/bin/python"

if [[ ! -x "$PYTHON" ]]; then
  echo "Error: $VENV not found. See the one-time setup in the scripts/transcribe.py docstring." >&2
  exit 1
fi

exec "$PYTHON" "$SCRIPT_DIR/transcribe.py" "$@"
