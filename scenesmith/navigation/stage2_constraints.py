"""Navigation constraints for native furniture: world XY in meters, local Drake poses.

No asset names or room-to-furniture tables: queries come from anchors or the
room-conditioned model, geometry checks use the materialized asset bounds.
"""

import json
import logging
import math
import re

from itertools import product
from pathlib import Path

import numpy as np

from pydantic import BaseModel, ConfigDict, Field
from shapely.geometry import LineString, MultiPoint, Point, Polygon
from shapely.ops import nearest_points, unary_union

from .corridor_anchor import AnchoredNavPlan, _door_line, extract_layout_2d

console_logger = logging.getLogger(__name__)


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class PlacedLandmarkRecord(_Record):
    landmark_id: str
    role: str
    room_id: str
    placement_level: str
    object_id: str | None = None
    support_object_id: str | None = None
    position_xy: tuple[float, float]
    yaw_deg: float


class PlacedBlockerRecord(_Record):
    seg_id: int
    room_id: str
    object_id: str
    position_xy: tuple[float, float]
    yaw_deg: float


class PlacedDetourObstacleRecord(_Record):
    id: str
    seg_id: int
    room_id: str
    pattern: str
    object_id: str
    position_xy: tuple[float, float]
    yaw_deg: float


class Stage2NavManifest(_Record):
    placed_landmarks: list[PlacedLandmarkRecord] = Field(default_factory=list)
    placed_blockers: list[PlacedBlockerRecord] = Field(default_factory=list)
    placed_detour_obstacles: list[PlacedDetourObstacleRecord] = Field(
        default_factory=list
    )
    locked_object_ids: list[str] = Field(default_factory=list)


def _words(text):
    return re.sub(r"[\W_]+", " ", str(text).casefold()).strip()


def is_blacklisted_asset(asset_meta, blacklist) -> bool:
    """Whole normalized phrases in intrinsic name/category/description, not IDs."""
    if not isinstance(asset_meta, dict):
        asset_meta = {
            "name": asset_meta.name,
            "description": asset_meta.description,
            **asset_meta.metadata,
        }
    text = (
        " "
        + " ".join(
            _words(asset_meta.get(k, ""))
            for k in (
                "name",
                "description",
                "category",
                "asset_name",
                "asset_description",
            )
        )
        + " "
    )
    return any(" " + _words(term) + " " in text for term in blacklist if _words(term))


def intrinsic_asset_metadata(manager, asset):
    """Recover original library names rather than trusting the requested alias."""
    if asset.metadata.get("asset_source") == "sam3d_objects":
        row = next(
            r
            for r in manager.sam3d_objects.rows
            if r["object_uid"] == asset.metadata["object_uid"]
        )
        return {
            "asset_name": row["name"],
            "asset_description": row.get("description") or "",
        }
    return {}


def _matrix(pose):
    return pose.GetAsMatrix4() if hasattr(pose, "GetAsMatrix4") else np.asarray(pose)


def bbox_projection(obj_bbox_3d, obj_pose, z_slice=None):
    """Project the rotated cuboid, clipping its 12 edges to the height slab."""
    lower, upper = np.asarray(obj_bbox_3d, dtype=float)
    bits = list(product((0, 1), repeat=3))
    local = np.array(
        [[upper[j] if bit[j] else lower[j] for j in range(3)] for bit in bits]
    )
    transform = _matrix(obj_pose)
    corners = local @ transform[:3, :3].T + transform[:3, 3]
    if z_slice is None:
        return MultiPoint(corners[:, :2]).convex_hull
    zmin, zmax = z_slice
    points = [p for p in corners if zmin <= p[2] <= zmax]
    for i, bit in enumerate(bits):
        for axis in range(3):
            if bit[axis]:
                continue
            other = list(bit)
            other[axis] = 1
            a, b = corners[i], corners[bits.index(tuple(other))]
            if abs(b[2] - a[2]) < 1e-12:
                continue
            for z in (zmin, zmax):
                t = (z - a[2]) / (b[2] - a[2])
                if 0 <= t <= 1:
                    points.append(a + t * (b - a))
    return MultiPoint([p[:2] for p in points]).convex_hull


