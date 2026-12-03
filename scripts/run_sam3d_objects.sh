#!/usr/bin/env bash
# Ready-made SAM3D Objects retrieval, not online SAM3D reconstruction.
set -euo pipefail
SAM3D_PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$SAM3D_PROJECT_DIR"
.venv/bin/python scripts/save_deepseek_key.py --ensure
export CUDA_VISIBLE_DEVICES="${CUDA_VISIBLE_DEVICES:-0}"
export MPLCONFIGDIR="${MPLCONFIGDIR:-$SAM3D_PROJECT_DIR/outputs/.matplotlib}"
# Optional server-reachable proxy, independent of a laptop SSH tunnel.
if [[ -n "${SCENESMITH_PROXY_URL:-}" ]]; then
    export HTTP_PROXY="$SCENESMITH_PROXY_URL"
    export HTTPS_PROXY="$SCENESMITH_PROXY_URL"
    export http_proxy="$SCENESMITH_PROXY_URL"
    export https_proxy="$SCENESMITH_PROXY_URL"
fi
export NO_PROXY="${NO_PROXY:+$NO_PROXY,}127.0.0.1,localhost"
export no_proxy="${no_proxy:+$no_proxy,}127.0.0.1,localhost"
export HF_HUB_DOWNLOAD_TIMEOUT="${HF_HUB_DOWNLOAD_TIMEOUT:-120}"
export HF_HUB_DISABLE_XET="${HF_HUB_DISABLE_XET:-1}"
exec .venv/bin/python main.py --config-name config_sam3d_objects_158 "$@" +name=sam3d_objects_158
