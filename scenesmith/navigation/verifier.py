"""Deterministic terminal verification from native, serialized HouseScene state.

Grid convention: bool occupied, shape (rows Y, columns X), origin at the lower
left cell edge. A cell overlapping an obstacle is occupied (conservative raster).
Clearance is the exact distance to occupied cell rectangles, not cell centers.
"""

import math

from pathlib import Path

import numpy as np
import shapely

from pydantic import BaseModel, ConfigDict
from scipy.spatial import cKDTree
from scipy.spatial.transform import Rotation
from shapely.geometry import LineString, box
from shapely.ops import unary_union

from .schema import RobotProfile
from .stage2_constraints import bbox_projection, violates_landmark_proximity


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class GroundTruthLandmark(_Model):
    landmark_id: str
    object_id: str
    role: str
    room_id: str
    asset_query: str
    position_xyz: tuple[float, float, float]
    yaw_deg: float


class OccupancyGridInfo(_Model):
    npy_path: str
    resolution_m: float
    origin_xy: tuple[float, float]
    shape: tuple[int, int]


class Verification(_Model):
    passed: bool
    min_clearance_m: float
    hard_clearance_ok: bool
    safe_clearance_ok: bool
    landmarks_complete: bool
    blacklist_clean: bool
    issues: list[str]


class NavGroundTruth(_Model):
    instruction: str
    robot_profile: RobotProfile
    room_id_map: dict[str, str]
    start_pose: tuple[float, float, float]
    waypoints: list[tuple[float, float, float]]
    landmarks: list[GroundTruthLandmark]
    occupancy_grid: OccupancyGridInfo
    verification: Verification


def room_origin(layout, room_id):
    room = next(r for r in layout["placed_rooms"] if r["room_id"] == room_id)
    return np.asarray(room["position"]) + [room["width"] / 2, room["depth"] / 2]


def object_world_pose(obj, origin):
    transform = obj["transform"]
    w, x, y, z = transform["rotation_wxyz"]
    pose = np.eye(4)
    pose[:3, :3] = Rotation.from_quat([x, y, z, w]).as_matrix()
    pose[:3, 3] = transform["translation"]
    pose[:2, 3] += origin
    return pose


def sample_waypoints(plan, step_m=0.20):
    points = []
    for segment in plan.anchored_segments:
        start, end = np.array(segment.start_xy), np.array(segment.end_xy)
        count = max(1, math.ceil(np.linalg.norm(end - start) / step_m))
        for t in np.linspace(0, 1, count + 1):
            point = (*map(float, start + t * (end - start)), segment.yaw_deg)
            if not points or point != points[-1]:
                points.append(point)
    return points


def wall_obstacles(layout, profile):
    obstacles = []
    for room in layout["placed_rooms"]:
        geometry = layout["room_geometries"][room["room_id"]]
        thickness = geometry["wall_thickness"]
        origin = room_origin(layout, room["room_id"])
        for wall in room["walls"]:
            a, b = np.array(wall["start_point"]), np.array(wall["end_point"])
            length = np.linalg.norm(b - a)
            tangent = (b - a) / length
            # Both copies of a shared boundary must remove the same real doorway.
            native_wall = next(
                obj
                for obj in geometry["walls"]
                if obj["object_id"] == wall["direction"] + "_wall"
            )
            solid = bbox_projection(
                (native_wall["bbox_min"], native_wall["bbox_max"]),
                object_world_pose(native_wall, origin),
                (profile.z_min, profile.robot_height),
            )
            for opening in wall["openings"]:
                if (
                    opening["opening_type"] == "door"
                    and opening["sill_height"] < profile.robot_height
                    and opening["sill_height"] + opening["height"]
                    >= profile.robot_height
                    and opening["sill_height"] <= profile.z_min
                ):
                    p = a + tangent * opening["position_along_wall"]
                    q = p + tangent * opening["width"]
                    solid = solid.difference(
                        LineString([p, q]).buffer(2 * thickness, cap_style=2)
                    )
            obstacles.append(solid)
    return obstacles