def violates_corridor_keepout(obj_bbox_3d, obj_pose, plan: AnchoredNavPlan) -> bool:
    profile = plan.robot_profile
    footprint = bbox_projection(
        obj_bbox_3d, obj_pose, (profile.z_min, profile.robot_height)
    )
    return not footprint.is_empty and any(
        footprint.intersects(Polygon(p)) for p in plan.corridor_keepout_polys
    )


def violates_landmark_proximity(
    asset_meta,
    obj_footprint_2d,
    room_id: str,
    plan: AnchoredNavPlan,
    exclusion_radius_m: float = 1.5,
) -> bool:
    """Reject non-locked blacklisted distractors within exclusion_radius_m of a same-room landmark."""
    if not isinstance(asset_meta, dict):
        if asset_meta.metadata.get("nav_locked"):
            return False
    elif asset_meta.get("nav_locked") or (
        isinstance(asset_meta.get("metadata"), dict)
        and asset_meta["metadata"].get("nav_locked")
    ):
        return False
    if obj_footprint_2d is None or obj_footprint_2d.is_empty:
        return False
    if not is_blacklisted_asset(asset_meta, plan.distractor_blacklist):
        return False
    return any(
        obj_footprint_2d.distance(Point(lm.position_xy)) < exclusion_radius_m
        for lm in plan.landmark_anchors
        if lm.room_id == room_id
    )


def push_bbox_outward(obj_bbox_3d, obj_pose, corridor_polys, room_polygon, normal_xy):
    """Exact separating-axis overlap along the anchor's outward normal + 5cm.

    Each emitted Stage 1 corridor is convex. Union the forbidden displacement
    intervals along this ray, then leave the connected interval containing 0.
    Reject if that displacement puts the actual asset outside the room.
    """
    pose = _matrix(obj_pose).copy()
    footprint = bbox_projection(obj_bbox_3d, pose)
    obstacles = [Polygon(p) for p in corridor_polys]
    if any(footprint.intersects(p) for p in obstacles):
        normal = np.asarray(normal_xy, dtype=float)
        normal /= np.linalg.norm(normal)
        intervals = []
        for obstacle in obstacles:
            lo, hi = -math.inf, math.inf
            for poly in (footprint, obstacle):
                coords = np.asarray(poly.exterior.coords)
                for edge in np.diff(coords, axis=0):
                    axis = np.array([-edge[1], edge[0]])
                    a = np.asarray(footprint.exterior.coords) @ axis
                    b = np.asarray(obstacle.exterior.coords) @ axis
                    speed = float(normal @ axis)
                    if abs(speed) < 1e-10:
                        if a.max() < b.min() or b.max() < a.min():
                            lo, hi = 1, 0
                            break
                    else:
                        bounds = sorted(
                            ((b.min() - a.max()) / speed, (b.max() - a.min()) / speed)
                        )
                        lo, hi = max(lo, bounds[0]), min(hi, bounds[1])
                if lo > hi:
                    break
            if lo <= hi:
                intervals.append((lo, hi))
        exit_distance = 0.0
        for lo, hi in sorted(intervals):
            if lo <= exit_distance + 0.05 and hi >= 0:
                exit_distance = max(exit_distance, hi)
        base_pose = pose.copy()
        for margin in (0.05, 0.01, 1e-3):
            candidate = base_pose.copy()
            candidate[:2, 3] += normal * (exit_distance + margin)
            result = bbox_projection(obj_bbox_3d, candidate)
            if room_polygon.buffer(1e-8).covers(result) and not any(
                result.intersects(p) for p in obstacles
            ):
                return candidate
        pose = base_pose
        pose[:2, 3] += normal * (exit_distance + 0.05)
    result = bbox_projection(obj_bbox_3d, pose)
    if not room_polygon.buffer(1e-8).covers(result):
        raise ValueError(
            "Real asset bounding box cannot fit between navigation corridor and room wall"
        )
    if any(result.intersects(p) for p in obstacles):
        raise ValueError(
            "Real asset bounding box still intersects a navigation corridor"
        )
    return pose


