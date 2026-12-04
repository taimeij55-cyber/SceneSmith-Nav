"""Prompt -> one LLM layout -> cached outdoor assets -> Blender export."""

import argparse
import json
import subprocess
import sys

from datetime import datetime
from pathlib import Path

from omegaconf import OmegaConf

from outdoor.assets import write_json
from outdoor.libraries import LibraryAssets
from outdoor.planning import PROCEDURAL, Plan, make_plan, validate_plan

PROJECT = Path(__file__).resolve().parents[1]
OUTPUTS = PROJECT / "outputs" / "outdoor"
CACHE = PROJECT / "data" / "outdoor"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config", type=Path, default=PROJECT / "configurations/outdoor/courtyard.yaml"
    )
    parser.add_argument(
        "--resume",
        type=Path,
        help="Reuse plan/config in an existing outdoor output, no LLM call",
    )
    parser.add_argument(
        "--plan-only",
        action="store_true",
        help="Save LLM plan without model downloads/rendering",
    )
    args = parser.parse_args()
    if args.resume:
        folder = args.resume.resolve()
        if not folder.is_relative_to(OUTPUTS.resolve()):
            parser.error("--resume must refer to outputs/outdoor, never an indoor run")
        cfg = json.loads((folder / "config.json").read_text())
    else:
        cfg = OmegaConf.to_container(OmegaConf.load(args.config), resolve=True)
        folder = OUTPUTS / datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f")
        folder.mkdir(parents=True)
        write_json(folder / "config.json", cfg)
        (folder / "prompt.txt").write_text(cfg["prompt"])
    print(f"[outdoor] Output: {folder}", flush=True)
    print(
        "[outdoor] Poly Haven / Kenney / Quaternius. Powered by Poly Haven. Cache: "
        + str(CACHE),
        flush=True,
    )
    write_json(folder / "status.json", {"status": "running"})
    phase = "planning"
    try:
        provider = LibraryAssets(CACHE, cfg["assets"])
        if args.resume:
            plan = Plan.model_validate_json((folder / "plan.json").read_text())
            # IDs were validated during initial planning; no catalog refresh needed.
            catalog = {
                o.asset_id: {} for o in plan.objects if o.asset_id not in PROCEDURAL
            }
            validate_plan(plan, catalog, cfg)
            print("[plan] Reusing saved layout; no API call", flush=True)
        else:
            print(
                "[plan] Loading model metadata; one DeepSeek planning request",
                flush=True,
            )
            catalog = provider.catalog()
            if not catalog:
                raise ValueError("Outdoor model catalog is empty")
            plan = make_plan(cfg["prompt"], catalog, cfg, folder)
            write_json(folder / "plan.json", plan.model_dump())
        print(
            f"[plan] {plan.title}: {len(plan.objects)} objects, {len(plan.paths)} paths",
            flush=True,
        )
        for note in plan.notes:
            print(f"[plan note] {note}", flush=True)
        if args.plan_only:
            write_json(folder / "status.json", {"status": "planned"})
            return
        phase = "assets"
        ids = {o.asset_id for o in plan.objects if o.asset_id not in PROCEDURAL}
        records = provider.prepare(ids)
        write_json(folder / "asset_manifest.json", records)
        phase = "render"
        print(
            "[render] Building scene and two CPU previews; details in render.log",
            flush=True,
        )
        with (folder / "render.log").open("w") as log:
            result = subprocess.run(
                [sys.executable, "-m", "outdoor.render", str(folder)],
                cwd=PROJECT,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        if result.returncode:
            raise RuntimeError(
                f"Blender process exited {result.returncode}; see {folder / 'render.log'}"
            )
        report = json.loads((folder / "render_result.json").read_text())
        required = [
            folder / name
            for name in ("scene.blend", "overview.png", "top.png", "layout.json")
        ]
        if not all(path.is_file() and path.stat().st_size for path in required):
            raise RuntimeError("Export did not produce every required artifact")
        status = "complete_with_omissions" if report["omitted"] else "complete"
        write_json(folder / "status.json", {"status": status, **report})
        print(
            f"[outdoor] {status}; placed {report['placed']}, omitted {len(report['omitted'])}",
            flush=True,
        )
        print(
            f"[outdoor] Open {folder / 'overview.png'} or {folder / 'scene.blend'}",
            flush=True,
        )
    except Exception as error:
        write_json(
            folder / "status.json",
            {"status": "failed", "phase": phase, "error": str(error)},
        )
        print(f"[outdoor] Failed during {phase}: {error}", file=sys.stderr)
        if (folder / "plan.json").exists():
            print(
                f"[outdoor] Continue without replanning: bash scripts/outdoor/run.sh --resume {folder}",
                file=sys.stderr,
            )
        raise SystemExit(1)


if __name__ == "__main__":
    main()
