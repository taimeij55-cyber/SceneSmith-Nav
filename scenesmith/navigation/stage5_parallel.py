"""One Stage 5 agent, parallel furniture workers, deterministic local repair."""

import argparse
import asyncio
import hashlib
import json
import logging
import math
import os
import threading
import time

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Annotated

import numpy as np

from pydantic import BaseModel, ConfigDict, Field
from scipy.spatial.transform import Rotation
from shapely import affinity
from shapely.geometry import Polygon, box
from shapely.ops import unary_union

from scenesmith.asset_combos import bounds as asset_bounds, pose_dict, pose_matrix

from .corridor_anchor import AnchoredNavPlan, extract_layout_2d
from .stage2_constraints import (
    Stage2NavManifest,
    bbox_projection,
    is_blacklisted_asset,
    violates_corridor_keepout,
    violates_landmark_proximity,
)
from .stage5_tasks import occupied_on_surface, room_origins, world_matrix

Positive = Annotated[float, Field(gt=0, allow_inf_nan=False)]
Finite = Annotated[float, Field(allow_inf_nan=False)]


class ItemPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asset_query: str = Field(min_length=1)
    target_size_xyz: tuple[Positive, Positive, Positive]
    surface_id: str
    local_xy: tuple[Finite, Finite]
    local_yaw_deg: Finite = 0


class SurfacePlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    room_id: str
    furniture_id: str
    items: list[ItemPlan]


class Stage5Result(BaseModel):
    placed_items: list[dict]
    skipped_items: list[dict]
    timing: dict
    scene_state_path: str
    verification: dict | None = None


class NativeRetriever:
    """Per-thread read-only search handles; materialization uses native file locks."""

    def __init__(self, out_dir):
        self.out_dir = Path(out_dir)
        self.local = threading.local()

    def library(self):
        if not hasattr(self.local, "library"):
            from scenesmith.agent_utils.sam3d_objects import Sam3DObjects

            self.local.library = Sam3DObjects(
                dict(cache_dir="data/scenesmith_sam3d", resize=False, top_k=16)
            )
        return self.local.library

    def search(self, query, size, top_k):
        return [
            dict(
                row=row,
                bbox_min=row["bbox_min_xyz"],
                bbox_max=row["bbox_max_xyz"],
                name=row["name"],
                description=row.get("description", ""),
            )
            for row in self.library().search(
                query, "manipuland", list(size), top_k=top_k
            )
        ]

    def materialize(self, candidate, destination, scale):
        sdf, visual, lo, hi, native_scale = self.library().copy_to(
            candidate["row"], destination
        )
        # Corrupt asset files are operational errors, not geometric misses.
        from xml.etree import ElementTree

        ElementTree.parse(sdf)
        json.loads(Path(visual).read_text())  # Prepared library visuals are glTF JSON.
        if scale != 1:
            from scenesmith.agent_utils.sdf_generator import rescale_sdf

            rescale_sdf(sdf_path=sdf, scale_factor=scale)
        return dict(
            geometry_path=str(visual),
            sdf_path=str(sdf),
            metadata=dict(
                asset_source="sam3d_objects", object_uid=candidate["row"]["object_uid"]
            ),
            scale_factor=native_scale * scale,
        )


def spiral_points(preferred, polygon, step=0.04):
    """Outward radial spiral sampled on a 4cm lattice inside the support bounds."""
    x0, y0, x1, y1 = polygon.bounds
    yield np.asarray(preferred, dtype=float)
    # Only enumerate lattice points inside this surface, even if the proposed
    # center is outside it. Radial order gives the nearest feasible sample first.
    ix0, ix1 = math.ceil((x0 - preferred[0]) / step), math.floor(
        (x1 - preferred[0]) / step
    )
    iy0, iy1 = math.ceil((y0 - preferred[1]) / step), math.floor(
        (y1 - preferred[1]) / step
    )
    offsets = [
        (i, j) for i in range(ix0, ix1 + 1) for j in range(iy0, iy1 + 1) if i or j
    ]
    for i, j in sorted(
        offsets, key=lambda p: (p[0] * p[0] + p[1] * p[1], math.atan2(p[1], p[0]))
    ):
        yield np.asarray(preferred) + np.array([i, j]) * step