def build_stage2_nav_prompt_block(
    plan,
    room_id,
    locked_records,
    *,
    room_polygon,
    room_origin,
    available_bundles=None,
    room_type=None,
) -> str:
    """Compact local-coordinate guidance; exact keepout geometry stays in plan."""
    origin = np.asarray(room_origin)

    def number(value):
        return f"{0.0 if abs(value) < .005 else value:.2f}"

    def xy(point):
        local = np.asarray(point) - origin
        return f"({number(local[0])}, {number(local[1])})"

    profile = plan.robot_profile
    lines = [
        "Navigation constraints: room-local XY meters (same coordinates as placement tools).",
        f"Keep corridors clear for objects intersecting z=[{number(profile.z_min)}, {number(profile.robot_height)}]m.",
        "Corridors are capsules around these segments:",
    ]
    moving = [s for s in plan.anchored_segments if s.effective_length_m]
    for segment, coords in zip(moving, plan.corridor_keepout_polys, strict=True):
        if segment.action not in {"straight", "cross_doorway"}:
            continue
        clipped = Polygon(coords).intersection(room_polygon)
        if clipped.is_empty:
            continue
        lines.append(
            f"- seg {segment.seg_id} ({segment.action}, yaw={number(segment.yaw_deg)}°): "
            f"{xy(segment.start_xy)} -> {xy(segment.end_xy)}, "
            f"clearance_radius={number(profile.safe_distance)}m"
        )
    locked = []
    for record in locked_records["placed_landmarks"]:
        if record["room_id"] != room_id:
            continue
        surface = record["placement_level"] == "surface"
        object_id = record["support_object_id"] if surface else record["object_id"]
        kind = "surface_support" if surface else "landmark"
        locked.append(
            f"- {object_id}: kind={kind}, local {xy(record['position_xy'])}, "
            f"yaw_deg={number(record['yaw_deg'])}"
        )
    for record in locked_records["placed_blockers"]:
        if record["room_id"] == room_id:
            locked.append(
                f"- {record['object_id']}: kind=blocker, local {xy(record['position_xy'])}, "
                f"yaw_deg={number(record['yaw_deg'])}"
            )
    for record in locked_records.get("placed_detour_obstacles", []):
        if record["room_id"] == room_id:
            locked.append(
                f"- {record['object_id']}: kind=detour_obstacle, local {xy(record['position_xy'])}, "
                f"yaw_deg={number(record['yaw_deg'])}"
            )
    if locked:
        lines.append("Locked key objects: do not move, delete, rescale, or duplicate.")
        lines.extend(locked)
    else:
        lines.append("Locked key objects: none")
    if plan.distractor_blacklist:
        lines.append(
            "Background distractors matching ["
            + ", ".join(plan.distractor_blacklist)
            + "] are allowed naturally away from locked landmarks; "
            + "only avoid placing them within 1.50m of same-room locked landmarks."
        )
    else:
        lines.append(
            "Background distractors are allowed naturally away from locked landmarks; "
            "only avoid duplicating landmark-type items within 1.50m of same-room locked landmarks."
        )
    lines.append(
        "Preserve locked intentional dead-end blockers; furnish outside corridors at normal residential density while keeping corridors clear."
    )
    if available_bundles is not None:
        from .bundle_cache import summarize_available_bundles

        lines.append(
            "Available cached bundles: "
            + json.dumps(
                summarize_available_bundles(available_bundles, room_type),
                separators=(",", ":"),
            )
        )
        lines.append(
            "When planning a functional area covered by the cache, first choose its room-local "
            "(x,y,yaw_deg), then call place_cached_bundle(category,x,y,yaw_deg,style_hint) "
            "to place the entire group. It tries variants internally without VLM renders. "
            "On fit=false, inspect attempts and reconsider the layout like individual furniture: "
            "choose a different XY position, rotate, modestly uniformly shrink with scale_factor "
            "(e.g. 0.9, preserving realistic sizes), or select bundle_id from the attempted variants. "
            "Use max_attempts=1 for individual variant decisions or larger values for automatic substitution. "
            "Keep the normal whole-room design, render, critique and revision workflow. "
            "Treat a bundle as grouped furniture: use revise_cached_bundle(root_object_id,x,y,yaw_deg,"
            "scale_factor,bundle_id) to move, rotate, resize or replace an accepted group, and "
            "remove_cached_bundle to remove it. Revisions that fail restore the original group. "
            "Choose adjustments or individual generation based on room geometry and critique, "
            "without a mandatory retry count. Do not duplicate groups or populate their filled surfaces."
        )
    return "\n".join(lines)