def build_occupancy_grid(scene_state, plan, resolution_m=0.05):
    layout = scene_state["layout"]
    rooms = [
        box(
            *r["position"], r["position"][0] + r["width"], r["position"][1] + r["depth"]
        )
        for r in layout["placed_rooms"]
    ]
    domain = unary_union(rooms)
    # Include the outside face of perimeter walls and a padding cell.
    xmin, ymin, xmax, ymax = domain.bounds
    origin = np.floor((np.array([xmin, ymin]) - 0.10) / resolution_m) * resolution_m
    nx, ny = np.ceil((np.array([xmax, ymax]) + 0.10 - origin) / resolution_m).astype(
        int
    )
    xx, yy = np.meshgrid(
        origin[0] + np.arange(nx) * resolution_m,
        origin[1] + np.arange(ny) * resolution_m,
    )
    cells = shapely.box(xx, yy, xx + resolution_m, yy + resolution_m)
    centers = shapely.points(xx + resolution_m / 2, yy + resolution_m / 2)
    occupied = ~shapely.covers(domain, centers)
    obstacles = wall_obstacles(layout, plan.robot_profile)
    for room_id, room in scene_state["rooms"].items():
        offset = room_origin(layout, room_id)
        for obj in room["objects"].values():
            if obj["object_type"] in {"wall", "floor"}:
                continue
            poly = bbox_projection(
                (obj["bbox_min"], obj["bbox_max"]),
                object_world_pose(obj, offset),
                (plan.robot_profile.z_min, plan.robot_profile.robot_height),
            )
            if not poly.is_empty:
                obstacles.append(poly)
    # Positive-area overlap avoids falsely occupying an extra row/column when
    # a wall face lies exactly on a grid edge. Thin positive-volume objects
    # still occupy every cell they cross, even if no cell center hits them.
    occupied |= (
        shapely.area(shapely.intersection(unary_union(obstacles), cells)) > 1e-12
    )
    return occupied, tuple(map(float, origin))


def minimum_clearance(grid, origin, resolution, waypoints):
    y, x = np.nonzero(grid)
    centers = (
        np.column_stack((x, y)) * resolution + origin + np.array([resolution / 2] * 2)
    )
    tree = cKDTree(centers)
    minimum = math.inf
    for point in np.asarray(waypoints)[:, :2]:
        distance, _ = tree.query(point)
        # Exact rectangle distance; the radius bounds every cell that could be
        # closer than the cell whose center is nearest.
        ids = tree.query_ball_point(point, distance + math.sqrt(2) * resolution)
        delta = np.maximum(np.abs(centers[ids] - point) - resolution / 2, 0)
        minimum = min(minimum, float(np.linalg.norm(delta, axis=1).min()))
    return minimum


