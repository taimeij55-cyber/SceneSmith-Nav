#!/usr/bin/env bash
set -euo pipefail
OUTDOOR_PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$OUTDOOR_PROJECT_DIR"
export PYTHONUNBUFFERED=1
exec .venv/bin/python -m outdoor.run "$@"