def fit_candidate(candidate, item, surface, occupied, scale):
    safe = Polygon(surface["polygon_xy"]).buffer(-0.03)
    if safe.is_empty:
        return None
    lo, hi = (
        np.asarray(candidate["bbox_min"]) * scale,
        np.asarray(candidate["bbox_max"]) * scale,
    )
    width, depth, height = hi - lo
    if height > surface["max_height_m"] + 1e-9:
        return None
    footprint = box(-width / 2, -depth / 2, width / 2, depth / 2)
    variants = []
    sx0, sy0, sx1, sy1 = safe.bounds
    for yaw in dict.fromkeys((item.local_yaw_deg, item.local_yaw_deg + 90, 0.0, 90.0)):
        rotated = affinity.rotate(footprint, yaw, origin=(0, 0))
        bx0, by0, bx1, by1 = rotated.bounds
        if bx1 - bx0 <= sx1 - sx0 and by1 - by0 <= sy1 - sy0:
            variants.append((yaw, rotated))
    if not variants:
        return None
    # Only polygons are used here. No rendering, mesh loading or simulation.
    for point in spiral_points(item.local_xy, safe):
        for yaw, rotated in variants:
            moved = affinity.translate(
                rotated, xoff=float(point[0]), yoff=float(point[1])
            )
            if not safe.covers(moved) or any(
                moved.intersection(p).area > 1e-8 for p in occupied
            ):
                continue
            local = np.eye(4)
            local[:3, :3] = Rotation.from_euler("z", yaw, degrees=True).as_matrix()
            center = (lo + hi) / 2
            local[:3, 3] = [*point, 0.001]
            local[:2, 3] -= (local[:3, :3] @ center)[:2]
            local[2, 3] -= lo[2]
            return dict(
                local_xy=point.tolist(),
                local_yaw_deg=float(yaw),
                local_transform=local.tolist(),
                footprint_xy=[list(p) for p in moved.exterior.coords],
                scale=scale,
                bbox_min=lo.tolist(),
                bbox_max=hi.tolist(),
            )
    return None


def _is_upright_aspect_mismatch(candidate_extent, target_extent):
    """Reject upright thin-base candidates when the plan requested a flat resting item."""
    req_min_xy = min(float(target_extent[0]), float(target_extent[1]))
    cand_min_xy = min(float(candidate_extent[0]), float(candidate_extent[1]))
    if req_min_xy <= 1e-6 or cand_min_xy <= 1e-6:
        return False
    req_aspect = float(target_extent[2]) / req_min_xy
    cand_aspect = float(candidate_extent[2]) / cand_min_xy
    return req_aspect <= 0.75 and cand_aspect > max(1.8, req_aspect * 3.0)


