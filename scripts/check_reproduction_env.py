"""Read-only installation checks; run with .venv/bin/python from any directory.

Use --imports after uv sync completes to exercise native imports and CUDA.
No downloads, API requests, or environment changes are performed.
"""

import argparse
import importlib.metadata
import os
import shutil
import subprocess
import sys

from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--imports", action="store_true")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    failures = []

    def report(label, ok, detail):
        print(f"[{'OK' if ok else 'MISSING'}] {label}: {detail}", flush=True)
        if not ok:
            failures.append(label)

    report("Python 3.11", sys.version_info[:2] == (3, 11), sys.version.split()[0])
    print(f"Interpreter: {sys.executable}")
    for package in (
        "scenesmith",
        "torch",
        "torchvision",
        "bpy",
        "drake",
        "hydra-core",
        "openai-agents",
        "huggingface-hub",
    ):
        try:
            report(package, True, importlib.metadata.version(package))
        except importlib.metadata.PackageNotFoundError:
            report(package, False, "not installed in this interpreter")

    for command in ("nvcc", "nvidia-smi", "Xvfb"):
        executable = shutil.which(command)
        report(command, executable is not None, executable or "not on PATH")
    if shutil.which("nvidia-smi"):
        result = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.total,memory.free,driver_version",
                "--format=csv",
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        report(
            "GPU visibility",
            result.returncode == 0,
            (result.stdout or result.stderr).strip(),
        )

    report(
        "OPENAI_API_KEY",
        bool(os.environ.get("OPENAI_API_KEY")),
        "set" if os.environ.get("OPENAI_API_KEY") else "not set in this shell",
    )
    print("HF access must be verified separately with hf auth whoami and model access.")
    for relative in (
        "external/checkpoints/sam3.pt",
        "external/checkpoints/pipeline.yaml",
        "data/artvip_sdf",
        "data/artvip_sdf/embeddings",
        "data/materials",
        "data/materials/embeddings",
    ):
        path = root / relative
        present = path.is_file() and path.stat().st_size > 0
        if path.is_dir():
            present = any(p.name != ".gitignore" for p in path.iterdir())
        report(
            relative,
            present,
            "present (contents not validated)" if present else "absent/empty",
        )

    if args.imports:
        # Follow main.py's import ordering to avoid Blender symbol conflicts.
        code = """
import bpy
import torch
import pydrake.all
import hydra
import agents
print('Native imports OK; Blender:', bpy.app.version_string)
print('PyTorch:', torch.__version__, 'CUDA build:', torch.version.cuda)
print('CUDA available:', torch.cuda.is_available())
if not torch.cuda.is_available():
    raise SystemExit(1)
for i in range(torch.cuda.device_count()):
    print('GPU', i, torch.cuda.get_device_name(i), 'capability', torch.cuda.get_device_capability(i))
"""
        result = subprocess.run([sys.executable, "-c", code], cwd=root, timeout=120)
        report(
            "Native imports and CUDA",
            result.returncode == 0,
            f"exit={result.returncode}",
        )

    print(f"\nMissing/failed checks: {len(failures)}")
    print(
        "This checks prerequisites only; successful scene generation is still required."
    )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
