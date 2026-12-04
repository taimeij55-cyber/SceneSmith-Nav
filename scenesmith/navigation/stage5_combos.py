"""Per-furniture Stage 5 prompts using the fast kit-authoring layout engine."""

import json
import logging
import os
import subprocess
import sys
import time

from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from pathlib import Path
from typing import Literal

import numpy as np

from pydantic import BaseModel, ConfigDict, Field

from scenesmith.asset_combos import (
    ComboRecipe,
    LanguageModel,
    MemberSpec,
    collision_free,
    place_tree,
    plan_and_place_with_recovery,
    plan_placements,
    pose_dict,
    pose_matrix,
    retrieve_templates,
)


def write_furniture_prompts(stage4_dir, output):
    """Write editable entries; blank prompts are deliberately not scheduled."""
    state = json.loads((Path(stage4_dir) / "scene_state.json").read_text())
    entries = []
    for room_id, room in state["rooms"].items():
        for oid, obj in room["objects"].items():
            if obj["object_type"] != "furniture" or obj["metadata"].get(
                "surface_populated"
            ):
                continue
            entries.append(
                dict(
                    room_id=room_id,
                    object_id=oid,
                    name=obj["name"],
                    description=obj["description"],
                    dimensions_m=(
                        np.asarray(obj["bbox_max"]) - np.asarray(obj["bbox_min"])
                    )
                    .round(3)
                    .tolist(),
                    prompt="",
                )
            )
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(entries, ensure_ascii=False, indent=2))
    return entries


def load_furniture_prompts(path):
    records = json.loads(Path(path).read_text())
    result = {}
    for record in records:
        if not record["prompt"].strip():
            continue
        key = (record["room_id"], record["object_id"])
        if key in result:
            raise ValueError(f"Duplicate furniture prompt: {key}")
        result[key] = record["prompt"]
    return result


class SmallObjectMember(MemberSpec):
    category: Literal["manipuland"] = "manipuland"
    relation: Literal["on_surface"] = "on_surface"
    parent: str = "existing_support"


class SmallObjectPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str
    style: str
    members: list[SmallObjectMember] = Field(min_length=1)


def plan_small_object_recipe(root, prompt, model):
    """Python owns the existing root; the model only plans its new descendants."""
    dimensions = (np.asarray(root["bbox_max"]) - np.asarray(root["bbox_min"])).tolist()
    system = (
        "Plan small objects on ONE existing fixed piece of furniture. Return JSON matching "
        + json.dumps(SmallObjectPlan.model_json_schema())
        + "\nThe existing furniture is already defined by Python as existing_support. "
        "Return ONLY new small-object groups in members; do not return the furniture or root_id. "
        "Each direct child's parent is existing_support. Nested small objects reference another "
        "member's id. Every new member must be category=manipuland, relation=on_surface. "
        "Do not use existing_support as a new member id. All members must descend from it. "
        "Use unique English identifiers and concise ASCII English asset_query strings. "
        "Dimensions are plausible XYZ meters, Z up. count is instances PER PARENT instance. "
        "Follow requested quantities; use moderate quantities when unspecified. "
        "No extra furniture, floor objects, walls, lights, or unsupported hanging poses. "
        "Cushions on seats are allowed. Describe shelf choices and relative arrangement in notes. "
        "Sibling members with the same parent are placed side-by-side WITHOUT overlapping XY footprints: "
        "NEVER plan to stack items sharing the same parent at the same XY spot (if stacking is needed, "
        "use distinct parent->child members with count=1 per layer, or spread items side-by-side across shelves). "
        "Keep total instances including the existing root <=128."
    )
    context = json.dumps(
        dict(
            existing_support=dict(
                name=root["name"],
                description=root["description"],
                dimensions_m=dimensions,
            ),
            prompt=prompt,
        ),
        ensure_ascii=False,
    )
    planned = SmallObjectPlan.model_validate(model.json(system, context))
    fixed_root = MemberSpec(
        id="existing_support",
        asset_query="existing furniture",
        category="furniture",
        dimensions_m=dimensions,
        count=1,
        parent=None,
        relation="floor",
        notes=(
            f"Existing fixed furniture: {root['name']}. {root['description']}. "
            "Reuse its actual asset without retrieval or replacement."
        ),
    )
    return ComboRecipe(
        title=planned.title,
        style=planned.style,
        root_id=fixed_root.id,
        members=[fixed_root, *planned.members],
    )