def populate_worker(task, plan, retriever, top_k, output_dir, seed_items=()):
    started = time.perf_counter()
    logging.info(
        "Stage 5 worker start: %s/%s (%d planned items)",
        plan.room_id,
        plan.furniture_id,
        len(plan.items),
    )
    surfaces = {s["surface_id"]: s for s in task["surfaces"]}
    occupied = {
        sid: [box(*p["local_bbox_xy"]) for p in s["occupied_footprints"]]
        for sid, s in surfaces.items()
    }
    for placed in seed_items:
        occupied[placed["surface_id"]].append(Polygon(placed["footprint_xy"]))
    placed, skipped = [], []
    items = sorted(
        plan.items, key=lambda item: -item.target_size_xyz[0] * item.target_size_xyz[1]
    )
    for index, item in enumerate(items):
        if item.surface_id not in surfaces:
            raise ValueError(
                f"Unknown support surface: {plan.furniture_id}/{item.surface_id}"
            )
        surface = surfaces[item.surface_id]
        skip = dict(
            room_id=plan.room_id,
            furniture_id=plan.furniture_id,
            asset_query=item.asset_query,
            target_size_xyz=list(item.target_size_xyz),
        )
        if is_blacklisted_asset({"name": item.asset_query}, task["forbidden_queries"]):
            skipped.append(skip | dict(reason="landmark_1.5m_conflict"))
            continue
        candidates = retriever.search(item.asset_query, item.target_size_xyz, top_k)[
            :top_k
        ]
        fit = None
        candidate_failures = []
        for rank, candidate in enumerate(candidates, 1):
            if is_blacklisted_asset(candidate, task["forbidden_queries"]):
                candidate_failures.append(
                    dict(rank=rank, reason="landmark_1.5m_conflict")
                )
                continue
            cand_extent = np.asarray(candidate["bbox_max"]) - np.asarray(
                candidate["bbox_min"]
            )
            if _is_upright_aspect_mismatch(cand_extent, item.target_size_xyz):
                candidate_failures.append(
                    dict(
                        rank=rank,
                        reason="orientation_aspect_mismatch",
                        candidate_size_xyz=[round(float(v), 3) for v in cand_extent],
                    )
                )
                continue
            height = float(cand_extent[2])
            if height > surface["max_height_m"] * 1.15 + 1e-9:
                candidate_failures.append(
                    dict(
                        rank=rank,
                        reason="height_exceeds_limit",
                        height_m=height,
                        max_height_m=surface["max_height_m"],
                    )
                )
                continue
            base_scale = min(1.0, surface["max_height_m"] / height)
            if base_scale < 0.85:
                continue
            for scale in dict.fromkeys([base_scale, 0.85]):
                fit = fit_candidate(
                    candidate, item, surface, occupied[item.surface_id], scale
                )
                if fit is not None:
                    break
            if fit is None:
                candidate_failures.append(
                    dict(rank=rank, reason="no_space_after_rotation_search_shrink")
                )
                continue
            idx = len(seed_items) + len(placed)
            short_hash = hashlib.blake2b(
                f"{plan.room_id}\0{plan.furniture_id}\0{idx}".encode("utf-8"),
                digest_size=4,
            ).hexdigest()
            oid = f"parallel5__{plan.room_id}__{plan.furniture_id}__{idx:03d}_{short_hash}"
            destination = Path(output_dir) / oid
            paths = retriever.materialize(candidate, destination, fit["scale"])
            placed.append(
                skip
                | fit
                | paths
                | dict(
                    object_id=oid,
                    surface_id=item.surface_id,
                    top_k_rank=rank,
                    name=candidate.get("name", item.asset_query),
                    description=candidate.get("description") or item.asset_query,
                    surface_world_pose=surface["surface_world_pose"],
                )
            )
            occupied[item.surface_id].append(Polygon(fit["footprint_xy"]))
            break
        if fit is None:
            skipped.append(
                skip
                | dict(
                    reason=(
                        "no_candidates"
                        if not candidates
                        else "no_valid_candidate_placement"
                    ),
                    candidate_failures=candidate_failures,
                )
            )
    remaining = {
        sid: max(
            0.0,
            Polygon(surfaces[sid]["polygon_xy"])
            .buffer(-0.03)
            .difference(unary_union(polygons))
            .area,
        )
        for sid, polygons in occupied.items()
    }
    logging.info(
        "Stage 5 worker done: %s/%s, placed=%d skipped=%d seconds=%.3f",
        plan.room_id,
        plan.furniture_id,
        len(placed),
        len(skipped),
        time.perf_counter() - started,
    )
    return dict(
        room_id=plan.room_id,
        furniture_id=plan.furniture_id,
        placed_items=placed,
        skipped_items=skipped,
        remaining_area_m2=remaining,
        seconds=time.perf_counter() - started,
    )