def verify_scene(scene_state, plan, manifest, out_dir: Path) -> NavGroundTruth:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    grid, origin = build_occupancy_grid(scene_state, plan)
    np.save(out_dir / "occupancy_grid.npy", grid)
    waypoints = sample_waypoints(plan)
    clearance = minimum_clearance(grid, origin, 0.05, waypoints)
    issues, landmarks = [], []
    records = {(r.room_id, r.landmark_id): r for r in manifest.placed_landmarks}
    for anchor in plan.landmark_anchors:
        record = records.get((anchor.room_id, anchor.id))
        objects = scene_state["rooms"][anchor.room_id]["objects"]
        obj = objects.get(record.object_id) if record else None
        if obj is None or not obj["immutable"] or not obj["metadata"].get("nav_locked"):
            issues.append("Missing or unlocked landmark: " + anchor.id)
            continue
        if anchor.placement_level == "surface":
            support = objects.get(record.support_object_id)
            surface_ids = (
                {s["surface_id"] for s in support["support_surfaces"]}
                if support
                else set()
            )
            if (
                not obj["placement_info"]
                or obj["placement_info"]["parent_surface_id"] not in surface_ids
            ):
                issues.append("Landmark is not on its recorded support: " + anchor.id)
                continue
        pose = object_world_pose(
            obj, room_origin(scene_state["layout"], anchor.room_id)
        )
        landmarks.append(
            GroundTruthLandmark(
                landmark_id=anchor.id,
                object_id=record.object_id,
                role=anchor.role,
                room_id=anchor.room_id,
                asset_query=anchor.asset_query,
                position_xyz=tuple(pose[:3, 3]),
                yaw_deg=float(np.degrees(np.arctan2(pose[1, 0], pose[0, 0]))),
            )
        )
    complete = len(landmarks) == len(plan.landmark_anchors)
    layout = scene_state["layout"]
    blacklist_clean = True
    for room_id, room in scene_state["rooms"].items():
        offset = room_origin(layout, room_id)
        for obj in room["objects"].values():
            if obj["object_type"] in {"wall", "floor"} or obj["metadata"].get(
                "nav_locked"
            ):
                continue
            footprint = bbox_projection(
                (obj["bbox_min"], obj["bbox_max"]),
                object_world_pose(obj, offset),
            )
            if violates_landmark_proximity(
                {
                    "name": obj["name"],
                    "description": obj["description"],
                    **obj["metadata"],
                },
                footprint,
                room_id,
                plan,
            ):
                blacklist_clean = False
                issues.append(
                    f"Blacklisted background object within landmark proximity: {room_id}/{obj['object_id']}"
                )
    hard = clearance + 1e-9 >= plan.robot_profile.agent_radius
    safe = clearance + 1e-9 >= plan.robot_profile.safe_distance
    if not hard:
        issues.append(
            f"Path clearance {clearance:.3f}m is below agent_radius {plan.robot_profile.agent_radius:.3f}m"
        )
    if not safe:
        issues.append(
            f"Path clearance {clearance:.3f}m is below safe_distance {plan.robot_profile.safe_distance:.3f}m"
        )
    # Safety distance is reported separately; hard clearance is the pass gate.
    gt = NavGroundTruth(
        instruction=plan.instruction,
        robot_profile=plan.robot_profile,
        room_id_map=plan.room_id_map,
        start_pose=plan.start_pose,
        waypoints=waypoints,
        landmarks=landmarks,
        occupancy_grid=OccupancyGridInfo(
            npy_path="occupancy_grid.npy",
            resolution_m=0.05,
            origin_xy=origin,
            shape=grid.shape,
        ),
        verification=Verification(
            passed=hard and complete and blacklist_clean,
            min_clearance_m=clearance,
            hard_clearance_ok=hard,
            safe_clearance_ok=safe,
            landmarks_complete=complete,
            blacklist_clean=blacklist_clean,
            issues=issues,
        ),
    )
    (out_dir / "nav_gt.json").write_text(gt.model_dump_json(indent=2))
    render_final_verification(grid, gt, out_dir / "final_verify.png")
    return gt


def render_final_verification(grid, gt, output_png):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    origin = gt.occupancy_grid.origin_xy
    resolution = gt.occupancy_grid.resolution_m
    fig, ax = plt.subplots(figsize=(10, 8))
    ax.imshow(
        grid,
        origin="lower",
        cmap="Greys",
        vmin=0,
        vmax=1,
        extent=(
            origin[0],
            origin[0] + grid.shape[1] * resolution,
            origin[1],
            origin[1] + grid.shape[0] * resolution,
        ),
        interpolation="nearest",
    )
    points = np.array(gt.waypoints)
    ax.plot(points[:, 0], points[:, 1], color="goldenrod", linewidth=2)
    ax.scatter(*points[0, :2], c="green", label="start", zorder=5)
    ax.scatter(*points[-1, :2], c="red", marker="x", label="end", zorder=5)
    for lm in gt.landmarks:
        ax.scatter(*lm.position_xyz[:2], c="blue", zorder=5)
        ax.annotate(
            lm.asset_query,
            lm.position_xyz[:2],
            xytext=(5, 5),
            textcoords="offset points",
        )
    result = gt.verification
    ax.set_title(
        f"{'PASS' if result.passed else 'FAIL'} | min clearance {result.min_clearance_m:.3f}m | safe={result.safe_clearance_ok}"
    )
    ax.set(xlabel="World X (m)", ylabel="World Y (m)", aspect="equal")
    ax.legend()
    fig.tight_layout()
    fig.savefig(output_png, dpi=160)
    plt.close(fig)
