#!/usr/bin/env bash
# Run from any working directory after installing the project and dependencies.
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ -x "$PROJECT_DIR/.venv/bin/python" ]]; then
    PYTHON_BIN="$PROJECT_DIR/.venv/bin/python"
elif [[ -x "$PROJECT_DIR/.venv/Scripts/python.exe" ]]; then
    PYTHON_BIN="$PROJECT_DIR/.venv/Scripts/python.exe"
else
    PYTHON_BIN="python3"
fi

export HAMYAR_HOME="${HAMYAR_HOME:-$PROJECT_DIR}"
exec "$PYTHON_BIN" -m hamyar_bot voice "$@"