class ParallelEngine:
    def __init__(self, tasks, retriever, out_dir, max_workers, top_k):
        self.tasks = {(t["room_id"], t["furniture_id"]): t for t in tasks}
        if len(self.tasks) != len(tasks):
            raise ValueError("Duplicate furniture tasks")
        self.retriever, self.out_dir = retriever, Path(out_dir)
        self.max_workers, self.top_k = max_workers, top_k
        self.results, self.batches = [], []
        self.parallel_wall = 0.0
        self.allowed = set(self.tasks)

    def batch_populate_surfaces(self, plans):
        plans = [
            p if isinstance(p, SurfacePlan) else SurfacePlan.model_validate(p)
            for p in plans
        ]
        keys = [(p.room_id, p.furniture_id) for p in plans]
        if len(keys) != len(set(keys)) or set(keys) != self.allowed:
            raise ValueError(
                "One batch must cover each requested furniture exactly once"
            )
        seeds = {
            key: [
                p
                for result in self.results
                for p in result["placed_items"]
                if (p["room_id"], p["furniture_id"]) == key
            ]
            for key in keys
        }
        self.batches.append([p.model_dump() for p in plans])
        (self.out_dir / "stage5_plans.json").write_text(
            json.dumps(self.batches, indent=2)
        )
        started = time.perf_counter()
        with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            futures = [
                pool.submit(
                    populate_worker,
                    self.tasks[key],
                    plan,
                    self.retriever,
                    self.top_k,
                    self.out_dir / "assets",
                    seeds[key],
                )
                for key, plan in zip(keys, plans)
            ]
            results = [future.result() for future in futures]
        self.parallel_wall += time.perf_counter() - started
        self.results.extend(results)
        return self.feedback(results)

    @staticmethod
    def feedback(results):
        return [
            dict(
                room_id=r["room_id"],
                furniture_id=r["furniture_id"],
                placed_items=[
                    {
                        k: p[k]
                        for k in ("asset_query", "local_xy", "surface_id", "top_k_rank")
                    }
                    for p in r["placed_items"]
                ],
                skipped_items=r["skipped_items"],
                remaining_area_m2=r["remaining_area_m2"],
            )
            for r in results
        ]


