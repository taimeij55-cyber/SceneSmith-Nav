"""Export machine furniture metadata and separate editable Stage 5 prompts."""

import argparse
import json

from collections import Counter
from copy import deepcopy
from pathlib import Path

import numpy as np

from shapely import affinity
from shapely.geometry import MultiPoint, Point

from scenesmith.asset_combos import pose_dict, pose_matrix

from .corridor_anchor import AnchoredNavPlan
from .stage2_constraints import bbox_projection


def room_origins(state):
    return {
        r["room_id"]: np.array(
            [r["position"][0] + r["width"] / 2, r["position"][1] + r["depth"] / 2, 0.0]
        )
        for r in state["layout"]["placed_rooms"]
    }


def world_matrix(record, origin):
    matrix = pose_matrix(record["transform"])
    matrix[:3, 3] += origin
    return matrix


def surface_records(record, directory):
    if record.get("support_surfaces"):
        return deepcopy(record["support_surfaces"])
    # HSM runs serially before workers, never in concurrent geometry threads.
    import bpy  # noqa: F401

    from scenesmith.agent_utils.room import (
        RoomScene,
        SceneObject,
        extract_and_propagate_support_surfaces,
    )
    from scenesmith.agent_utils.support_surface_extraction import (
        SupportSurfaceExtractionConfig,
    )

    obj = SceneObject.from_dict(record, scene_dir=directory)
    scene = RoomScene(
        room_geometry=None, scene_dir=directory, objects={obj.object_id: obj}
    )
    extract_and_propagate_support_surfaces(
        scene, obj, SupportSurfaceExtractionConfig(min_inscribed_radius_m=0.015)
    )
    return obj.to_dict()["support_surfaces"]


def occupied_on_surface(room, origin, furniture_id, frame, hull, max_height):
    occupied = []
    inverse = np.linalg.inv(frame)
    for oid, record in room["objects"].items():
        if oid == furniture_id or record["object_type"] in {"wall", "floor"}:
            continue
        projected = bbox_projection(
            (record["bbox_min"], record["bbox_max"]),
            inverse @ world_matrix(record, origin),
            (0.001, max_height),
        )
        if not projected.is_empty and projected.intersects(hull):
            occupied.append(
                dict(
                    object_id=oid,
                    nav_locked=bool(record.get("metadata", {}).get("nav_locked")),
                    local_bbox_xy=list(projected.bounds),
                )
            )
    return occupied


