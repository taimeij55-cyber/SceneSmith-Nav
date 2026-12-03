#!/usr/bin/env bash
# Reads the ignored local credential file or DEEPSEEK_API_KEY. Extra Hydra overrides
# (including +name=...) are forwarded. This invokes billed DeepSeek requests.
set -euo pipefail
SCENESMITH_PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$SCENESMITH_PROJECT_DIR"
.venv/bin/python scripts/save_deepseek_key.py --ensure
export CUDA_VISIBLE_DEVICES="${CUDA_VISIBLE_DEVICES:-0}"
export MPLCONFIGDIR="${MPLCONFIGDIR:-$SCENESMITH_PROJECT_DIR/outputs/.matplotlib}"
export NO_PROXY="${NO_PROXY:+$NO_PROXY,}127.0.0.1,localhost"
export no_proxy="${no_proxy:+$no_proxy,}127.0.0.1,localhost"
.venv/bin/python scripts/check_hssd_navigation.py
exec .venv/bin/python main.py --config-name config_hssd_navigation +name=hssd_navigation "$@"