async def run_agent(engine, settings):
    """A single persistent Agent; one batch tool call per round, at most two rounds."""
    from agents import Agent, ModelSettings, RunConfig, Runner, function_tool

    from scenesmith.utils.llm_provider import agent_model

    called = False

    async def batch_populate_surfaces(plans: list[SurfacePlan]) -> str:
        """Populate every requested furniture in one batch; workers handle geometry and candidate repair."""
        nonlocal called
        if called:
            raise ValueError("Only one batch tool call is allowed per round")
        called = True
        feedback = engine.batch_populate_surfaces(plans)
        return json.dumps(feedback, ensure_ascii=False)

    agent = Agent(
        name="Stage5SurfaceCoordinator",
        model=agent_model(os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")),
        model_settings=ModelSettings(parallel_tool_calls=False),
        instructions=(
            "Plan small objects on existing furniture. You are the only Stage 5 agent. "
            "Call batch_populate_surfaces exactly once with all requested furniture this round. "
            "Select only the given surface_id values. local_xy are METERS in the surface frame, "
            "center at (0,0), top at z=0. Respect max_height_m, polygon, existing occupied_footprints "
            "and 0.03m edge margin. Use concise English asset_query and realistic target_size_xyz. "
            "Do not use forbidden_queries or add extra furniture. Choose moderate quantities when unspecified. "
            "Each item is directly supported by a furniture surface: for a stack retrieve one book stack "
            "asset; do not encode individual stacked books at identical coordinates. "
            "Workers rotate, search local space, shrink by at most 15%, and try Top-16 candidates. "
            "If asked for one supplementary round, only replace failed items (use smaller flat "
            "target_size_xyz fitting surface_size_xy with 0.06m total margin when orientation_aspect_mismatch "
            "or placement space fails); never repeat placed ones. Do not replace skipped landmark_1.5m_conflict "
            "items. Return a brief summary after tool completion."
        ),
        tools=[function_tool(failure_error_function=None)(batch_populate_surfaces)],
    )
    # source_surface carries meshes; the agent only needs the centered polygon and dimensions.
    tasks = [
        {k: v for k, v in task.items() if k != "surfaces"}
        | dict(
            surfaces=[
                {k: v for k, v in s.items() if k != "source_surface"}
                for s in task["surfaces"]
            ]
        )
        for task in engine.tasks.values()
    ]
    inputs = json.dumps(
        dict(room_style=settings["room_style"], tasks=tasks), ensure_ascii=False
    )
    llm_seconds = 0.0
    for round_index in range(min(2, settings["max_rounds"])):
        called = False
        before_wall, before_len = engine.parallel_wall, len(engine.results)
        start = time.perf_counter()
        result = await Runner.run(
            agent,
            input=inputs,
            max_turns=3,
            run_config=RunConfig(tracing_disabled=True),
        )
        llm_seconds += max(
            0.0, time.perf_counter() - start - (engine.parallel_wall - before_wall)
        )
        if not called:
            raise ValueError("Stage 5 agent did not call batch_populate_surfaces")
        failures = [
            r
            for r in engine.results[before_len:]
            if any(s["reason"] != "landmark_1.5m_conflict" for s in r["skipped_items"])
        ]
        if not failures:
            break
        engine.allowed = {(r["room_id"], r["furniture_id"]) for r in failures}
        inputs = result.to_input_list() + [
            dict(
                role="user",
                content=(
                    "One supplementary batch for ONLY these furniture; retain successful items: "
                    + json.dumps(engine.feedback(failures), ensure_ascii=False)
                ),
            )
        ]
    return llm_seconds


def merge_items(state, plan, tasks, results):
    """Only the coordinator mutates the global house; workers produce local records."""
    origins = room_origins(state)
    layout = extract_layout_2d(state["layout"])
    rooms = {r.id: Polygon(r.polygon_xy) for r in layout.rooms}
    added, skipped = [], []
    task_map = {(t["room_id"], t["furniture_id"]): t for t in tasks}
    for result in results:
        for item in result["placed_items"]:
            rid, oid = item["room_id"], item["object_id"]
            world = pose_matrix(item["surface_world_pose"]) @ np.asarray(
                item["local_transform"]
            )
            bounds = item["bbox_min"], item["bbox_max"]
            footprint = bbox_projection(bounds, world)
            reason = None
            if violates_landmark_proximity(
                item, footprint, rid, plan, exclusion_radius_m=1.5
            ):
                reason = "landmark_1.5m_conflict"
            elif violates_corridor_keepout(bounds, world, plan):
                reason = "navigation_corridor_conflict"
            elif not rooms[rid].buffer(1e-8).covers(footprint):
                reason = "outside_room"
            else:
                _, zlo, zhi = asset_bounds(
                    dict(bbox_min=bounds[0], bbox_max=bounds[1]), world
                )
                for other_id, other in state["rooms"][rid]["objects"].items():
                    if other_id == item["furniture_id"] or other["object_type"] in {
                        "wall",
                        "floor",
                    }:
                        continue
                    projected, olo, ohi = asset_bounds(
                        other, world_matrix(other, origins[rid])
                    )
                    if (
                        min(zhi, ohi) - max(zlo, olo) > 1e-4
                        and projected.intersection(footprint).area > 1e-8
                    ):
                        reason = "overlap_with_scene"
                        break
            if reason:
                skipped.append(
                    dict(
                        asset_query=item["asset_query"],
                        room_id=rid,
                        furniture_id=item["furniture_id"],
                        reason=reason,
                        target_size_xyz=item["target_size_xyz"],
                    )
                )
                continue
            local = world.copy()
            local[:3, 3] -= origins[rid]
            record = dict(
                object_id=oid,
                object_type="manipuland",
                name=item["name"],
                description=item["description"],
                transform=pose_dict(local),
                geometry_path=item.get("geometry_path"),
                sdf_path=item.get("sdf_path"),
                image_path=None,
                support_surfaces=[],
                bbox_min=item["bbox_min"],
                bbox_max=item["bbox_max"],
                immutable=False,
                scale_factor=item.get("scale_factor", item["scale"]),
                metadata=item.get("metadata", {})
                | dict(
                    stage5_engine="parallel",
                    stage5_support_id=item["furniture_id"],
                    asset_query=item["asset_query"],
                ),
                placement_info=dict(
                    parent_surface_id=item["surface_id"],
                    position_2d=item["local_xy"],
                    rotation_2d=math.radians(item["local_yaw_deg"]),
                    placement_method="parallel_stage5",
                ),
            )
            state["rooms"][rid]["objects"][oid] = record
            support = state["rooms"][rid]["objects"][item["furniture_id"]]
            support["support_surfaces"] = [
                s["source_surface"]
                for s in task_map[(rid, item["furniture_id"])]["surfaces"]
            ]
            added.append(item | dict(position_xyz=world[:3, 3].tolist()))
    return added, skipped


def settle_and_export(state, plan, manifest, output_dir, new_ids, cfg=None):
    import bpy  # noqa: F401

    from hydra import compose, initialize_config_dir

    from scenesmith.agent_utils.house import HouseScene
    from scenesmith.agent_utils.physical_feasibility import apply_forward_simulation

    from .stage35_constraints import prepare_navigation
    from .verifier import verify_scene

    if cfg is None:
        from omegaconf import OmegaConf

        from scenesmith.utils.omegaconf import register_resolvers

        if not OmegaConf.has_resolver("not"):
            register_resolvers()
        with initialize_config_dir(
            version_base=None,
            config_dir=str(Path(__file__).resolve().parents[2] / "configurations"),
        ):
            cfg = compose(config_name="config_sam3d_objects_158")
    house = HouseScene.from_state_dict(state, house_dir=output_dir)
    post_skipped = []
    for rid, scene in house.rooms.items():
        prepare_navigation(scene, plan, house.layout, manifest)
        if not any(oid in scene.objects for oid in new_ids):
            continue
        scene, removed = apply_forward_simulation(
            scene, weld_furniture=True, remove_fallen_manipulands=True
        )
        scene.nav_constraints.check_restore(scene.to_state_dict())
        for oid in list(scene.objects):
            if oid not in new_ids:
                continue
            obj = scene.objects[oid]
            world = scene.nav_constraints.world_pose(obj)
            footprint = bbox_projection((obj.bbox_min, obj.bbox_max), world)
            reason = None
            if violates_corridor_keepout((obj.bbox_min, obj.bbox_max), world, plan):
                reason = "post_settle_corridor_conflict"
            elif violates_landmark_proximity(
                obj, footprint, rid, plan, exclusion_radius_m=1.5
            ):
                reason = "landmark_1.5m_conflict"
            elif not scene.nav_constraints.room.buffer(1e-8).covers(footprint):
                reason = "post_settle_outside_room"
            if reason:
                scene.remove_object(oid)
                post_skipped.append(dict(object_id=oid, reason=reason))
        post_skipped.extend(
            dict(object_id=str(oid), reason="settle_removed") for oid in removed
        )
    state = house.to_state_dict()
    (output_dir / "scene_state.json").write_text(json.dumps(state, indent=2))
    # A resumed checkpoint contains Stage 4 exports; never accept stale files
    # as evidence that a failed Stage 5 export succeeded.
    for name in ("house.blend", "house.glb"):
        (output_dir / "combined_house" / name).unlink(missing_ok=True)
    combined = house.assemble(cfg=cfg)
    if (
        not (combined / "house.blend").is_file()
        or not (combined / "house.glb").is_file()
    ):
        raise RuntimeError("Final Blender/GLB export did not produce both scene files")
    (output_dir / "stage2_manifest.json").write_text(manifest.model_dump_json(indent=2))
    gt = verify_scene(state, plan, manifest, output_dir)
    return state, gt.verification.model_dump(), post_skipped


def load_stage5_tasks(manifest_json_path, prompts_json_path):
    """Join human instructions to machine metadata without modifying either file."""
    settings = json.loads(Path(manifest_json_path).read_text())
    editable = json.loads(Path(prompts_json_path).read_text())
    furniture_ids = [t["furniture_id"] for t in settings["tasks"]]
    if len(set(furniture_ids)) != len(furniture_ids):
        raise ValueError(
            "Duplicate furniture_id in manifest; prompt keys must be unique across rooms"
        )
    unknown = editable["prompts"].keys() - set(furniture_ids)
    if unknown:
        raise ValueError(
            f"Unknown furniture_id in prompts (check spelling): {sorted(unknown)}"
        )
    settings["room_style"] = editable["room_style"]
    settings["tasks"] = [
        dict(
            task,
            furniture_id=task.get("object_id", task["furniture_id"]),
            prompt=editable["prompts"][task["furniture_id"]]["prompt"],
        )
        for task in settings["tasks"]
        if editable["prompts"].get(task["furniture_id"], {}).get("prompt", "").strip()
    ]
    return settings


def run_parallel_stage5(
    scene_state_path,
    anchored_plan_path,
    manifest_json_path,
    prompts_json_path,
    *,
    output_dir=None,
    retriever=None,
    planner=None,
    finalizer=None,
    manifest=None,
    cfg=None,
):
    """Injectable planner/retriever/finalizer enable offline performance acceptance."""
    start = time.perf_counter()
    settings = load_stage5_tasks(manifest_json_path, prompts_json_path)
    scene_state_path, anchored_plan_path = Path(scene_state_path), Path(
        anchored_plan_path
    )
    output_dir = Path(output_dir) if output_dir else scene_state_path.parent
    output_dir.mkdir(parents=True, exist_ok=True)
    if output_dir.resolve() != scene_state_path.parent.resolve():
        from .pipeline import copy_navigation_checkpoint

        state = copy_navigation_checkpoint(scene_state_path.parent, output_dir)
    else:
        state = json.loads(scene_state_path.read_text())
    plan = AnchoredNavPlan.model_validate_json(anchored_plan_path.read_text())
    if (
        settings["max_workers"] < 1
        or settings["max_rounds"] < 1
        or settings["retrieval_top_k"] != 16
    ):
        raise ValueError(
            "max_workers/max_rounds must be positive; retrieval_top_k must be 16"
        )
    tasks = [
        t
        for t in settings["tasks"]
        if t["prompt"].strip()
        and not state["rooms"][t["room_id"]]["objects"][t["furniture_id"]][
            "metadata"
        ].get("surface_populated")
    ]
    origins = room_origins(state)
    for task in tasks:
        # Recompute occupancy after priority surface landmarks have been installed.
        for surface in task["surfaces"]:
            surface["occupied_footprints"] = occupied_on_surface(
                state["rooms"][task["room_id"]],
                origins[task["room_id"]],
                task["furniture_id"],
                pose_matrix(surface["surface_world_pose"]),
                Polygon(surface["polygon_xy"]),
                surface["max_height_m"],
            )
    engine = ParallelEngine(
        tasks,
        retriever or NativeRetriever(output_dir),
        output_dir,
        settings["max_workers"],
        settings["retrieval_top_k"],
    )
    if tasks:
        if planner is None:
            llm_seconds = asyncio.run(run_agent(engine, settings))
        else:
            llm_seconds = 0.0
            feedback = None
            for _ in range(min(2, settings["max_rounds"])):
                before_wall, before_len = engine.parallel_wall, len(engine.results)
                t = time.perf_counter()
                planner(
                    list(engine.tasks.values()),
                    feedback,
                    engine.batch_populate_surfaces,
                )
                llm_seconds += max(
                    0, time.perf_counter() - t - (engine.parallel_wall - before_wall)
                )
                failures = [
                    r
                    for r in engine.results[before_len:]
                    if any(
                        s["reason"] != "landmark_1.5m_conflict"
                        for s in r["skipped_items"]
                    )
                ]
                if not failures:
                    break
                engine.allowed = {(r["room_id"], r["furniture_id"]) for r in failures}
                feedback = engine.feedback(failures)
    else:
        llm_seconds = 0.0
    logging.info("Stage 5 workers complete; merging and settling the house")
    merge_started = time.perf_counter()
    added, merge_skipped = merge_items(state, plan, tasks, engine.results)
    if manifest is None:
        manifest_path = scene_state_path.parent / "stage2_manifest.json"
        manifest = Stage2NavManifest.model_validate_json(manifest_path.read_text())
    finalizer = finalizer or settle_and_export
    state, verification, settle_skipped = finalizer(
        state, plan, manifest, output_dir, {p["object_id"] for p in added}, cfg
    )
    merge_seconds = time.perf_counter() - merge_started
    existing = {
        (rid, oid) for rid, room in state["rooms"].items() for oid in room["objects"]
    }
    added = [p for p in added if (p["room_id"], p["object_id"]) in existing]
    for p in added:
        final = state["rooms"][p["room_id"]]["objects"][p["object_id"]]
        p["position_xyz"] = world_matrix(final, room_origins(state)[p["room_id"]])[
            :3, 3
        ].tolist()
    timing = dict(
        llm_plan_sec=llm_seconds,
        parallel_wall_sec=engine.parallel_wall,
        worker_sum_sec=sum(r["seconds"] for r in engine.results),
        parallel_speedup=(
            sum(r["seconds"] for r in engine.results) / engine.parallel_wall
            if engine.parallel_wall
            else 0.0
        ),
        merge_and_settle_sec=merge_seconds,
        total_stage5_sec=time.perf_counter() - start,
        top_k_rank_distribution=dict(Counter(str(p["top_k_rank"]) for p in added)),
        furniture_timings=[
            {
                k: r[k]
                for k in ("room_id", "furniture_id", "seconds", "remaining_area_m2")
            }
            for r in engine.results
        ],
    )
    result = Stage5Result(
        placed_items=added,
        skipped_items=[s for r in engine.results for s in r["skipped_items"]]
        + merge_skipped
        + settle_skipped,
        timing=timing,
        scene_state_path=str(output_dir / "scene_state.json"),
        verification=verification,
    )
    (output_dir / "stage5_timing.json").write_text(json.dumps(timing, indent=2))
    (output_dir / "stage5_result.json").write_text(result.model_dump_json(indent=2))
    (output_dir / "stage5_plans.json").write_text(json.dumps(engine.batches, indent=2))
    (output_dir / "pipeline_checkpoint.json").write_text(
        json.dumps(dict(completed_stage=5, stage5_pending=False))
    )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage4-dir", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--prompts", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args()
    # Reuse the pipeline's checkpoint copying and dependency/path rebasing.
    import sys

    from .pipeline import main as pipeline_main

    sys.argv = [
        sys.argv[0],
        "--stage4-dir",
        str(args.stage4_dir),
        "--stage5-engine",
        "parallel",
        "--stage5-manifest",
        str(args.manifest),
        "--furniture-prompts",
        str(args.prompts),
        "--out-dir",
        str(args.out_dir),
        "--skip-video",
    ]
    pipeline_main()


if __name__ == "__main__":
    main()