class Stage2Constraints:
    """Per-room native scene hook; manifest and geometry remain in world coordinates."""

    def __init__(self, plan, house_layout, scene):
        self.plan, self.scene = plan, scene
        self.layout = extract_layout_2d(house_layout)
        placed = house_layout.get_placed_room(scene.room_id)
        self.origin = np.array(placed.position) + [placed.width / 2, placed.depth / 2]
        self.room = Polygon(
            next(r.polygon_xy for r in self.layout.rooms if r.id == scene.room_id)
        )
        self.spec = house_layout.get_room_spec(scene.room_id)
        self.manifest = Stage2NavManifest()
        self.locked = {}

    def world_pose(self, obj, pose=None):
        matrix = _matrix(obj.transform if pose is None else pose).copy()
        matrix[:2, 3] += self.origin
        return matrix

    def check_object(self, obj, pose=None, bbox=None):
        from scenesmith.agent_utils.room import ObjectType

        if obj.object_type != ObjectType.FURNITURE:
            return
        bounds = (obj.bbox_min, obj.bbox_max) if bbox is None else bbox
        world = self.world_pose(obj, pose)
        if violates_corridor_keepout(bounds, world, self.plan):
            raise ValueError("Navigation corridor rejects furniture: " + obj.name)
        footprint = bbox_projection(bounds, world)
        if str(obj.object_id) not in self.locked and violates_landmark_proximity(
            obj, footprint, self.scene.room_id, self.plan
        ):
            raise ValueError(
                f"Navigation landmark proximity (blacklist) rejects background asset '{obj.name}' within 1.50m of a locked landmark"
            )
        if not self.room.buffer(1e-8).covers(footprint):
            raise ValueError(
                "Furniture bounding box extends outside the room: " + obj.name
            )
        for other in self.scene.objects.values():
            if (
                other is obj
                or other.object_id == obj.object_id
                or other.object_type != ObjectType.FURNITURE
                or (
                    obj.metadata.get("combo_instance_id") is not None
                    and obj.metadata["combo_instance_id"]
                    == other.metadata.get("combo_instance_id")
                )
            ):
                continue
            if (
                footprint.intersection(
                    bbox_projection(
                        (other.bbox_min, other.bbox_max), self.world_pose(other)
                    )
                ).area
                > 1e-6
            ):
                raise ValueError("Furniture bounding boxes overlap: " + other.name)

    def check_mutable(self, object_id):
        if str(object_id) in self.locked:
            raise ValueError("Navigation key object is locked: " + str(object_id))

    def check_restore(self, state):
        for oid, snapshot in self.locked.items():
            if snapshot["metadata"].get("combo_locked") and not snapshot[
                "metadata"
            ].get("nav_locked"):
                continue  # Cached groups can be revised/restored as complete units.
            if state["objects"][oid] != snapshot:
                raise ValueError(
                    "Checkpoint changes a locked navigation object: " + oid
                )
        from .bundle_cache import restore_bundle_checkpoint

        restore_bundle_checkpoint(self, state)

    def check_rescale(self, object_id, scale):
        obj = self.scene.get_object(object_id)
        for other in self.scene.objects.values():
            if other.sdf_path == obj.sdf_path:
                self.check_mutable(other.object_id)
                self.check_object(
                    other, bbox=(other.bbox_min * scale, other.bbox_max * scale)
                )

    def _place(self, asset, xy, yaw, normal, kind, *, required_zone_poly=None):
        from pydrake.all import RollPitchYaw

        from scenesmith.agent_utils.room import copy_scene_object_with_new_pose

        # Anchor is bbox center XY, floor contact is actual bbox bottom.
        rotation = RollPitchYaw(0, 0, math.radians(yaw)).ToRotationMatrix().matrix()
        center = (asset.bbox_min + asset.bbox_max) / 2
        translation = np.r_[xy, -asset.bbox_min[2]]
        translation[:2] -= (rotation @ center)[:2]
        world = np.eye(4)
        world[:3, :3] = rotation
        world[:3, 3] = translation
        world = push_bbox_outward(
            (asset.bbox_min, asset.bbox_max),
            world,
            self.plan.corridor_keepout_polys,
            self.room,
            normal,
        )
        obj = copy_scene_object_with_new_pose(
            self.scene,
            asset,
            x=world[0, 3] - self.origin[0],
            y=world[1, 3] - self.origin[1],
            z=world[2, 3],
            yaw=math.radians(yaw),
        )
        obj.object_id = self.scene.generate_unique_id(
            self.scene.room_id + "_" + asset.name
        )
        obj.immutable = True
        obj.metadata.update(nav_locked=True, nav_kind=kind)
        # Landmark acquisition deliberately bypasses the background blacklist.
        bounds = (obj.bbox_min, obj.bbox_max)
        if (
            kind in {"blocker", "detour_obstacle"}
            and bbox_projection(
                bounds,
                world,
                (self.plan.robot_profile.z_min, self.plan.robot_profile.robot_height),
            ).is_empty
        ):
            raise ValueError(f"Selected {kind} does not intersect robot height")
        # Validate the whole footprint after rotation and corridor displacement.
        # Requested dimensions are only retrieval hints: proportional scaling
        # can leave an actual asset much wider/deeper than its reserved zone.
        footprint = bbox_projection(bounds, world)
        if required_zone_poly is not None and not required_zone_poly.buffer(
            1e-8
        ).covers(footprint):
            raise ValueError(
                f"{kind} bounding box must be fully contained in its required "
                f"navigation zone: footprint_bounds={footprint.bounds}, "
                f"zone_bounds={required_zone_poly.bounds}"
            )
        for other in self.scene.get_objects_by_type(obj.object_type):
            if (
                footprint.intersection(
                    bbox_projection(
                        (other.bbox_min, other.bbox_max), self.world_pose(other)
                    )
                ).area
                > 1e-6
            ):
                raise ValueError("Key object bounding boxes overlap: " + other.name)
        # Install the lock before scene.add_object: key assets are exempt only
        # from the blacklist; they still cannot enter the safety corridor.
        self.locked[str(obj.object_id)] = obj.to_dict(scene_dir=self.scene.scene_dir)
        self.scene.add_object(obj)
        self.manifest.locked_object_ids.append(str(obj.object_id))
        bbox_center = np.mean(np.array(footprint.exterior.coords)[:-1], axis=0)
        return obj, tuple(bbox_center)

    def _revise_preplace_spec(
        self, manager, task, current_query, current_dims, actual_dims, error_msg
    ):
        """Tighten dimensions (and optionally blocker query) after preplace rejection."""
        dims = [float(d) for d in current_dims]
        if "robot height" in error_msg:
            dims[2] = max(dims[2], float(self.plan.robot_profile.z_min) + 0.35)
        else:
            dims[0] = max(0.18, round(min(dims[0], float(actual_dims[0])) * 0.78, 3))
            dims[1] = max(0.18, round(min(dims[1], float(actual_dims[1])) * 0.78, 3))
        if task["kind"] not in {"blocker", "detour_obstacle"}:
            return current_query, dims
        try:
            reply = manager.vlm_service.create_completion(
                model=manager.cfg.openai.model,
                messages=[
                    {
                        "role": "system",
                        "content": 'Return JSON {"query":"compact furniture query","dimensions":[width,depth,height]}. '
                        "Previous obstacle/blocker asset failed placement. Pick a more compact floor-standing furnishing matching "
                        "room type/style and excluding blacklist, smaller than failed_dimensions and within max_dimensions if provided.",
                    },
                    {
                        "role": "user",
                        "content": json.dumps(
                            {
                                "room_type": self.spec.room_type,
                                "previous_query": current_query,
                                "failed_dimensions": actual_dims,
                                "max_dimensions": task.get("max_dimensions"),
                                "error": error_msg,
                                "blacklist": self.plan.distractor_blacklist,
                            }
                        ),
                    },
                ],
                reasoning_effort="low",
                verbosity="low",
                response_format={"type": "json_object"},
            )
            parsed = json.loads(reply)
            candidate_query = parsed.get("query")
            candidate_dims = parsed.get("dimensions")
            if (
                isinstance(candidate_query, str)
                and candidate_query.strip()
                and not is_blacklisted_asset(
                    {"name": candidate_query}, self.plan.distractor_blacklist
                )
            ):
                current_query = candidate_query.strip()
            if (
                isinstance(candidate_dims, list)
                and len(candidate_dims) == 3
                and all(isinstance(v, (int, float)) and v > 0 for v in candidate_dims)
            ):
                dims = [
                    max(0.18, min(dims[0], float(candidate_dims[0]))),
                    max(0.18, min(dims[1], float(candidate_dims[1]))),
                    float(candidate_dims[2]),
                ]
        except Exception:
            pass
        return current_query, dims

    def preplace(
        self,
        manager,
        max_candidate_retries: int = 3,
        *,
        max_obstacle_candidate_retries: int = 16,
    ):
        from scenesmith.agent_utils.asset_manager import AssetGenerationRequest
        from scenesmith.agent_utils.room import ObjectType

        landmarks = [
            lm for lm in self.plan.landmark_anchors if lm.room_id == self.scene.room_id
        ]
        blockers = [
            z
            for z in self.plan.blocking_zones
            if z.room_id == self.scene.room_id and not z.blocked_by_wall
        ]
        detours = [
            z for z in self.plan.detour_obstacles if z.room_id == self.scene.room_id
        ]
        tasks = [
            {
                "id": lm.id,
                "query": (
                    lm.asset_query
                    if lm.placement_level == "floor"
                    else lm.support_asset_query
                ),
                "xy": lm.position_xy,
                "yaw_deg": lm.yaw_deg,
                "kind": "landmark",
            }
            for lm in landmarks
        ]
        tasks += [
            {"id": str(z.seg_id), "kind": "blocker", "xy": z.position_xy}
            for z in blockers
        ]
        tasks += [
            {
                "id": z.id,
                "kind": "detour_obstacle",
                "xy": z.position_xy,
                "yaw_deg": z.yaw_deg,
                "max_dimensions": [z.max_width_m, z.max_depth_m, 0.70],
                "suggested_query": z.asset_hint,
            }
            for z in detours
        ]
        if not tasks:
            return self.manifest
        keepout = unary_union([Polygon(p) for p in self.plan.corridor_keepout_polys])
        for task in tasks:
            point = Point(task["xy"])
            task["distance_to_corridor_m"] = keepout.distance(point)
            task["distance_to_wall_m"] = self.room.boundary.distance(point)
        # Generic dimension/query planning only; native AssetManager retrieves meshes.
        request = {
            "room_type": self.spec.room_type,
            "room_style_and_description": self.spec.prompt,
            "room_bounds": self.room.bounds,
            "tasks": tasks,
            "blacklist": self.plan.distractor_blacklist,
            "corridors": self.plan.corridor_keepout_polys,
            "robot_profile": self.plan.robot_profile.model_dump(),
        }
        result = manager.vlm_service.create_completion(
            model=manager.cfg.openai.model,
            messages=[
                {
                    "role": "system",
                    "content": 'Return JSON {"assets":[{"id":"task id","query":"specific furniture query","dimensions":[width,depth,height]}]}. '
                    "One asset per task, in input order. Preserve landmark queries exactly. For blockers and detour_obstacles choose a room-appropriate "
                    "floor-standing furnishing using room type/style, excluding blacklist. Choose realistic physical dimensions "
                    "that fit at the given XY outside all safety corridors, with robot-height overlap. "
                    "For detour_obstacles, honor suggested_query when room-appropriate and not blacklisted, and keep width/depth <= max_dimensions. "
                    "Do not squeeze full-size furniture into a tiny gap: select naturally compact furniture for blockers and detour_obstacles. "
                    "Dimensions are meters, width X and depth Y in the object frame. Landmarks face their supplied path stop. "
                    "Blockers and straight-segment detour_obstacles have local X width perpendicular to route heading and local Y depth along route heading.",
                },
                {"role": "user", "content": json.dumps(request)},
            ],
            reasoning_effort="low",
            verbosity="low",
            response_format={"type": "json_object"},
        )
        (self.scene.scene_dir / "nav_asset_request.json").write_text(
            json.dumps(request, indent=2)
        )
        (self.scene.scene_dir / "nav_asset_selection.json").write_text(result)
        specs = json.loads(result)["assets"]
        for task, spec in zip(tasks, specs, strict=True):
            if spec["id"] != task["id"]:
                raise ValueError("Asset planning task IDs are out of order")
            if task["kind"] == "landmark" and spec["query"] != task["query"]:
                raise ValueError("Asset planning changed a landmark query")
            if task["kind"] in {"blocker", "detour_obstacle"} and is_blacklisted_asset(
                {"name": spec["query"]}, self.plan.distractor_blacklist
            ):
                raise ValueError("Obstacle query matches distractor blacklist")
            if task["kind"] == "landmark":
                seg_id = next(l.anchor_seg_id for l in landmarks if l.id == task["id"])
            elif task["kind"] == "blocker":
                seg_id = int(task["id"])
            else:
                seg_id = next(z.seg_id for z in detours if z.id == task["id"])
            segment = next(s for s in self.plan.anchored_segments if s.seg_id == seg_id)
            excluded_uids: list[str] = []
            current_query = spec["query"]
            current_dims = [float(v) for v in spec["dimensions"]]
            last_error: ValueError | None = None
            candidate_limit = (
                max_candidate_retries
                if task["kind"] == "landmark"
                else max_obstacle_candidate_retries
            )
            for attempt in range(candidate_limit):
                req_kwargs = dict(
                    object_descriptions=[current_query],
                    short_names=[current_query],
                    object_type=ObjectType.FURNITURE,
                    desired_dimensions=[current_dims],
                    style_context=self.spec.prompt,
                )
                if excluded_uids:
                    req_kwargs["exclude_uids"] = list(excluded_uids)
                acquired = manager.generate_assets(AssetGenerationRequest(**req_kwargs))
                if acquired.failed_assets and excluded_uids:
                    # If excluding prior UIDs exhausted alternatives, retry with tightened dims on best match.
                    acquired = manager.generate_assets(
                        AssetGenerationRequest(
                            object_descriptions=[current_query],
                            short_names=[current_query],
                            object_type=ObjectType.FURNITURE,
                            desired_dimensions=[current_dims],
                            style_context=self.spec.prompt,
                        )
                    )
                if acquired.failed_assets:
                    if last_error is not None:
                        raise last_error
                    raise RuntimeError(acquired.failed_assets[0].error_message)
                (asset,) = acquired.successful_assets
                asset.metadata.update(intrinsic_asset_metadata(manager, asset))
                try:
                    if task["kind"] == "landmark":
                        lm = next(l for l in landmarks if l.id == task["id"])
                        line = LineString([segment.start_xy, segment.end_xy])
                        closest = np.array(
                            nearest_points(line, Point(lm.position_xy))[0].coords[0]
                        )
                        normal = np.array(lm.position_xy) - closest
                        obj, position = self._place(
                            asset, lm.position_xy, lm.yaw_deg, normal, "landmark"
                        )
                        self.manifest.placed_landmarks.append(
                            PlacedLandmarkRecord(
                                landmark_id=lm.id,
                                role=lm.role,
                                room_id=lm.room_id,
                                placement_level=lm.placement_level,
                                object_id=(
                                    str(obj.object_id)
                                    if lm.placement_level == "floor"
                                    else None
                                ),
                                support_object_id=(
                                    str(obj.object_id)
                                    if lm.placement_level == "surface"
                                    else None
                                ),
                                position_xy=position,
                                yaw_deg=lm.yaw_deg,
                            )
                        )
                    elif task["kind"] == "blocker":
                        z = next(z for z in blockers if str(z.seg_id) == task["id"])
                        normal = np.array(z.position_xy) - segment.end_xy
                        yaw = (
                            segment.yaw_deg + 90
                        ) % 360  # Width across path, depth along path.
                        if is_blacklisted_asset(asset, self.plan.distractor_blacklist):
                            raise ValueError(
                                "Retrieved blocker matches blacklist: " + asset.name
                            )
                        obj, position = self._place(
                            asset,
                            z.position_xy,
                            yaw,
                            normal,
                            "blocker",
                            required_zone_poly=Polygon(z.polygon_xy),
                        )
                        self.manifest.placed_blockers.append(
                            PlacedBlockerRecord(
                                seg_id=z.seg_id,
                                room_id=z.room_id,
                                object_id=str(obj.object_id),
                                position_xy=position,
                                yaw_deg=yaw,
                            )
                        )
                    else:
                        z = next(z for z in detours if z.id == task["id"])
                        nearest = np.array(
                            nearest_points(keepout, Point(z.position_xy))[0].coords[0]
                        )
                        normal = np.array(z.position_xy) - nearest
                        if np.linalg.norm(normal) < 1e-6:
                            normal = np.array([1.0, 0.0])
                        if is_blacklisted_asset(asset, self.plan.distractor_blacklist):
                            raise ValueError(
                                "Retrieved detour obstacle matches blacklist: "
                                + asset.name
                            )
                        obj, position = self._place(
                            asset,
                            z.position_xy,
                            z.yaw_deg,
                            normal,
                            "detour_obstacle",
                            required_zone_poly=Polygon(z.polygon_xy),
                        )
                        self.manifest.placed_detour_obstacles.append(
                            PlacedDetourObstacleRecord(
                                id=z.id,
                                seg_id=z.seg_id,
                                room_id=z.room_id,
                                pattern=z.pattern,
                                object_id=str(obj.object_id),
                                position_xy=position,
                                yaw_deg=z.yaw_deg,
                            )
                        )
                    break
                except ValueError as error:
                    last_error = error
                    uid = asset.metadata.get("object_uid")
                    if uid and uid not in excluded_uids:
                        excluded_uids.append(uid)
                    if attempt == candidate_limit - 1:
                        raise
                    console_logger.warning(
                        "Stage 2 preplacement attempt %d/%d failed for %s (%s); revising with exclude_uids=%s: %s",
                        attempt + 1,
                        candidate_limit,
                        task["id"],
                        current_query,
                        excluded_uids,
                        error,
                    )
                    actual_dims = (asset.bbox_max - asset.bbox_min).tolist()
                    current_query, current_dims = self._revise_preplace_spec(
                        manager,
                        task,
                        current_query,
                        current_dims,
                        actual_dims,
                        str(error),
                    )
        return self.manifest