def validate_small_object_recipe(recipe):
    for member in recipe.members:
        if member.id != recipe.root_id and (
            member.category != "manipuland" or member.relation != "on_surface"
        ):
            raise ValueError(
                "Stage 5 may only add supported small objects; existing furniture must remain fixed"
            )


def remap_placed_tree(placed, root_instance, original_root, prefix):
    """Map a root-local kit onto the existing furniture without replacing it."""
    delta = pose_matrix(original_root["transform"]) @ np.linalg.inv(
        pose_matrix(placed[root_instance]["transform"])
    )
    object_ids = {
        oid: (original_root["object_id"] if oid == root_instance else prefix + oid)
        for oid in placed
    }
    existing_root_surfaces = {
        root_instance + "__" + s["surface_id"]: s["surface_id"]
        for s in original_root["support_surfaces"]
    }
    surface_ids = {
        s["surface_id"]: existing_root_surfaces.get(
            s["surface_id"], prefix + s["surface_id"]
        )
        for obj in placed.values()
        for s in obj["support_surfaces"]
    }
    objects = []
    root_surfaces = []
    for oid, source in placed.items():
        obj = deepcopy(source)
        obj["object_id"] = object_ids[oid]
        obj["transform"] = pose_dict(delta @ pose_matrix(obj["transform"]))
        for surface in obj["support_surfaces"]:
            surface["surface_id"] = surface_ids[surface["surface_id"]]
            surface["transform"] = pose_dict(delta @ pose_matrix(surface["transform"]))
        if oid == root_instance:
            root_surfaces = obj["support_surfaces"]
            continue
        if obj["placement_info"] is not None:
            info = obj["placement_info"]
            info["parent_surface_id"] = surface_ids[info["parent_surface_id"]]
        parent = obj["metadata"].pop("combo_parent_id")
        obj["metadata"].update(
            stage5_engine="combo",
            stage5_support_id=original_root["object_id"],
            stage5_parent_id=object_ids[parent],
        )
        objects.append(obj)
    return dict(
        support_object_id=original_root["object_id"],
        support_surfaces=root_surfaces,
        objects=objects,
    )


