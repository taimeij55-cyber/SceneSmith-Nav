"""Run native Furniture only, using a saved Stage 1 navigation layout."""

import argparse
import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import time

from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from .corridor_anchor import AnchoredNavPlan, extract_layout_2d
from .stage2_constraints import Stage2NavManifest, render_stage2_preview

PROJECT = Path(__file__).resolve().parents[2]


def _run_parallel_room_workers(
    stage1_dir: Path,
    out_dir: Path,
    room_ids: list[str],
    *,
    kit_library: Path | None,
    kit_seed: int,
    parallel_rooms: int,
):
    max_workers = min(parallel_rooms, len(room_ids))

    def launch(index_and_room: tuple[int, str]):
        index, rid = index_and_room
        if index > 0:
            time.sleep(0.25 * index)
        room_dir = out_dir / f"room_{rid}"
        room_dir.mkdir(parents=True, exist_ok=True)
        command = [
            sys.executable,
            "-u",
            "-m",
            "scenesmith.navigation.stage2_runner",
            "--stage1-dir",
            str(stage1_dir),
            "--out-dir",
            str(out_dir),
            "--room-id",
            rid,
            "--num-workers",
            str(max_workers),
            "--kit-seed",
            str(kit_seed),
        ]
        if kit_library is None:
            command.append("--no-bundle-cache")
        else:
            command.extend(["--kit-library", str(kit_library)])
        worker_log = room_dir / "worker.log"
        with worker_log.open("w", encoding="utf-8") as log:
            proc = subprocess.run(
                command, cwd=PROJECT, stdout=log, stderr=subprocess.STDOUT
            )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Stage 2 room worker '{rid}' failed (returncode={proc.returncode}); see {worker_log}"
            )
        return rid

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = [
            executor.submit(launch, (idx, rid)) for idx, rid in enumerate(room_ids)
        ]
        for future in as_completed(futures):
            future.result()