def render_stage2_preview(layout, plan, placed_objects, output_png):
    """placed_objects contain world-pose bbox data, plus nav_kind metadata."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    from matplotlib.patches import Patch as LegendPatch, Polygon as Patch

    # Draw Stage 1's exact geometry and arrows, then overlay actual asset boxes.
    # Keep plotting local here rather than adding hooks to the Stage 1 module.
    fig, ax = plt.subplots(figsize=(10, 8))
    for room in layout.rooms:
        poly = Polygon(room.polygon_xy)
        walls = poly.boundary
        for door in layout.doorways:
            if room.id in (door.from_room, door.to_room) and door.is_open:
                walls = walls.difference(_door_line(door).buffer(0.2, cap_style=2))
        for line in getattr(walls, "geoms", [walls]):
            ax.plot(*line.xy, color="black", lw=2)
        p = poly.representative_point()
        ax.text(p.x, p.y, room.room_type, alpha=0.5)
    for door in layout.doorways:
        n = np.array(door.normal_xy)
        t = np.array([-n[1], n[0]]) * door.width_m / 2
        points = np.array([door.center_xy - t, door.center_xy + t])
        ax.plot(*points.T, color="cyan", lw=4)
    for coords in plan.corridor_keepout_polys:
        ax.add_patch(Patch(coords, facecolor="gold", alpha=0.3))
    for s in plan.anchored_segments:
        if s.effective_length_m:
            ax.annotate(
                "",
                xy=s.end_xy,
                xytext=s.start_xy,
                arrowprops=dict(arrowstyle="->", color="black"),
            )
    colors = {
        "landmark": "royalblue",
        "blocker": "darkorange",
        "detour_obstacle": "crimson",
        "background": "gray",
    }
    for record in placed_objects:
        poly = bbox_projection(record["bbox"], record["pose"])
        ax.add_patch(
            Patch(
                list(poly.exterior.coords),
                facecolor=colors[record["kind"]],
                alpha=0.65,
                edgecolor="black",
            )
        )
        p = poly.centroid
        ax.text(p.x, p.y, record["name"], fontsize=7)
    ax.scatter(*plan.start_pose[:2], c="green", s=60)
    ax.scatter(*plan.anchored_segments[-1].end_xy, c="red", marker="x", s=60)
    ax.set(
        aspect="equal",
        xlabel="World X (m)",
        ylabel="World Y (m)",
        title="Stage 2: blue locked landmarks / orange blockers / gray background",
    )
    ax.legend(
        handles=[
            LegendPatch(facecolor="gold", alpha=0.3, label="Corridor keepout"),
            *[
                LegendPatch(facecolor=color, alpha=0.65, label=kind)
                for kind, color in colors.items()
            ],
        ],
        loc="upper right",
        fontsize=8,
    )
    ax.grid(alpha=0.15)
    Path(output_png).parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(output_png, dpi=160, bbox_inches="tight")
    plt.close(fig)