def run_worker(spec):
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    import bpy  # noqa: F401 -- initialize Blender before Drake in each child.

    from pydrake.all import RigidTransform

    from scenesmith.agent_utils.room import (
        RoomScene,
        SceneObject,
        extract_and_propagate_support_surfaces,
    )
    from scenesmith.agent_utils.support_surface_extraction import (
        SupportSurfaceExtractionConfig,
    )

    out = Path(spec["out_dir"])
    out.mkdir(parents=True, exist_ok=True)
    if not spec.get("allow_download", False):
        os.environ["HF_HUB_OFFLINE"] = "1"
    model = LanguageModel(spec["model"], out / "model_calls.jsonl")
    root_record = spec["root"]
    root = SceneObject.from_dict(root_record)
    # Extract/express genuine surfaces in the furniture's own frame.
    inverse = np.linalg.inv(pose_matrix(root_record["transform"]))
    for surface in root.support_surfaces:
        surface.transform = RigidTransform(inverse @ surface.transform.GetAsMatrix4())
    root.transform = RigidTransform()
    scene = RoomScene(room_geometry=None, scene_dir=out, objects={root.object_id: root})
    start = time.monotonic()
    surfaces = extract_and_propagate_support_surfaces(
        scene, root, SupportSurfaceExtractionConfig(min_inscribed_radius_m=0.015)
    )
    if not surfaces:
        raise ValueError(f"No horizontal support surface on {root.object_id}")
    fixed = root.to_dict()
    fixed["support_surfaces"].sort(key=lambda s: -s["transform"]["translation"][2])
    recipe = plan_small_object_recipe(fixed, spec["prompt"], model)
    validate_small_object_recipe(recipe)
    (out / "recipe.json").write_text(recipe.model_dump_json(indent=2))
    logging.info(
        "Planned %s small-object instances for %s",
        len(recipe.instances()) - 1,
        root.object_id,
    )
    templates = retrieve_templates(
        recipe,
        out,
        model,
        spec["asset_workers"],
        fixed_templates={recipe.root_id: fixed},
    )
    (out / "asset_templates.json").write_text(
        json.dumps(templates, ensure_ascii=False, indent=2)
    )
    layout, placed, _ = plan_and_place_with_recovery(
        recipe,
        templates,
        out,
        model,
        fixed_ids={recipe.root_id},
        plan_fn=plan_placements,
        place_fn=place_tree,
    )
    (out / "asset_templates.json").write_text(
        json.dumps(templates, ensure_ascii=False, indent=2)
    )
    (out / "placement_plan.json").write_text(layout.model_dump_json(indent=2))
    root_instance = next(i["id"] for i in recipe.instances() if i["parent_id"] is None)
    result = remap_placed_tree(placed, root_instance, root_record, spec["prefix"])
    result["seconds"] = time.monotonic() - start
    result["model_calls"] = model.calls
    (out / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
    logging.info(
        "Finished %s: %s objects in %.2fs",
        root.object_id,
        len(result["objects"]),
        result["seconds"],
    )
    return result


def run_jobs(specs, jobs):
    """Threads only supervise isolated Python subprocesses, never native geometry."""
    project = Path(__file__).resolve().parents[2]

    def run(spec):
        out = Path(spec["out_dir"])
        out.mkdir(parents=True, exist_ok=True)
        path = out / "job.json"
        path.write_text(json.dumps(spec, ensure_ascii=False, indent=2))
        logging.info(
            "Starting fast Stage 5 furniture job: %s; log: %s",
            out.name,
            out / "worker.log",
        )
        with (out / "worker.log").open("w") as log:
            subprocess.run(
                [
                    sys.executable,
                    "-u",
                    "-m",
                    "scenesmith.navigation.stage5_combos",
                    "--worker-spec",
                    str(path),
                ],
                cwd=project,
                stdout=log,
                stderr=subprocess.STDOUT,
                check=True,
                env=os.environ
                | {
                    "OMP_NUM_THREADS": "1",
                    "OPENBLAS_NUM_THREADS": "1",
                    "MKL_NUM_THREADS": "1",
                },
            )
        return json.loads((out / "result.json").read_text())

    results = {}
    with ThreadPoolExecutor(max_workers=jobs) as executor:
        futures = {executor.submit(run, spec): i for i, spec in enumerate(specs)}
        for future in as_completed(futures):
            results[futures[future]] = future.result()
    return [results[i] for i in range(len(specs))]


def merge_results(scene, results):
    """Merge in input order; preserve furniture and discard conflicting child trees."""
    from scenesmith.agent_utils.room import ObjectType, SceneObject

    from .stage2_constraints import bbox_projection

    skipped, added = [], []
    obstacles = {
        str(oid): obj.to_dict()
        for oid, obj in scene.objects.items()
        if obj.object_type not in {ObjectType.WALL, ObjectType.FLOOR}
    }
    for result in results:
        support = scene.get_object(result["support_object_id"])
        surfaces = SceneObject.from_dict(
            {**support.to_dict(), "support_surfaces": result["support_surfaces"]}
        ).support_surfaces
        rejected = set()
        for record in result["objects"]:
            oid = record["object_id"]
            parent = record["metadata"]["stage5_parent_id"]
            if parent in rejected:
                reason = "removed_support"
            else:
                ancestors = {parent}
                while parent in obstacles and obstacles[parent]["metadata"].get(
                    "stage5_parent_id"
                ):
                    parent = obstacles[parent]["metadata"]["stage5_parent_id"]
                    ancestors.add(parent)
                obj = SceneObject.from_dict(record)
                # Malformed data and loading errors propagate; geometric rejection is explicit.
                if not collision_free(
                    record, pose_matrix(record["transform"]), obstacles, ancestors
                ):
                    reason = "overlap_with_scene"
                elif not scene.nav_constraints.room.buffer(1e-8).covers(
                    bbox_projection(
                        (obj.bbox_min, obj.bbox_max),
                        scene.nav_constraints.world_pose(obj),
                    )
                ):
                    reason = "outside_room"
                else:
                    try:
                        scene.nav_constraints.check_object(obj)
                    except ValueError as error:
                        reason = str(error)
                    else:
                        reason = None
            if reason is not None:
                rejected.add(oid)
                skipped.append(dict(object_id=oid, reason=reason))
                continue
            scene.add_object(obj)
            obstacles[oid] = record
            added.append(oid)
        support.support_surfaces = surfaces
    return dict(placed_object_ids=added, skipped_items=skipped)


class ComboManipulandAgent:
    def __init__(self, cfg, logger, prompts_file, jobs=2, asset_workers=4):
        if min(jobs, asset_workers) < 1:
            raise ValueError("Stage 5 worker counts must be positive")
        self.cfg, self.logger = cfg, logger
        self.prompts = load_furniture_prompts(prompts_file)
        self.jobs, self.asset_workers = jobs, asset_workers

    async def add_manipulands(self, scene, nav_plan, nav_layout, nav_manifest):
        from .stage35_constraints import prepare_navigation, preplace_surface_landmarks

        prepare_navigation(scene, nav_plan, nav_layout, nav_manifest)
        # Preserve the existing mandatory surface-landmark interface. It runs once
        # before independent background jobs, not a native critique loop.
        if any(
            r.room_id == scene.room_id and r.placement_level == "surface"
            for r in nav_manifest.placed_landmarks
        ):
            from scenesmith.manipuland_agents.stateful_manipuland_agent import (
                StatefulManipulandAgent,
            )

            priority_agent = StatefulManipulandAgent(cfg=self.cfg, logger=self.logger)
            try:
                preplace_surface_landmarks(
                    priority_agent, scene, nav_plan, nav_manifest
                )
            finally:
                priority_agent.cleanup()
        specs = []
        for (room_id, oid), prompt in self.prompts.items():
            if room_id != scene.room_id:
                continue
            root = scene.get_object(oid)
            if root is None:
                raise ValueError(f"Unknown support furniture: {room_id}/{oid}")
            if root.metadata.get("surface_populated"):
                continue
            specs.append(
                dict(
                    root=root.to_dict(),
                    prompt=prompt,
                    prefix=f"fast_stage5__{scene.room_id}__{oid}__",
                    out_dir=str(
                        (
                            self.logger.output_dir / f"furniture_{len(specs):03}"
                        ).resolve()
                    ),
                    model=os.environ.get("DEEPSEEK_MODEL", "deepseek-chat"),
                    asset_workers=self.asset_workers,
                )
            )
        started = time.monotonic()
        results = run_jobs(specs, self.jobs)
        report = merge_results(scene, results)
        report.update(
            engine="combo",
            jobs=self.jobs,
            furniture_count=len(specs),
            wall_seconds=time.monotonic() - started,
            furniture_timings=[
                dict(
                    support_object_id=r["support_object_id"],
                    seconds=r["seconds"],
                    model_calls=r["model_calls"],
                )
                for r in results
            ],
        )
        (self.logger.output_dir / "combo_stage5_summary.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2)
        )
        print(
            f"Fast Stage 5 [{scene.room_id}]: {len(specs)} furniture, {len(report['placed_object_ids'])} objects, {len(report['skipped_items'])} skipped",
            flush=True,
        )

    def cleanup(self):
        pass


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--worker-spec", type=Path)
    mode.add_argument("--stage4-dir", type=Path)
    parser.add_argument("--write-prompts", type=Path)
    args = parser.parse_args()
    if args.worker_spec:
        run_worker(json.loads(args.worker_spec.read_text()))
    else:
        if args.write_prompts is None:
            parser.error("--stage4-dir requires --write-prompts")
        records = write_furniture_prompts(args.stage4_dir, args.write_prompts)
        print(
            f"Wrote {len(records)} furniture entries to {args.write_prompts}; fill prompt fields, leave others blank to skip."
        )


if __name__ == "__main__":
    main()
