"""Stage 0 → Layout/anchors → Furniture → Wall → Ceiling → Manipulands → verification."""

import argparse
import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time

from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import numpy as np

from .corridor_anchor import AnchoredNavPlan, extract_layout_2d
from .schema import NavBlueprint, RobotProfile
from .stage2_constraints import Stage2NavManifest
from .verifier import verify_scene

PROJECT = Path(__file__).resolve().parents[2]


def copy_navigation_checkpoint(stage2_dir, out_dir):
    """Copy a checkpoint and rebase scene/mesh dependencies without mutating its source."""
    stage2_dir, out_dir = Path(stage2_dir).resolve(), Path(out_dir).resolve()
    if out_dir.is_relative_to(stage2_dir):
        raise ValueError(
            "Use a separate output directory to preserve the source checkpoint"
        )
    shutil.copytree(stage2_dir, out_dir, dirs_exist_ok=True)

    # glTF texture/buffer URIs are relative to their original file depth.
    # Rebase them when copying a checkpoint into a different directory depth.
    for original in stage2_dir.rglob("*.gltf"):
        target = out_dir / original.relative_to(stage2_dir)
        gltf = json.loads(original.read_text())
        for entry in gltf.get("images", []) + gltf.get("buffers", []):
            uri = entry.get("uri")
            if uri is not None and not uri.startswith(("data:", "http:", "https:")):
                resolved = (original.parent / uri).resolve()
                relocated = (
                    out_dir / resolved.relative_to(stage2_dir)
                    if resolved.is_relative_to(stage2_dir)
                    else resolved
                )
                entry["uri"] = os.path.relpath(relocated, target.parent)
        target.write_text(json.dumps(gltf))

    # Rebase native absolute asset paths in the copied checkpoint, so rescaling
    # and support extraction cannot modify source Stage 2 files.
    def rebase(value):
        if isinstance(value, dict):
            return {k: rebase(v) for k, v in value.items()}
        if isinstance(value, list):
            return [rebase(v) for v in value]
        if isinstance(value, str) and value.startswith(str(stage2_dir) + "/"):
            return str(out_dir) + value[len(str(stage2_dir)) :]
        return value

    state = rebase(json.loads((out_dir / "scene_state.json").read_text()))
    return state


def _run_stage35_parallel_rooms(
    stage2_dir: Path,
    out_dir: Path,
    room_ids: list[str],
    *,
    start_stage: int,
    stop_after_stage: int,
    stage5_engine: str,
    furniture_prompts: Path | None,
    stage5_jobs: int,
    stage5_asset_workers: int,
    parallel_rooms: int,
):
    max_workers = min(parallel_rooms, len(room_ids))

    def launch(index_and_room: tuple[int, str]):
        index, rid = index_and_room
        if index > 0:
            time.sleep(0.25 * index)
        room_dir = out_dir / f"room_{rid}"
        room_dir.mkdir(parents=True, exist_ok=True)
        flag = "--stage4-dir" if start_stage == 5 else "--stage2-dir"
        command = [
            sys.executable,
            "-u",
            "-m",
            "scenesmith.navigation.pipeline",
            flag,
            str(stage2_dir),
            "--out-dir",
            str(out_dir),
            "--room-id",
            rid,
            "--num-workers",
            str(max_workers),
            "--stop-after-stage",
            str(stop_after_stage),
            "--stage5-engine",
            stage5_engine,
            "--stage5-jobs",
            str(stage5_jobs),
            "--stage5-asset-workers",
            str(stage5_asset_workers),
        ]
        if furniture_prompts is not None:
            command.extend(["--furniture-prompts", str(furniture_prompts)])
        worker_log = room_dir / "stage35_worker.log"
        with worker_log.open("w", encoding="utf-8") as log:
            proc = subprocess.run(
                command, cwd=PROJECT, stdout=log, stderr=subprocess.STDOUT
            )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Stage 3-5 room worker '{rid}' failed (returncode={proc.returncode}); see {worker_log}"
            )
        return rid

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = [
            executor.submit(launch, (idx, rid)) for idx, rid in enumerate(room_ids)
        ]
        for future in as_completed(futures):
            future.result()


