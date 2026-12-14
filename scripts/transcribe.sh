#!/usr/bin/env bash
# Wrapper for transcribe.py: runs it with the dedicated .venv-transcribe (see its docstring).
# No LD_LIBRARY_PATH setup: crisperwhisper preloads the pip-installed CUDA 12 cuBLAS itself.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$SCRIPT_DIR/../.venv-transcribe"
PYTHON="$VENV/bin/python"

if [[ ! -x "$PYTHON" ]]; then
  echo "Error: $VENV not found. Run: uv venv --python 3.13 .venv-transcribe && uv pip install --python .venv-transcribe/bin/python 'crisperwhisper[ct2,convert]' yt-dlp" >&2
  exit 1
fi

exec "$PYTHON" "$SCRIPT_DIR/transcribe.py" "$@"
