#!/usr/bin/env bash
# Expanded indoor subset. Uses the same saved credentials as run_hssd_room.sh.
set -euo pipefail
SCENESMITH_PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$SCENESMITH_PROJECT_DIR"
.venv/bin/python scripts/save_deepseek_key.py --ensure
export CUDA_VISIBLE_DEVICES="${CUDA_VISIBLE_DEVICES:-0}"
export MPLCONFIGDIR="${MPLCONFIGDIR:-$SCENESMITH_PROJECT_DIR/outputs/.matplotlib}"
export NO_PROXY="${NO_PROXY:+$NO_PROXY,}127.0.0.1,localhost"
export no_proxy="${no_proxy:+$no_proxy,}127.0.0.1,localhost"
.venv/bin/python scripts/check_hssd_navigation.py --config config_hssd_indoor
# Keep the default override after caller options: argparse cannot resume its
# variadic overrides after an option inserted behind the first override.
exec .venv/bin/python main.py --config-name config_hssd_indoor "$@" +name=hssd_indoor