def continue_stage35(
    stage2_dir,
    out_dir,
    robot_overrides=None,
    generation_started=None,
    *,
    start_stage=3,
    stop_after_stage=5,
    skip_video=False,
    stage5_engine="native",
    furniture_prompts=None,
    stage5_manifest=None,
    stage5_jobs=2,
    stage5_asset_workers=4,
    parallel_rooms=1,
    room_id=None,
    num_workers=1,
):
    if (start_stage, stop_after_stage) not in {(3, 4), (3, 5), (5, 5)}:
        raise ValueError("Supported stages: 3–4, 3–5, or Stage 5 only")
    if stop_after_stage == 4:
        stage5_engine = "native"  # Stage 5 options do not affect baseline generation.
    generation_started = (
        time.monotonic() if generation_started is None else generation_started
    )
    import bpy  # noqa: F401 -- initialize Blender before Drake.

    from hydra import compose, initialize_config_dir

    from scenesmith.agent_utils.house import HouseScene
    from scenesmith.ceiling_agents.stateful_ceiling_agent import StatefulCeilingAgent
    from scenesmith.manipuland_agents.stateful_manipuland_agent import (
        StatefulManipulandAgent,
    )
    from scenesmith.utils.logging import ConsoleLogger, FileLoggingContext
    from scenesmith.wall_agents.stateful_wall_agent import StatefulWallAgent

    from .stage35_constraints import prepare_navigation

    stage2_dir, out_dir = Path(stage2_dir).resolve(), Path(out_dir).resolve()
    if start_stage == 5:
        checkpoint = json.loads((stage2_dir / "pipeline_checkpoint.json").read_text())
        if checkpoint["completed_stage"] != 4:
            raise ValueError("--stage4-dir must contain a completed Stage 4 checkpoint")
    if out_dir.is_relative_to(stage2_dir):
        raise ValueError(
            "Use a separate output directory to preserve the source checkpoint"
        )
    seed_state_path = out_dir / f"stage{4 if start_stage == 5 else 2}_scene_state.json"
    if room_id is not None and seed_state_path.is_file():
        state = json.loads(seed_state_path.read_text())
    else:
        state = copy_navigation_checkpoint(stage2_dir, out_dir)
        seed_state_path.write_text(json.dumps(state, indent=2))
    house = HouseScene.from_state_dict(state, house_dir=out_dir)
    if room_id is not None and room_id not in house.rooms:
        raise ValueError(
            f"Unknown room_id '{room_id}'; expected one of {list(house.rooms)}"
        )
    if stage5_engine == "combo":
        from .stage5_combos import ComboManipulandAgent, load_furniture_prompts

        prompts = load_furniture_prompts(furniture_prompts)
        if not prompts:
            raise ValueError(
                "Fill at least one furniture prompt before running combo Stage 5"
            )
        for rid, oid in prompts:
            if rid not in house.rooms or oid not in house.rooms[rid].objects:
                raise ValueError(f"Unknown furniture prompt target: {rid}/{oid}")
            if house.rooms[rid].objects[oid].object_type.value != "furniture":
                raise ValueError(
                    f"Stage 5 prompt target must be furniture: {rid}/{oid}"
                )
    plan = AnchoredNavPlan.model_validate_json(
        (out_dir / "anchored_plan.json").read_text()
    )
    if robot_overrides is not None and room_id is None:
        plan = apply_robot_overrides(plan, robot_overrides)
        layout = extract_layout_2d(state["layout"])
        from shapely.geometry import Point

        for segment in plan.anchored_segments:
            if segment.action == "cross_doorway":
                center = (np.asarray(segment.start_xy) + np.asarray(segment.end_xy)) / 2
                door = min(
                    layout.doorways,
                    key=lambda d: Point(d.center_xy).distance(Point(center)),
                )
                if door.width_m < plan.robot_profile.min_door_width:
                    raise ValueError(
                        "Existing doorway is narrower than --min-door-width"
                    )
        (out_dir / "anchored_plan.json").write_text(plan.model_dump_json(indent=2))
    manifest = Stage2NavManifest.model_validate_json(
        (out_dir / "stage2_manifest.json").read_text()
    )
    with initialize_config_dir(
        version_base=None, config_dir=str(PROJECT / "configurations")
    ):
        cfg = compose(config_name="config_sam3d_objects_158")
    for name in ("wall_agent", "ceiling_agent", "manipuland_agent"):
        cfg[name].asset_manager.sam3d_objects.fallback_source = None
    if stage5_engine == "parallel":
        if start_stage != 5:
            raise ValueError("Parallel manual Stage 5 requires --stage4-dir")
        from scenesmith.utils.logging import ConsoleLogger

        from .stage5_parallel import run_parallel_stage5
        from .stage35_constraints import preplace_surface_landmarks

        for rid, scene in house.rooms.items():
            if any(
                r.room_id == rid
                and r.placement_level == "surface"
                and r.object_id is None
                for r in manifest.placed_landmarks
            ):
                prepare_navigation(scene, plan, house.layout, manifest)
                priority = StatefulManipulandAgent(
                    cfg=cfg.manipuland_agent,
                    logger=ConsoleLogger(output_dir=scene.scene_dir),
                )
                try:
                    preplace_surface_landmarks(priority, scene, plan, manifest)
                finally:
                    priority.cleanup()
        (out_dir / "scene_state.json").write_text(
            json.dumps(house.to_state_dict(), indent=2)
        )
        with FileLoggingContext(
            log_file_path=out_dir / "stage5_parallel.log", suppress_stdout=False
        ):
            try:
                result = run_parallel_stage5(
                    out_dir / "scene_state.json",
                    out_dir / "anchored_plan.json",
                    stage5_manifest,
                    furniture_prompts,
                    output_dir=out_dir,
                    manifest=manifest,
                    cfg=cfg,
                )
            except Exception:
                logging.getLogger(__name__).exception("Parallel Stage 5 failed")
                raise
        prior = (
            json.loads((out_dir / "pipeline_timings.json").read_text())
            if (out_dir / "pipeline_timings.json").exists()
            else []
        )
        prior.append(
            dict(
                room_id="__house__",
                stage="stage5_parallel",
                seconds=result.timing["total_stage5_sec"],
            )
        )
        (out_dir / "pipeline_timings.json").write_text(json.dumps(prior, indent=2))
        (out_dir / "generation_timing.json").write_text(
            json.dumps(
                dict(
                    scene_generation_seconds=time.monotonic() - generation_started,
                    includes_stage0_to_stage2=False,
                    completed_stage=5,
                    stage5_engine="parallel",
                    excludes_navigation_video=True,
                ),
                indent=2,
            )
        )
        print(json.dumps(result.timing, indent=2))
        print(json.dumps(result.verification, indent=2))
        if not skip_video:
            video_dir = out_dir / "navigation_video"
            video_dir.mkdir(parents=True, exist_ok=True)
            with (video_dir / "render.log").open("w") as video_log:
                subprocess.run(
                    [
                        sys.executable,
                        str(PROJECT / "scripts/render_nav_video.py"),
                        "--final-dir",
                        str(out_dir),
                        "--camera-height",
                        "0.50",
                        "--speed",
                        "0.40",
                        "--turn-speed",
                        "45",
                        "--fps",
                        "20",
                        "--width",
                        "960",
                        "--height",
                        "540",
                    ],
                    check=True,
                    stdout=video_log,
                    stderr=subprocess.STDOUT,
                )
        return result
    timings = (
        json.loads((out_dir / "pipeline_timings.json").read_text())
        if start_stage == 5
        else []
    )
    if room_id is None and parallel_rooms > 1 and len(house.rooms) > 1:
        _run_stage35_parallel_rooms(
            stage2_dir,
            out_dir,
            list(house.rooms),
            start_stage=start_stage,
            stop_after_stage=stop_after_stage,
            stage5_engine=stage5_engine,
            furniture_prompts=furniture_prompts,
            stage5_jobs=stage5_jobs,
            stage5_asset_workers=stage5_asset_workers,
            parallel_rooms=parallel_rooms,
        )
        from .stage2_constraints import PlacedLandmarkRecord

        for rid, scene in house.rooms.items():
            payload = json.loads(
                (scene.scene_dir / "stage35_room_result.json").read_text()
            )
            state["rooms"][rid] = payload["scene_state"]
            timings.extend(payload["timings"])
            updated_landmarks = [
                PlacedLandmarkRecord.model_validate(item)
                for item in payload["placed_landmarks"]
            ]
            manifest.placed_landmarks = [
                r for r in manifest.placed_landmarks if r.room_id != rid
            ] + updated_landmarks
            for r in updated_landmarks:
                if r.object_id and r.object_id not in manifest.locked_object_ids:
                    manifest.locked_object_ids.append(r.object_id)
        house = HouseScene.from_state_dict(state, house_dir=out_dir)
        (out_dir / "scene_state.json").write_text(
            json.dumps(house.to_state_dict(), indent=2)
        )
        (out_dir / "stage2_manifest.json").write_text(
            manifest.model_dump_json(indent=2)
        )
        (out_dir / "pipeline_timings.json").write_text(json.dumps(timings, indent=2))
    else:
        # Native async HTTP clients can live across agents. Keep one loop alive
        # through all room stages instead of closing it after each asyncio.run.
        target_rooms = (
            [(room_id, house.rooms[room_id])]
            if room_id is not None
            else list(house.rooms.items())
        )
        room_timings = []
        with asyncio.Runner() as event_loop:
            for current_room_id, scene in target_rooms:
                spec = house.layout.get_room_spec(current_room_id)
                scene.room_type = spec.room_type
                scene.action_log_path = scene.scene_dir / "action_log.json"
                prepare_navigation(scene, plan, house.layout, manifest)
                worker_kwargs = (
                    {"num_workers": max(1, num_workers)} if num_workers > 1 else {}
                )
                stages = (
                    (
                        "stage3_wall",
                        StatefulWallAgent,
                        cfg.wall_agent,
                        "add_wall_objects",
                        {
                            "house_layout": house.layout,
                            "ceiling_height": scene.room_geometry.wall_height,
                            "wall_thickness": scene.room_geometry.wall_thickness,
                        },
                        worker_kwargs,
                    ),
                    (
                        "stage4_ceiling",
                        StatefulCeilingAgent,
                        cfg.ceiling_agent,
                        "add_ceiling_objects",
                        {"ceiling_height": scene.room_geometry.wall_height},
                        worker_kwargs,
                    ),
                    (
                        "stage5_manipulands",
                        (
                            ComboManipulandAgent
                            if stage5_engine == "combo"
                            else StatefulManipulandAgent
                        ),
                        cfg.manipuland_agent,
                        "add_manipulands",
                        (
                            dict(
                                prompts_file=furniture_prompts,
                                jobs=stage5_jobs,
                                asset_workers=stage5_asset_workers,
                            )
                            if stage5_engine == "combo"
                            else {}
                        ),
                        {} if stage5_engine == "combo" else worker_kwargs,
                    ),
                )
                for stage_name, cls, agent_cfg, method, kwargs, init_kwargs in stages:
                    stage_number = int(stage_name[5])
                    if not start_stage <= stage_number <= stop_after_stage:
                        continue
                    stage_dir = scene.scene_dir / stage_name
                    stage_dir.mkdir(parents=True, exist_ok=True)
                    start = time.monotonic()
                    with FileLoggingContext(
                        log_file_path=stage_dir / "stage.log", suppress_stdout=False
                    ):
                        agent = cls(
                            cfg=agent_cfg,
                            logger=ConsoleLogger(output_dir=stage_dir),
                            **kwargs,
                            **init_kwargs,
                        )
                        try:
                            nav_kwargs = (
                                {}
                                if stage_name == "stage4_ceiling"
                                else dict(
                                    nav_plan=plan,
                                    nav_layout=house.layout,
                                    nav_manifest=manifest,
                                )
                            )
                            event_loop.run(
                                getattr(agent, method)(scene=scene, **nav_kwargs)
                            )
                            scene.nav_constraints.check_restore(scene.to_state_dict())
                            for obj in scene.objects.values():
                                scene.nav_constraints.check_object(obj)
                            (stage_dir / "scene_state.json").write_text(
                                json.dumps(scene.to_state_dict(), indent=2)
                            )
                        except Exception:
                            # Record the traceback before cleanup / Runner shutdown,
                            # which may itself wait for native or executor threads.
                            logging.getLogger(__name__).exception(
                                "Navigation stage failed: room=%s stage=%s",
                                current_room_id,
                                stage_name,
                            )
                            raise
                        finally:
                            agent.cleanup()
                    entry = {
                        "room_id": current_room_id,
                        "stage": stage_name,
                        "seconds": time.monotonic() - start,
                    }
                    room_timings.append(entry)
                    timings.append(entry)
                    if room_id is None:
                        (out_dir / "scene_state.json").write_text(
                            json.dumps(house.to_state_dict(), indent=2)
                        )
                        (out_dir / "stage2_manifest.json").write_text(
                            manifest.model_dump_json(indent=2)
                        )
                        (out_dir / "pipeline_timings.json").write_text(
                            json.dumps(timings, indent=2)
                        )
        if room_id is not None:
            scene = house.rooms[room_id]
            (scene.scene_dir / "stage35_room_result.json").write_text(
                json.dumps(
                    {
                        "scene_state": scene.to_state_dict(),
                        "placed_landmarks": [
                            r.model_dump()
                            for r in manifest.placed_landmarks
                            if r.room_id == room_id
                        ],
                        "timings": room_timings,
                    },
                    indent=2,
                )
            )
            return out_dir
    final_state = house.to_state_dict()
    combined_dir = house.assemble(
        cfg=cfg
    )  # Native combined directives, HouseScene state, SceneEval, .blend and .glb export.
    blend_path = combined_dir / "house.blend"
    glb_path = combined_dir / "house.glb"
    if not blend_path.exists() or not glb_path.exists():
        raise RuntimeError(
            f"Combined 3D export missing: blend={blend_path.exists()}, glb={glb_path.exists()}"
        )
    print(f"Saved combined .blend: {blend_path}")
    print(f"Saved combined .glb: {glb_path}")
    (out_dir / "pipeline_checkpoint.json").write_text(
        json.dumps(
            {
                "completed_stage": stop_after_stage,
                "stage5_pending": stop_after_stage == 4,
                "room_ids": list(house.rooms),
                "source_checkpoint": str(stage2_dir),
            },
            indent=2,
        )
    )
    generation_timing = {
        "scene_generation_seconds": time.monotonic() - generation_started,
        "includes_stage0_to_stage2": robot_overrides is not None
        and robot_overrides.stage2_dir is None
        and start_stage == 3,
        "completed_stage": stop_after_stage,
        "stage5_engine": stage5_engine if stop_after_stage == 5 else None,
        "excludes_navigation_video": True,
    }
    if stop_after_stage == 4:
        (out_dir / "generation_timing.json").write_text(
            json.dumps(generation_timing, indent=2)
        )
        print(
            f"Saved Stage 4 checkpoint: {out_dir}; Stage 5, verification and video were not run."
        )
        return out_dir
    result = verify_scene(final_state, plan, manifest, out_dir)
    print(result.verification.model_dump_json(indent=2))
    generation_timing["scene_generation_seconds"] = (
        time.monotonic() - generation_started
    )
    (out_dir / "generation_timing.json").write_text(
        json.dumps(generation_timing, indent=2)
    )
    if skip_video:
        summary_paths = write_pipeline_summary_log(
            out_dir,
            stage2_dir,
            plan,
            manifest,
            final_state,
            result.verification,
            timings,
            combined_dir,
        )
        for summary_path in summary_paths:
            print(f"Saved pipeline summary log: {summary_path}")
        return result
    video_dir = out_dir / "navigation_video"
    video_dir.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    logging.info("Rendering robot navigation video; log: %s", video_dir / "render.log")
    # Isolate bpy rendering from the native agents' Drake/Blender process state.
    # These camera/motion settings reproduce the accepted robot-view video.
    with (video_dir / "render.log").open("w") as video_log:
        subprocess.run(
            [
                sys.executable,
                str(PROJECT / "scripts/render_nav_video.py"),
                "--final-dir",
                str(out_dir),
                "--camera-height",
                "0.50",
                "--speed",
                "0.40",
                "--turn-speed",
                "45",
                "--fps",
                "20",
                "--width",
                "960",
                "--height",
                "540",
            ],
            check=True,
            stdout=video_log,
            stderr=subprocess.STDOUT,
        )
    timings.append(
        {
            "room_id": "__house__",
            "stage": "navigation_video",
            "seconds": time.monotonic() - start,
        }
    )
    (out_dir / "pipeline_timings.json").write_text(json.dumps(timings, indent=2))
    print(f"Saved navigation video: {video_dir / 'robot_navigation.mp4'}")
    summary_paths = write_pipeline_summary_log(
        out_dir=out_dir,
        stage2_dir=stage2_dir,
        plan=plan,
        manifest=manifest,
        final_state=final_state,
        verification=result.verification,
        timings=timings,
        combined_dir=combined_dir,
    )
    for summary_path in summary_paths:
        print(f"Saved pipeline summary log: {summary_path}")
    return result