def run(
    stage1_dir: Path,
    out_dir: Path,
    kit_library: Path | None = None,
    kit_seed: int = 0,
    parallel_rooms: int = 1,
    room_id: str | None = None,
    num_workers: int = 1,
):
    from hydra import compose, initialize_config_dir
    from omegaconf import OmegaConf

    from scenesmith.utils.local_credentials import load_deepseek_credentials
    from scenesmith.utils.omegaconf import register_resolvers

    load_deepseek_credentials()
    os.environ["SCENESMITH_LLM_PROVIDER"] = "deepseek"
    if not OmegaConf.has_resolver("not"):
        register_resolvers()
    stage1_dir, out_dir = stage1_dir.resolve(), out_dir.resolve()
    plan = AnchoredNavPlan.model_validate_json(
        (stage1_dir / "anchored_plan.json").read_text()
    )
    all_room_ids = list(dict.fromkeys(plan.room_id_map.values()))
    if room_id is not None and room_id not in all_room_ids:
        raise ValueError(f"Unknown room_id '{room_id}'; expected one of {all_room_ids}")
    # Retried Stage 1 outputs retain each attempt. Use the final generated layout.
    source = sorted(stage1_dir.glob("layout_attempt_*/house_layout.json"))[-1].parent
    out_dir.mkdir(parents=True, exist_ok=True)
    copied = out_dir / "layout"
    if room_id is None or not (copied / "house_layout.json").is_file():
        shutil.copytree(source, copied, dirs_exist_ok=True)
    with initialize_config_dir(
        version_base=None, config_dir=str(PROJECT / "configurations")
    ):
        cfg = compose(config_name="config_sam3d_objects_158")
    # Prepared SAM3D assets only: no geometry/HSSD/material retrieval services
    # are needed by this stage. The library's genuine misses remain visible.
    cfg.furniture_agent.asset_manager.sam3d_objects.fallback_source = None
    if room_id is None or not (out_dir / "furniture_config.yaml").is_file():
        OmegaConf.save(
            cfg.furniture_agent, out_dir / "furniture_config.yaml", resolve=True
        )
    if room_id is None or not (out_dir / "anchored_plan.json").is_file():
        (out_dir / "anchored_plan.json").write_text(plan.model_dump_json(indent=2))

    if room_id is None and parallel_rooms > 1 and len(all_room_ids) > 1:
        layout_2d = extract_layout_2d(
            json.loads((copied / "house_layout.json").read_text())
        )
        _run_parallel_room_workers(
            stage1_dir,
            out_dir,
            all_room_ids,
            kit_library=kit_library,
            kit_seed=kit_seed,
            parallel_rooms=parallel_rooms,
        )
        manifest, placed, room_states, summary = Stage2NavManifest(), [], {}, []
        for rid in all_room_ids:
            rdir = out_dir / f"room_{rid}"
            local = Stage2NavManifest.model_validate_json(
                (rdir / "stage2_manifest.json").read_text()
            )
            room_states[rid] = json.loads((rdir / "scene_state.json").read_text())
            placed.extend(json.loads((rdir / "placed_objects.json").read_text()))
            summary.append(json.loads((rdir / "room_summary.json").read_text()))
            manifest.placed_landmarks.extend(local.placed_landmarks)
            manifest.placed_blockers.extend(local.placed_blockers)
            manifest.placed_detour_obstacles.extend(local.placed_detour_obstacles)
            manifest.locked_object_ids.extend(local.locked_object_ids)
        (out_dir / "stage2_manifest.json").write_text(
            manifest.model_dump_json(indent=2)
        )
        from scenesmith.agent_utils.house import HouseLayout

        house = HouseLayout.from_dict(
            json.loads((copied / "house_layout.json").read_text()), house_dir=copied
        )
        (out_dir / "scene_state.json").write_text(
            json.dumps(
                {
                    "layout": house.to_dict(scene_dir=out_dir),
                    "rooms": room_states,
                },
                indent=2,
            )
        )
        (out_dir / "placed_objects.json").write_text(json.dumps(placed, indent=2))
        (out_dir / "run_summary.json").write_text(json.dumps(summary, indent=2))
        render_stage2_preview(
            layout_2d,
            plan,
            placed,
            out_dir / "stage2_preview.png",
        )
        print(json.dumps(summary, indent=2))
        return manifest

    import bpy  # noqa: F401 -- must precede Drake.

    from scenesmith.agent_utils.house import HouseLayout
    from scenesmith.agent_utils.room import ObjectType, RoomScene
    from scenesmith.furniture_agents.stateful_furniture_agent import (
        StatefulFurnitureAgent,
    )
    from scenesmith.utils.logging import ConsoleLogger, FileLoggingContext

    house = HouseLayout.from_dict(
        json.loads((copied / "house_layout.json").read_text()), house_dir=copied
    )
    manifest, placed, room_states, summary = Stage2NavManifest(), [], {}, []
    if kit_library is not None:
        from .bundle_cache import load_bundles

        library = load_bundles(kit_library)
    target_rooms = [room_id] if room_id is not None else all_room_ids
    for current_room_id in target_rooms:
        start = time.monotonic()
        spec = house.get_room_spec(current_room_id)
        room_dir = out_dir / f"room_{current_room_id}"
        room_dir.mkdir(parents=True, exist_ok=True)
        logger = ConsoleLogger(output_dir=room_dir)
        scene = RoomScene(
            room_geometry=house.room_geometries[current_room_id],
            scene_dir=room_dir,
            room_id=current_room_id,
            room_type=spec.room_type,
            text_description=spec.prompt,
            action_log_path=room_dir / "action_log.json",
        )
        for wall in scene.room_geometry.walls:
            scene.add_object(wall)
        with FileLoggingContext(
            log_file_path=room_dir / "stage2.log", suppress_stdout=False
        ):
            agent = StatefulFurnitureAgent(
                cfg=cfg.furniture_agent,
                logger=logger,
                num_workers=max(1, num_workers),
            )
            try:
                if kit_library is None:
                    asyncio.run(
                        agent.add_furniture(scene, nav_plan=plan, nav_layout=house)
                    )
                else:
                    asyncio.run(
                        agent.add_furniture(
                            scene,
                            nav_plan=plan,
                            nav_layout=house,
                            kit_library=library,
                            kit_seed=kit_seed,
                        )
                    )
                local = agent.nav_manifest
                room_placed = []
                for obj in scene.objects.values():
                    if obj.object_type not in {
                        ObjectType.FURNITURE,
                        ObjectType.MANIPULAND,
                    }:
                        continue
                    scene.nav_constraints.check_object(obj)
                    record = {
                        "name": obj.name,
                        "bbox": [obj.bbox_min.tolist(), obj.bbox_max.tolist()],
                        "pose": scene.nav_constraints.world_pose(obj).tolist(),
                        "kind": obj.metadata.get("nav_kind", "background"),
                    }
                    room_placed.append(record)
                    placed.append(record)
                scene.nav_constraints.check_restore(scene.to_state_dict())
                logger.log_scene(scene=scene, name="scene_after_furniture")
                state = scene.to_state_dict()
                (room_dir / "scene_state.json").write_text(json.dumps(state, indent=2))
                (room_dir / "stage2_manifest.json").write_text(
                    local.model_dump_json(indent=2)
                )
                (room_dir / "placed_objects.json").write_text(
                    json.dumps(room_placed, indent=2)
                )
                room_summary = {
                    "room_id": current_room_id,
                    "seconds": time.monotonic() - start,
                    "furniture_count": len(
                        scene.get_objects_by_type(ObjectType.FURNITURE)
                    ),
                    "locked_count": len(local.locked_object_ids),
                }
                (room_dir / "room_summary.json").write_text(
                    json.dumps(room_summary, indent=2)
                )
                room_states[current_room_id] = state
                manifest.placed_landmarks.extend(local.placed_landmarks)
                manifest.placed_blockers.extend(local.placed_blockers)
                manifest.placed_detour_obstacles.extend(local.placed_detour_obstacles)
                manifest.locked_object_ids.extend(local.locked_object_ids)
                # Local IDs belong to each room; manifest records carry room_id.
                summary.append(room_summary)
                if room_id is None:
                    (out_dir / "stage2_manifest.json").write_text(
                        manifest.model_dump_json(indent=2)
                    )
                    (out_dir / "scene_state.json").write_text(
                        json.dumps(
                            {
                                "layout": house.to_dict(scene_dir=out_dir),
                                "rooms": room_states,
                            },
                            indent=2,
                        )
                    )
                    (out_dir / "placed_objects.json").write_text(
                        json.dumps(placed, indent=2)
                    )
                    (out_dir / "run_summary.json").write_text(
                        json.dumps(summary, indent=2)
                    )
                    render_stage2_preview(
                        extract_layout_2d(house),
                        plan,
                        placed,
                        out_dir / "stage2_preview.png",
                    )
            finally:
                agent.cleanup()
    print(json.dumps(summary, indent=2))
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--stage1-dir", type=Path)
    group.add_argument("--prompt")
    parser.add_argument("--out-dir", type=Path, required=True)
    from .bundle_cache import DEFAULT_BUNDLE_DIR

    parser.add_argument(
        "--kit-library", "--bundle-cache", type=Path, default=DEFAULT_BUNDLE_DIR
    )
    parser.add_argument(
        "--no-bundle-cache", dest="kit_library", action="store_const", const=None
    )
    parser.add_argument("--kit-seed", type=int, default=0)
    parser.add_argument("--parallel-rooms", type=int, default=1)
    parser.add_argument("--room-id")
    parser.add_argument("--num-workers", type=int, default=1)
    args = parser.parse_args()
    if args.parallel_rooms < 1 or args.num_workers < 1:
        parser.error("--parallel-rooms and --num-workers must be positive")
    stage1 = args.stage1_dir.resolve() if args.stage1_dir else None
    out = args.out_dir.resolve()
    kit_library = args.kit_library.resolve() if args.kit_library else None
    os.chdir(PROJECT)
    os.environ.setdefault("MPLCONFIGDIR", str(PROJECT / "outputs/.matplotlib"))
    for key in ("NO_PROXY", "no_proxy"):
        os.environ[key] = os.environ.get(key, "") + ",localhost,127.0.0.1"
    if os.environ.get("SCENESMITH_PROXY_URL"):
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            os.environ[key] = os.environ["SCENESMITH_PROXY_URL"]
    logging.basicConfig(level=logging.INFO)
    if stage1 is None:
        from .planner import NavigationPlanner
        from .stage1_runner import run as run_stage1

        stage1 = out / "stage1"
        run_stage1(NavigationPlanner().plan(args.prompt), stage1)
    run(
        stage1,
        out,
        kit_library=kit_library,
        kit_seed=args.kit_seed,
        parallel_rooms=args.parallel_rooms,
        room_id=args.room_id,
        num_workers=args.num_workers,
    )


if __name__ == "__main__":
    main()