def export_stage4_furniture_manifest(
    scene_state_path, anchored_plan_path, output_path=None, prompts_output_path=None
):
    scene_state_path = Path(scene_state_path).resolve()
    output_path = (
        Path(output_path)
        if output_path
        else scene_state_path.parent / "stage5_furniture_manifest.json"
    )
    prompts_output_path = (
        Path(prompts_output_path)
        if prompts_output_path
        else output_path.parent / "stage5_prompts.json"
    )
    if output_path.resolve() == prompts_output_path.resolve():
        raise ValueError("Manifest and prompts must use different files")
    state = json.loads(scene_state_path.read_text())
    plan = AnchoredNavPlan.model_validate_json(Path(anchored_plan_path).read_text())
    origins = room_origins(state)
    tasks = []
    prompt_entries = {}
    id_counts = Counter(
        oid
        for room in state["rooms"].values()
        for oid, record in room["objects"].items()
        if record["object_type"] == "furniture"
    )
    for rid, room in state["rooms"].items():
        for oid, record in room["objects"].items():
            if record["object_type"] != "furniture":
                continue
            # Scene object IDs are room-scoped; disambiguate only repeated IDs in the editable file.
            furniture_id = f"{rid}/{oid}" if id_counts[oid] > 1 else oid
            if furniture_id in prompt_entries:
                raise ValueError(f"Duplicate furniture_id {furniture_id!r}")
            origin = origins[rid]
            world = world_matrix(record, origin)
            footprint = bbox_projection((record["bbox_min"], record["bbox_max"]), world)
            near = any(
                footprint.distance(Point(lm.position_xy)) < 1.5
                for lm in plan.landmark_anchors
            )
            surfaces = []
            raw_surfaces = surface_records(
                record, scene_state_path.parent / f"room_{rid}"
            )
            for raw in raw_surfaces:
                vertices = np.asarray(raw["mesh"]["vertices"])
                hull = MultiPoint(vertices[:, :2]).convex_hull
                if hull.is_empty or hull.area <= 0:
                    continue
                x0, y0, x1, y1 = hull.bounds
                center = np.array([(x0 + x1) / 2, (y0 + y1) / 2])
                top = float(np.percentile(vertices[:, 2], 98))
                frame = pose_matrix(raw["transform"])
                frame[:3, 3] += origin
                shift = np.eye(4)
                shift[:3, 3] = [*center, top]
                frame = frame @ shift
                local_hull = affinity.translate(hull, xoff=-center[0], yoff=-center[1])
                max_height = max(0.0, float(raw["bounding_box_max"][2]) - top)
                occupied = occupied_on_surface(
                    room, origin, oid, frame, local_hull, max_height
                )
                surfaces.append(
                    dict(
                        surface_id=raw["surface_id"],
                        surface_size_xy=[x1 - x0, y1 - y0],
                        surface_z=float(frame[2, 3]),
                        max_height_m=max_height,
                        surface_world_pose=pose_dict(frame),
                        polygon_xy=[list(p) for p in local_hull.exterior.coords],
                        occupied_footprints=occupied,
                        source_surface=raw,
                    )
                )
            tasks.append(
                dict(
                    furniture_id=furniture_id,
                    object_id=oid,
                    room_id=rid,
                    category=record["name"],
                    world_pose=pose_dict(world),
                    surfaces=surfaces,
                    forbidden_queries=list(plan.distractor_blacklist) if near else [],
                )
            )
            if surfaces:
                width, depth = max(
                    (s["surface_size_xy"] for s in surfaces),
                    key=lambda size: size[0] * size[1],
                )
                size = f"{width:.2f}x{depth:.2f}m"
            else:
                size = "no_surface"
            prompt_entries[furniture_id] = dict(
                info=f"{rid} | {record['name']} | {size}", prompt=""
            )
    result = dict(max_workers=4, max_rounds=2, retrieval_top_k=16, tasks=tasks)
    editable = dict(
        room_style={
            rid: room.get("text_description", "").split("\nNavigation constraints")[0]
            for rid, room in state["rooms"].items()
        },
        prompts=prompt_entries,
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    prompts_output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    prompts_output_path.write_text(json.dumps(editable, ensure_ascii=False, indent=2))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage4-dir", type=Path, required=True)
    parser.add_argument("--out", "--manifest-out", dest="out", type=Path)
    parser.add_argument("--prompts-out", type=Path)
    parser.add_argument(
        "--prompts-file",
        type=Path,
        help="Optionally import prompts from the older furniture prompt list",
    )
    args = parser.parse_args()
    output = args.out or args.stage4_dir / "stage5_furniture_manifest.json"
    prompts_output = args.prompts_out or output.parent / "stage5_prompts.json"
    result = export_stage4_furniture_manifest(
        args.stage4_dir / "scene_state.json",
        args.stage4_dir / "anchored_plan.json",
        output,
        prompts_output,
    )
    if args.prompts_file:
        old = json.loads(args.prompts_file.read_text())
        prompts = {
            (r["room_id"], r.get("furniture_id", r.get("object_id"))): r["prompt"]
            for r in old
        }
        editable = json.loads(prompts_output.read_text())
        for task in result["tasks"]:
            editable["prompts"][task["furniture_id"]]["prompt"] = prompts.get(
                (task["room_id"], task["object_id"]), ""
            )
        prompts_output.write_text(json.dumps(editable, ensure_ascii=False, indent=2))
    print(f'Saved {len(result["tasks"])} furniture records: {output}')
    print(f"Editable prompts: {prompts_output}")


if __name__ == "__main__":
    main()