_SUMMARY_LOG_PATTERN = re.compile(
    r"(Tool called:|Prepared SAM3D object loaded:|CRITIQUE SCORES|Starting .* placement|"
    r"Identified \d+ furniture|Populating furniture:|Manipuland placement complete|"
    r"Furniture placement complete|Layout generation complete|Starting BlenderServer|"
    r"Applying per-furniture postprocessing|postprocessing complete|RESET|rollback|verify)"
)


def _extract_stage_log_events(log_path: Path, stage_label: str) -> list[str]:
    if not log_path.is_file():
        return []
    events = []
    for raw in log_path.read_text(errors="ignore").splitlines():
        match = re.match(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d+\s+-\s+(.*)$", raw)
        if match and _SUMMARY_LOG_PATTERN.search(match.group(2)):
            events.append(f"[{match.group(1)}] [{stage_label}] {match.group(2)}")
    return events


def write_pipeline_summary_log(
    out_dir: Path,
    stage2_dir: Path,
    plan: AnchoredNavPlan,
    manifest: Stage2NavManifest,
    final_state: dict,
    verification,
    timings: list[dict],
    combined_dir: Path,
) -> list[Path]:
    """Write a chronological full-pipeline summary log into the run output directory."""
    run_root = out_dir.parent if out_dir.name == "final" else out_dir
    stage1_dir = run_root / "stage1"
    lines = [
        "=" * 80,
        "SceneSmith Navigation Full Pipeline Execution Log Summary",
        f"Run Directory : {run_root}",
        f"Final Dir     : {out_dir}",
        f"Instruction   : {plan.instruction}",
        f"Robot Profile : {plan.robot_profile.model_dump_json()}",
        "=" * 80,
        "",
    ]

    bp_path = stage1_dir / "blueprint.json"
    if bp_path.is_file():
        bp = json.loads(bp_path.read_text())
        lines.append("--- [STAGE 0] Navigation Planning (NavigationPlanner) ---")
        lines.append(
            f"Obstacles   : level={bp.get('obstacle_level', 'none')}, detours={bp.get('detour_obstacles', [])}"
        )
        lines.append(
            f"Rooms       : {[r['id'] + ' (' + r['room_type'] + ', ' + r['style'] + ')' for r in bp.get('rooms', [])]}"
        )
        lines.append(f"Transitions : {bp.get('transitions', [])}")
        lines.append(f"Segments    : {len(bp.get('segments', []))} segments")
        for seg in bp.get("segments", []):
            lines.append(
                f"  - seg_{seg['seg_id']} [{seg['room_id']}] action={seg['action']} "
                f"len={seg['length_m']}m yaw_delta={seg['turn_angle_deg']} end_blocking={seg['end_blocking']}"
            )
        lines.append(f"Landmarks   : {bp.get('landmarks', [])}")
        lines.append(f"Blacklist   : {bp.get('distractor_blacklist', [])}")
        lines.append("")

    if stage1_dir.is_dir():
        lines.append("--- [STAGE 1] Floor Plan Generation & Corridor Anchoring ---")
        s1_summary = stage1_dir / "run_summary.json"
        if s1_summary.is_file():
            lines.append(f"Summary     : {s1_summary.read_text().strip()}")
        for attempt_log in sorted(stage1_dir.glob("layout_attempt_*/stage1.log")):
            lines.extend(
                _extract_stage_log_events(
                    attempt_log, f"STAGE1/{attempt_log.parent.name}"
                )
            )
        lines.append("")

    lines.append("--- [STAGE 2] Furniture Placement (Preplace + Designer/Critic) ---")
    lines.append(f"Manifest    : locked_object_ids={manifest.locked_object_ids}")
    s2_summary = stage2_dir / "run_summary.json"
    if s2_summary.is_file():
        lines.append(f"Summary     : {s2_summary.read_text().strip()}")
    for room_id in dict.fromkeys(plan.room_id_map.values()):
        room_log = stage2_dir / f"room_{room_id}" / "stage2.log"
        if room_log.is_file():
            lines.append(f"  >> Room: {room_id}")
            lines.extend(_extract_stage_log_events(room_log, f"STAGE2/{room_id}"))
    lines.append("")

    lines.append("--- [STAGE 3-5] Wall / Ceiling / Manipulands (continue_stage35) ---")
    for room_id in dict.fromkeys(plan.room_id_map.values()):
        for st in ("stage3_wall", "stage4_ceiling", "stage5_manipulands"):
            st_log = out_dir / f"room_{room_id}" / st / "stage.log"
            if st_log.is_file():
                lines.append(f"  >> {room_id} / {st}")
                lines.extend(
                    _extract_stage_log_events(st_log, f"{st.upper()}/{room_id}")
                )
    lines.append("")

    lines.append("--- [STAGE 3-5 & VIDEO TIMINGS] ---")
    for item in timings:
        lines.append(
            f"  {item['room_id']:12s} | {item['stage']:18s} | {item['seconds']:8.2f}s"
        )
    lines.append("")

    lines.append("--- [STAGE 6 & FINAL EXPORT SUMMARY] ---")
    for rid, rdata in final_state.get("rooms", {}).items():
        objs = rdata.get("objects", {})
        counts: dict[str, int] = {}
        for obj in objs.values():
            obj_type = obj.get("object_type", "unknown")
            counts[obj_type] = counts.get(obj_type, 0) + 1
        lines.append(f"  Room {rid}: total={len(objs)} -> {counts}")
    lines.append(f"Verification: {verification.model_dump_json()}")
    for label, path in (
        ("house.blend", combined_dir / "house.blend"),
        ("house.glb", combined_dir / "house.glb"),
        ("navigation_video", out_dir / "navigation_video/robot_navigation.mp4"),
    ):
        if path.is_file():
            lines.append(f"{label:12s}: {path.stat().st_size / (1024 * 1024):.2f} MiB")
    lines.append("=" * 80)

    content = "\n".join(lines) + "\n"
    targets = [out_dir / "full_pipeline_summary.log"]
    if out_dir.name == "final":
        targets.append(run_root / "full_pipeline_summary.log")
    for target in targets:
        target.write_text(content, encoding="utf-8")
    return targets


def apply_robot_overrides(model, args):
    changes = {
        name: getattr(args, name)
        for name in ("robot_height", "safe_distance", "min_door_width")
        if getattr(args, name) is not None
    }
    values = model.robot_profile.model_dump() | changes
    profile = RobotProfile.model_validate(values)
    data = model.model_dump()
    data["robot_profile"] = profile.model_dump()
    if isinstance(model, AnchoredNavPlan) and "safe_distance" in changes:
        from shapely.geometry import LineString

        data["corridor_keepout_polys"] = [
            list(
                LineString([s.start_xy, s.end_xy])
                .buffer(profile.safe_distance)
                .exterior.coords
            )
            for s in model.anchored_segments
            if s.effective_length_m
        ]
    return type(model).model_validate(data)


def _parse_obstacle_levels(raw_values) -> list[str]:
    levels = []
    for item in raw_values or ["none"]:
        for part in str(item).split(","):
            level = part.strip()
            if not level:
                continue
            if level not in {"none", "low", "high"}:
                raise ValueError(f"Unsupported obstacle_level: {level}")
            if level not in levels:
                levels.append(level)
    if not levels:
        raise ValueError("Provide at least one obstacle level")
    return levels


def _run_records_batch(args, records):
    out = args.out_dir.resolve()
    out.mkdir(parents=True, exist_ok=True)
    results = []

    def generate(record):
        scene_dir = out / record["id"]
        scene_dir.mkdir(parents=True, exist_ok=True)
        command = [
            sys.executable,
            "-u",
            "-m",
            "scenesmith.navigation.pipeline",
            "--prompt",
            record["prompt"],
            "--out-dir",
            str(scene_dir),
            "--stop-after-stage",
            str(args.stop_after_stage),
            "--obstacle-level",
            record["obstacle_level"],
            "--kit-seed",
            str(args.kit_seed),
        ]
        if args.stop_after_stage == 4 or args.kit_library is None:
            command.append("--no-bundle-cache")
        else:
            command.extend(["--bundle-cache", str(args.kit_library.resolve())])
        if args.skip_video:
            command.append("--skip-video")
        command.extend(
            [
                "--stage5-engine",
                args.stage5_engine,
                "--stage5-jobs",
                str(args.stage5_jobs),
                "--stage5-asset-workers",
                str(args.stage5_asset_workers),
            ]
        )
        if args.furniture_prompts:
            command.extend(
                ["--furniture-prompts", str(args.furniture_prompts.resolve())]
            )
        if args.parallel_rooms > 1:
            command.extend(["--parallel-rooms", str(args.parallel_rooms)])
        for name in ("robot_height", "safe_distance", "min_door_width"):
            value = getattr(args, name)
            if value is not None:
                command.extend(["--" + name.replace("_", "-"), str(value)])
        log_path = scene_dir / "pipeline.log"
        print(
            f"Generating {record['id']}: {record['prompt']} | log: {log_path}",
            flush=True,
        )
        started = time.monotonic()
        with log_path.open("w") as log:
            process = subprocess.run(
                command, cwd=PROJECT, stdout=log, stderr=subprocess.STDOUT
            )
        print(f"Finished {record['id']}: returncode={process.returncode}", flush=True)
        return dict(
            id=record["id"],
            prompt=record["prompt"],
            obstacle_level=record["obstacle_level"],
            returncode=process.returncode,
            seconds=time.monotonic() - started,
            out_dir=str(scene_dir),
        )

    # Only the parent thread writes the summary; each worker owns a separate log.
    with ThreadPoolExecutor(max_workers=args.jobs) as executor:
        futures = [executor.submit(generate, record) for record in records]
        completed = {}
        for future in as_completed(futures):
            result = future.result()
            completed[result["id"]] = result
            results = [completed[r["id"]] for r in records if r["id"] in completed]
            (out / "batch_summary.json").write_text(
                json.dumps(results, ensure_ascii=False, indent=2)
            )
    if any(result["returncode"] != 0 for result in results):
        raise SystemExit(1)


def run_prompt_batch(args, default_levels: list[str]):
    """Run independent prompts in isolated child processes with bounded concurrency."""
    raw_records = json.loads(args.prompts_file.read_text())
    if not isinstance(raw_records, list) or not raw_records:
        raise ValueError(
            "--prompts-file must contain a nonempty JSON list of {id, prompt}"
        )
    ids = set()
    records = []
    for record in raw_records:
        scene_id, prompt = record["id"], record["prompt"]
        if not re.fullmatch(r"[A-Za-z0-9_-]+", scene_id) or scene_id in ids:
            raise ValueError(
                "Each scene id must be unique and contain only letters, digits, _ or -"
            )
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("Each scene requires a nonempty navigation prompt")
        ids.add(scene_id)
        if "obstacle_levels" in record:
            rec_levels = _parse_obstacle_levels(record["obstacle_levels"])
        elif "obstacle_level" in record:
            rec_levels = _parse_obstacle_levels([record["obstacle_level"]])
        else:
            rec_levels = default_levels
        for level in rec_levels:
            item_id = scene_id if len(rec_levels) == 1 else f"{scene_id}_{level}"
            records.append(dict(id=item_id, prompt=prompt, obstacle_level=level))
    _run_records_batch(args, records)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    entry = parser.add_mutually_exclusive_group(required=True)
    entry.add_argument("--prompt")
    entry.add_argument("--blueprint", type=Path)
    entry.add_argument("--stage2-dir", type=Path)
    entry.add_argument(
        "--stage4-dir",
        type=Path,
        help="Copy a Stage 4 checkpoint and run Stage 5 only, then verify/export",
    )
    entry.add_argument(
        "--prompts-file",
        type=Path,
        help="JSON list of {id, prompt}; generate one independent scene per entry",
    )
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument(
        "--jobs",
        type=int,
        default=1,
        help="Concurrent scene subprocesses for --prompts-file (default: 1)",
    )
    parser.add_argument(
        "--parallel-rooms",
        type=int,
        default=1,
        help="Concurrent room subprocesses per scene for Stage 2 and Stage 3-4 (default: 1)",
    )
    parser.add_argument(
        "--room-id",
        help="Run one room worker; --out-dir is the exact shared stage directory",
    )
    parser.add_argument("--num-workers", type=int, default=1)
    parser.add_argument("--robot-height", type=float)
    parser.add_argument("--safe-distance", type=float)
    parser.add_argument("--min-door-width", type=float)
    parser.add_argument(
        "--obstacle-level",
        nargs="+",
        default=["none"],
        help="One or more complexity tiers from {none, low, high} (space- or comma-separated)",
    )
    from .bundle_cache import DEFAULT_BUNDLE_DIR

    parser.add_argument(
        "--kit-library", "--bundle-cache", type=Path, default=DEFAULT_BUNDLE_DIR
    )
    parser.add_argument(
        "--no-bundle-cache", dest="kit_library", action="store_const", const=None
    )
    parser.add_argument("--kit-seed", type=int, default=0)
    parser.add_argument(
        "--stop-after-stage",
        type=int,
        choices=(4, 5),
        default=5,
        help="4: disable bundles, save all rooms through ceiling placement, skip Stage 5/video",
    )
    parser.add_argument(
        "--skip-video",
        action="store_true",
        help="Skip video rendering after final verification",
    )
    parser.add_argument(
        "--stage5-engine", choices=("native", "combo", "parallel"), default="native"
    )
    parser.add_argument(
        "--furniture-prompts",
        type=Path,
        help="Furniture prompt list (combo) or stage5_prompts.json (parallel)",
    )
    parser.add_argument(
        "--stage5-manifest",
        type=Path,
        help="Machine metadata stage5_furniture_manifest.json (parallel)",
    )
    parser.add_argument(
        "--stage5-jobs",
        type=int,
        default=2,
        help="Concurrent furniture subprocesses in combo Stage 5",
    )
    parser.add_argument(
        "--stage5-asset-workers",
        type=int,
        default=4,
        help="Concurrent asset retrieval workers per furniture",
    )
    args = parser.parse_args()
    if args.stage4_dir and args.stop_after_stage == 4:
        parser.error(
            "--stage4-dir resumes Stage 5; it cannot be combined with --stop-after-stage 4"
        )
    if (
        args.stage5_engine in {"combo", "parallel"}
        and args.stop_after_stage == 5
        and not args.furniture_prompts
    ):
        parser.error("--stage5-engine combo/parallel requires --furniture-prompts")
    if (
        args.stage5_engine == "parallel"
        and args.stop_after_stage == 5
        and not args.stage5_manifest
    ):
        parser.error("--stage5-engine parallel requires --stage5-manifest")
    if min(args.stage5_jobs, args.stage5_asset_workers) < 1:
        parser.error("Stage 5 worker counts must be positive")
    if (
        args.stage5_engine == "parallel"
        and args.stop_after_stage == 5
        and not args.stage4_dir
    ):
        parser.error("--stage5-engine parallel requires --stage4-dir")
    if args.jobs < 1 or args.parallel_rooms < 1 or args.num_workers < 1:
        parser.error("--jobs, --parallel-rooms, and --num-workers must be positive")
    if args.room_id and not (args.stage2_dir or args.stage4_dir):
        parser.error("--room-id requires --stage2-dir or --stage4-dir")
    try:
        obstacle_levels = _parse_obstacle_levels(args.obstacle_level)
    except ValueError as exc:
        parser.error(str(exc))
    if args.prompts_file:
        run_prompt_batch(args, obstacle_levels)
        return
    if args.prompt and len(obstacle_levels) > 1:
        _run_records_batch(
            args,
            [
                dict(id=level, prompt=args.prompt, obstacle_level=level)
                for level in obstacle_levels
            ],
        )
        return
    if len(obstacle_levels) > 1:
        parser.error(
            "Multiple --obstacle-level values require --prompt or --prompts-file"
        )
    generation_started = time.monotonic()
    out = args.out_dir.resolve()
    source = args.stage4_dir or args.stage2_dir
    source = source.resolve() if source else None
    blueprint_path = args.blueprint.resolve() if args.blueprint else None
    furniture_prompts = (
        args.furniture_prompts.resolve() if args.furniture_prompts else None
    )
    kit_library = args.kit_library.resolve() if args.kit_library else None
    if args.stop_after_stage == 4:
        kit_library = None
    os.chdir(PROJECT)
    os.environ.setdefault("MPLCONFIGDIR", str(PROJECT / "outputs/.matplotlib"))
    for name in ("NO_PROXY", "no_proxy"):
        os.environ[name] = os.environ.get(name, "") + ",localhost,127.0.0.1"
    if os.environ.get("SCENESMITH_PROXY_URL"):
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            os.environ[name] = os.environ["SCENESMITH_PROXY_URL"]
    os.environ["SCENESMITH_LLM_PROVIDER"] = "deepseek"
    from omegaconf import OmegaConf

    from scenesmith.utils.local_credentials import load_deepseek_credentials
    from scenesmith.utils.omegaconf import register_resolvers

    load_deepseek_credentials()
    if not OmegaConf.has_resolver("not"):
        register_resolvers()
    logging.basicConfig(level=logging.INFO)
    if source is None:
        from .planner import NavigationPlanner
        from .stage1_runner import run as run_stage1
        from .stage2_runner import run as run_stage2

        if blueprint_path:
            blueprint = NavBlueprint.model_validate_json(blueprint_path.read_text())
            blueprint = apply_robot_overrides(blueprint, args)
        else:
            options = {
                k: getattr(args, k)
                for k in ("robot_height", "safe_distance", "min_door_width")
                if getattr(args, k) is not None
            }
            blueprint = NavigationPlanner(
                robot_profile=RobotProfile(**options),
                obstacle_level=obstacle_levels[0],
            ).plan(args.prompt)
        run_stage1(blueprint, out / "stage1")
        stage2_kwargs = dict(kit_library=kit_library, kit_seed=args.kit_seed)
        if args.parallel_rooms > 1:
            stage2_kwargs["parallel_rooms"] = args.parallel_rooms
        run_stage2(out / "stage1", out / "stage2", **stage2_kwargs)
        source = out / "stage2"
    stage35_kwargs = dict(
        robot_overrides=args,
        generation_started=generation_started,
        start_stage=5 if args.stage4_dir else 3,
        stop_after_stage=args.stop_after_stage,
        skip_video=args.skip_video,
        stage5_engine=args.stage5_engine,
        furniture_prompts=furniture_prompts,
        stage5_manifest=(
            args.stage5_manifest.resolve() if args.stage5_manifest else None
        ),
        stage5_jobs=args.stage5_jobs,
        stage5_asset_workers=args.stage5_asset_workers,
    )
    if args.parallel_rooms > 1:
        stage35_kwargs["parallel_rooms"] = args.parallel_rooms
    if args.room_id is not None:
        stage35_kwargs["room_id"] = args.room_id
        stage35_kwargs["num_workers"] = args.num_workers
    # The parent already passes its resolved stage directory to room workers.
    # Appending again writes results into stage4/stage4 (or final/final), so
    # the parent cannot find them and workers miss the shared seed checkpoint.
    stage_out = (
        out
        if args.room_id is not None
        else out / ("stage4" if args.stop_after_stage == 4 else "final")
    )
    continue_stage35(source, stage_out, **stage35_kwargs)


if __name__ == "__main__":
    main()
