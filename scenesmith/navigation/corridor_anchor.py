"""Stage 1 world-XY adapter and deterministic corridor placement (meters)."""

import json
import math

from dataclasses import dataclass, field
from itertools import product
from pathlib import Path
from typing import Literal

import numpy as np

from pydantic import BaseModel, ConfigDict
from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import unary_union

from .schema import NavBlueprint, RobotProfile

XY = tuple[float, float]


@dataclass
class Room2D:
    id: str
    room_type: str
    polygon_xy: list[XY]


@dataclass
class Doorway2D:
    id: str
    from_room: str
    to_room: str | None  # None for an exterior opening.
    center_xy: XY
    normal_xy: XY
    width_m: float
    is_open: bool = True


@dataclass
class Layout2D:
    rooms: list[Room2D]
    doorways: list[Doorway2D] = field(default_factory=list)


def extract_layout_2d(source) -> Layout2D:
    """Read native HouseLayout, its to_dict(), or house_layout.json.

    PlacedRoom coordinates are global lower-left corners. Wall opening offsets
    are LEFT edges, despite some native dataclass comments saying center.
    Native DOOR/OPEN geometry has no door leaf; windows are not passages.
    """
    if isinstance(source, (str, Path)):
        source = json.loads(Path(source).read_text())
    elif hasattr(source, "to_dict"):
        source = source.to_dict()
    source = source.get("layout", source)
    specs = {r["id"]: r for r in source["rooms"]}
    placed = source.get("placed_rooms") or []
    if not placed:
        raise ValueError(
            "Stage 1 has no placed_rooms; generate the room geometry first"
        )
    rooms, doors, seen = [], [], set()
    for r in placed:
        x, y = r["position"]
        # Native walls occupy the inside of the nominal room boundary.
        thickness = (
            source.get("room_geometries", {})
            .get(r["room_id"], {})
            .get("wall_thickness", 0.0)
        )
        poly = box(x, y, x + r["width"], y + r["depth"]).buffer(
            -thickness, join_style=2
        )
        rooms.append(
            Room2D(
                r["room_id"], specs[r["room_id"]]["type"], list(poly.exterior.coords)
            )
        )
        for wall in r.get("walls", []):
            a, b = np.array(wall["start_point"]), np.array(wall["end_point"])
            tangent = (b - a) / np.linalg.norm(b - a)
            normals = {
                "east": (1, 0),
                "west": (-1, 0),
                "north": (0, 1),
                "south": (0, -1),
            }
            for opening in wall.get("openings", []):
                if opening["opening_type"] not in {"door", "open"}:
                    continue
                oid = opening["opening_id"]
                if oid in seen:
                    continue
                center = a + tangent * (
                    opening["position_along_wall"] + opening["width"] / 2
                )
                # T-junction walls can face multiple rooms: locate this opening.
                other = next(
                    (
                        p["room_id"]
                        for p in placed
                        if p["room_id"] in wall.get("faces_rooms", [])
                        and box(
                            *p["position"],
                            p["position"][0] + p["width"],
                            p["position"][1] + p["depth"],
                        ).distance(Point(center))
                        < 1e-6
                    ),
                    None,
                )
                if other is None and wall.get("faces_rooms"):
                    continue  # No adjacent room actually overlaps this opening.
                key = (
                    tuple(sorted((r["room_id"], other or ""))),
                    tuple(np.round(center, 6)),
                    round(opening["width"], 6),
                )
                if key in seen:
                    continue
                seen.update((oid, key))
                doors.append(
                    Doorway2D(
                        oid,
                        r["room_id"],
                        other,
                        tuple(center),
                        normals[wall["direction"]],
                        opening["width"],
                        opening.get("is_open", True),
                    )
                )
    return Layout2D(rooms, doors)


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class AnchoredSegment(_Record):
    seg_id: int
    room_id: str
    action: str
    start_xy: XY
    end_xy: XY
    yaw_deg: float
    effective_length_m: float


class LandmarkAnchor(_Record):
    id: str
    role: str
    room_id: str
    asset_query: str
    placement_level: str
    support_asset_query: str | None
    position_xy: XY
    yaw_deg: float
    anchor_seg_id: int


class BlockingZone(_Record):
    seg_id: int
    room_id: str
    blocked_by_wall: bool
    position_xy: XY | None = None
    polygon_xy: list[XY] = []


class DetourObstacleZone(_Record):
    id: str
    room_id: str
    pattern: Literal["jog", "chicane", "corner"]
    seg_id: int
    position_xy: XY
    yaw_deg: float
    max_width_m: float
    max_depth_m: float
    polygon_xy: list[XY]
    asset_hint: str | None = None


class AnchoredNavPlan(_Record):
    instruction: str
    robot_profile: RobotProfile
    room_id_map: dict[str, str]
    start_pose: tuple[float, float, float]
    anchored_segments: list[AnchoredSegment]
    corridor_keepout_polys: list[list[XY]]
    landmark_anchors: list[LandmarkAnchor]
    blocking_zones: list[BlockingZone]
    distractor_blacklist: list[str]
    detour_obstacles: list[DetourObstacleZone] = []


def _direction(yaw):
    angle = math.radians(yaw)
    return np.array([math.cos(angle), math.sin(angle)])


def _door_line(door):
    n = np.array(door.normal_xy, dtype=float)
    n /= np.linalg.norm(n)
    t = np.array([-n[1], n[0]]) * door.width_m / 2
    return LineString([np.array(door.center_xy) - t, np.array(door.center_xy) + t])


def normalize_room_type(value):
    """Canonical architectural names shared by inventory checks and anchoring."""
    value = " ".join(value.lower().replace("_", " ").replace("-", " ").split())
    return {
        "foyer": "entryway",
        "entrance": "entryway",
        "entry": "entryway",
        "corridor": "hallway",
        "livingroom": "living room",
    }.get(value, value)


def _room_maps(bp, layout):
    kind = normalize_room_type

    options = []
    for b in bp.rooms:
        exact = [r.id for r in layout.rooms if kind(r.room_type) == kind(b.room_type)]
        # Native designers often label an entrance hall "hallway". Prefer
        # exact types, then this narrow architectural synonym; never any room.
        halls = {"entryway", "hallway"}
        alternatives = [
            r.id
            for r in layout.rooms
            if r.id not in exact
            and kind(r.room_type) in halls
            and kind(b.room_type) in halls
        ]
        options.append(exact + alternatives)
    if any(not o for o in options):
        raise ValueError(
            "Missing matching room types: "
            + ", ".join(b.room_type for b, o in zip(bp.rooms, options) if not o)
        )
    for ids in product(*options):
        if len(set(ids)) != len(ids):
            continue
        mapping = dict(zip((r.id for r in bp.rooms), ids))
        choices = []
        for t in bp.transitions:
            candidates = [
                d
                for d in layout.doorways
                if {d.from_room, d.to_room}
                == {mapping[t.from_room], mapping[t.to_room]}
                and d.is_open
                and d.width_m >= bp.robot_profile.min_door_width
            ]
            choices.append(sorted(candidates, key=lambda d: (-d.width_m, d.id)))
        for ds in product(*choices):
            yield mapping, dict(zip((t.id for t in bp.transitions), ds))


def _integrate(bp, mapping, lengths, start=(0.0, 0.0), yaw=0.0):
    p = np.array(start, dtype=float)
    result = []
    for s, length in zip(bp.segments, lengths):
        yaw += s.turn_angle_deg
        q = p + _direction(yaw) * length
        result.append(
            AnchoredSegment(
                seg_id=s.seg_id,
                room_id=mapping[s.room_id],
                action=s.action,
                start_xy=tuple(p),
                end_xy=tuple(q),
                yaw_deg=yaw % 360,
                effective_length_m=length,
            )
        )
        p = q
    return result


def _at_first_door(bp, mapping, doors, lengths):
    i = next(i for i, s in enumerate(bp.segments) if s.action == "cross_doorway")
    door = doors[bp.segments[i].transition_id]
    n = np.array(door.normal_xy)
    if mapping[bp.segments[i].room_id] != door.to_room:
        n = -n
    yaw = math.degrees(math.atan2(n[1], n[0])) - sum(
        s.turn_angle_deg for s in bp.segments[: i + 1]
    )
    relative = _integrate(bp, mapping, lengths, yaw=yaw)
    midpoint = (np.array(relative[i].start_xy) + relative[i].end_xy) / 2
    start = np.array(door.center_xy) - midpoint
    return _integrate(bp, mapping, lengths, start, yaw), (
        float(start[0]),
        float(start[1]),
        yaw % 360,
    )


def _check_corridors(bp, polys, doors, segments):
    corridors, invalid = [], []
    for s, original in zip(segments, bp.segments):
        if s.effective_length_m == 0:
            continue
        corridor = LineString([s.start_xy, s.end_xy]).buffer(
            bp.robot_profile.safe_distance
        )
        allowed = polys[s.room_id]
        if s.action == "cross_doorway":
            d = doors[original.transition_id]
            n = _direction(s.yaw_deg)
            desired = np.array(d.normal_xy) * (1 if s.room_id == d.to_room else -1)
            midpoint = (np.array(s.start_xy) + s.end_xy) / 2
            if (
                np.linalg.norm(midpoint - d.center_xy) > 1e-5
                or np.dot(n, desired) < 1 - 1e-6
            ):
                invalid.append(s.seg_id)
            # Bridge the actual wall thickness only through the doorway.
            tube = _door_line(d).buffer(0.2, cap_style=2)
            allowed = unary_union([polys[d.from_room], polys[d.to_room], tube])
        if not allowed.buffer(1e-8).covers(corridor):
            invalid.append(s.seg_id)
        corridors.append(corridor)
    return corridors, invalid


class _PlacementError(ValueError):
    def __init__(self, message, seg_ids):
        super().__init__(message)
        self.seg_ids = seg_ids


def _oriented_box(center, axis_x, axis_y, half_x, half_y):
    return Polygon(
        [
            center - half_x * axis_x - half_y * axis_y,
            center + half_x * axis_x - half_y * axis_y,
            center + half_x * axis_x + half_y * axis_y,
            center - half_x * axis_x + half_y * axis_y,
        ]
    )


def _compute_detour_zones(bp, polys, keepout, segments):
    zones = []
    for d in bp.detour_obstacles:
        seg = segments[d.anchor_seg_id]
        room_poly = polys[seg.room_id]
        chosen = None
        if d.pattern in {"jog", "chicane"}:
            n = _direction(seg.yaw_deg)
            t = np.array([-n[1], n[0]])
            sign = 1.0 if d.side == "left" else -1.0
            center = (
                np.array(seg.end_xy) + 0.95 * n - 0.08 * sign * t
                if d.pattern == "jog"
                else np.array(seg.end_xy) + 0.95 * n
            )
            yaw = (seg.yaw_deg + 90.0) % 360.0
            candidates = (
                (
                    (0.64, 0.64),
                    (0.56, 0.56),
                    (0.48, 0.48),
                    (0.40, 0.40),
                )
                if d.pattern == "jog"
                else (
                    (0.76, 0.76),
                    (0.66, 0.66),
                    (0.56, 0.56),
                    (0.44, 0.44),
                )
            )
            for width_m, depth_m in candidates:
                poly = _oriented_box(center, t, n, width_m / 2, depth_m / 2)
                if room_poly.buffer(1e-8).covers(poly) and not keepout.intersects(poly):
                    chosen = (center, yaw, width_m, depth_m, poly)
                    break
        else:
            prev_seg = segments[d.anchor_seg_id - 1]
            next_seg = segments[d.anchor_seg_id + 1]
            ua = _direction(prev_seg.yaw_deg)
            ub = _direction(next_seg.yaw_deg)
            bisector = ub - ua
            norm = np.linalg.norm(bisector)
            if norm > 1e-8:
                bisector /= norm
                t_a = np.array([-ua[1], ua[0]])
                yaw = (
                    math.degrees(math.atan2(-bisector[1], -bisector[0])) - 90.0
                ) % 360.0
                turn_xy = np.array(seg.start_xy)
                for size in (0.50, 0.44, 0.38):
                    for offset in (0.75, 0.85, 0.92, 1.02, 1.15):
                        center = turn_xy + offset * bisector
                        poly = _oriented_box(center, ua, t_a, size / 2, size / 2)
                        if room_poly.buffer(1e-8).covers(
                            poly
                        ) and not keepout.intersects(poly):
                            chosen = (
                                center,
                                prev_seg.yaw_deg % 360.0,
                                size,
                                size,
                                poly,
                            )
                            break
                    if chosen is not None:
                        break
        if chosen is None:
            raise _PlacementError(
                f"Detour obstacle {d.id} ({d.pattern}) conflicts with corridor or room wall",
                [d.anchor_seg_id],
            )
        center, yaw, width_m, depth_m, poly = chosen
        zones.append(
            DetourObstacleZone(
                id=d.id,
                room_id=seg.room_id,
                pattern=d.pattern,
                seg_id=d.anchor_seg_id,
                position_xy=(float(center[0]), float(center[1])),
                yaw_deg=float(yaw),
                max_width_m=float(width_m),
                max_depth_m=float(depth_m),
                polygon_xy=list(poly.exterior.coords),
                asset_hint=d.asset_hint,
            )
        )
    return zones


def _finish(bp, layout, mapping, doors, polys, segments, pose):
    corridors, invalid = _check_corridors(bp, polys, doors, segments)
    if invalid:
        raise _PlacementError(
            f"Segments {sorted(set(invalid))} exceed room clearance or miss a doorway; enlarge rooms or align openings with the route",
            invalid,
        )
    keepout = unary_union(corridors)
    anchors = []
    for lm in bp.landmarks:
        s = segments[lm.anchor_seg_id]
        n = _direction(s.yaw_deg)
        if lm.relation == "ahead_of_end":
            origin = np.array(s.end_xy)
            min_landmark_offset = bp.robot_profile.safe_distance + 0.30
            landmark_wall_margin = 0.35
            preferred_offset = max(lm.dist_m, min_landmark_offset)
            preferred_reserve = preferred_offset + landmark_wall_margin
            # Preserve the requested offset while shortening. Only at the
            # 0.8m straight-length floor may the offset fall back to its minimum.
            offsets = [preferred_reserve - landmark_wall_margin]
            if s.effective_length_m <= 0.8 + 1e-8:
                offsets = np.linspace(preferred_offset, min_landmark_offset, 101)
            room = polys[s.room_id]
            pos = None
            for offset in offsets:
                candidate = origin + n * offset
                point = Point(candidate)
                reserve_ray = LineString(
                    [origin, origin + n * (offset + landmark_wall_margin)]
                )
                if (
                    room.buffer(1e-8).covers(reserve_ray)
                    and room.covers(point)
                    and room.boundary.distance(point) >= landmark_wall_margin - 1e-8
                    and keepout.distance(point) >= 0.30 - 1e-8
                ):
                    pos = candidate
                    break
        else:
            origin = np.array(s.start_xy) + n * s.effective_length_m * (
                0.8 if lm.role == "target" else 0.5
            )
            vector = np.array([-n[1], n[0]]) * (
                1 if lm.relation == "left_of_seg" else -1
            )
            pos = origin + vector * max(
                lm.dist_m, bp.robot_profile.safe_distance + 0.25
            )
        if (
            pos is None
            or not polys[s.room_id].covers(Point(pos))
            or keepout.intersects(Point(pos))
        ):
            raise _PlacementError(
                f"Landmark {lm.id} lies outside room or in another corridor; need more lateral/forward space",
                [s.seg_id],
            )
        facing = origin - pos
        anchors.append(
            LandmarkAnchor(
                **{
                    k: getattr(lm, k)
                    for k in (
                        "id",
                        "role",
                        "asset_query",
                        "placement_level",
                        "support_asset_query",
                        "anchor_seg_id",
                    )
                },
                room_id=s.room_id,
                position_xy=tuple(pos),
                # SceneSmith furniture assets face +Y at yaw=0; align +Y with facing.
                yaw_deg=(math.degrees(math.atan2(facing[1], facing[0])) - 90.0) % 360,
            )
        )
    blockers = []
    for original, s in zip(bp.segments, segments):
        if original.end_blocking != "wall_or_furniture_ahead":
            continue
        p, n = np.array(s.end_xy), _direction(s.yaw_deg)
        walls = polys[s.room_id].boundary
        for d in layout.doorways:
            if s.room_id in (d.from_room, d.to_room) and d.is_open:
                walls = walls.difference(_door_line(d).buffer(0.21, cap_style=2))
        blocked = walls.intersects(LineString([p + 0.5 * n, p + 1.1 * n]))
        zone = BlockingZone(seg_id=s.seg_id, room_id=s.room_id, blocked_by_wall=blocked)
        if not blocked:
            t = np.array([-n[1], n[0]]) * 0.1
            poly = Polygon(
                [p + 0.65 * n - t, p + 0.95 * n - t, p + 0.95 * n + t, p + 0.65 * n + t]
            )
            if not polys[s.room_id].covers(poly) or keepout.intersects(poly):
                raise _PlacementError(
                    f"Blocker at segment {s.seg_id} conflicts with corridor/wall; need larger room or a wall 0.5..1.1m ahead",
                    [s.seg_id],
                )
            zone.position_xy = tuple(p + 0.8 * n)
            zone.polygon_xy = list(poly.exterior.coords)
        blockers.append(zone)
    detour_zones = _compute_detour_zones(bp, polys, keepout, segments)
    return AnchoredNavPlan(
        instruction=bp.instruction,
        robot_profile=bp.robot_profile,
        room_id_map=mapping,
        start_pose=pose,
        anchored_segments=segments,
        corridor_keepout_polys=[list(p.exterior.coords) for p in corridors],
        landmark_anchors=anchors,
        blocking_zones=blockers,
        distractor_blacklist=bp.distractor_blacklist,
        detour_obstacles=detour_zones,
    )


def anchor_blueprint_to_layout(
    blueprint: NavBlueprint, layout: Layout2D
) -> AnchoredNavPlan:
    bp = blueprint
    polys = {r.id: Polygon(r.polygon_xy) for r in layout.rooms}
    if any(not p.is_valid or p.area <= 0 for p in polys.values()):
        raise ValueError("Invalid room polygon")
    error = "Missing connected open doorway with width >= " + str(
        bp.robot_profile.min_door_width
    )
    for mapping, doors in _room_maps(bp, layout):
        if doors:
            lengths = [s.length_m for s in bp.segments]
            # Re-anchor after every shortening; never move the hard doorway anchor.
            shortening_steps = sum(
                math.ceil(max(0, s.length_m - 0.8) / 0.05)
                for s in bp.segments
                if s.action == "straight" and s.detour_id is None
            )
            for _ in range(shortening_steps + 1):
                segments, pose = _at_first_door(bp, mapping, doors, lengths)
                try:
                    return _finish(bp, layout, mapping, doors, polys, segments, pose)
                except _PlacementError as exc:
                    error = str(exc)
                    invalid = exc.seg_ids
                adjustable = [
                    i
                    for i in invalid
                    if bp.segments[i].action == "straight"
                    and bp.segments[i].detour_id is None
                    and lengths[i] > 0.800001
                ]
                if not adjustable:
                    invalid_rooms = {bp.segments[i].room_id for i in invalid}
                    adjustable = [
                        i
                        for i, s in enumerate(bp.segments)
                        if s.room_id in invalid_rooms
                        and s.action == "straight"
                        and s.detour_id is None
                        and lengths[i] > 0.800001
                    ]
                if not adjustable:
                    break
                i = adjustable[0]
                lengths[i] = max(0.8, lengths[i] - 0.05)
        else:
            room = polys[mapping[bp.rooms[0].id]]
            xmin, ymin, xmax, ymax = room.bounds
            for scale in (1.0, 0.9, 0.8, 0.7):
                best, best_score = None, None
                lengths = [
                    (
                        max(0.8, s.length_m * scale)
                        if s.action == "straight" and s.detour_id is None
                        else s.length_m
                    )
                    for s in bp.segments
                ]
                for yaw in (0.0, 90.0, 180.0, 270.0):
                    for x in np.arange(
                        xmin + bp.robot_profile.safe_distance, xmax, 0.25
                    ):
                        for y in np.arange(
                            ymin + bp.robot_profile.safe_distance, ymax, 0.25
                        ):
                            pose = (float(x), float(y), yaw)
                            segments = _integrate(bp, mapping, lengths, pose[:2], yaw)
                            try:
                                plan = _finish(
                                    bp, layout, mapping, doors, polys, segments, pose
                                )
                            except ValueError as exc:
                                error = str(exc)
                                continue
                            lines = unary_union(
                                [
                                    LineString([s.start_xy, s.end_xy])
                                    for s in segments
                                    if s.effective_length_m
                                ]
                            )
                            score = (
                                lines.distance(room.boundary)
                                - bp.robot_profile.safe_distance,
                                sum(z.blocked_by_wall for z in plan.blocking_zones),
                            )
                            if best_score is None or score > best_score:
                                best, best_score = plan, score
                if best is not None:
                    return best
    raise ValueError("Cannot anchor blueprint: " + error)


def render_corridor_preview(layout: Layout2D, plan: AnchoredNavPlan, output_png: Path):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    from matplotlib.patches import Polygon as Patch

    fig, ax = plt.subplots(figsize=(10, 8))
    for room in layout.rooms:
        p = Polygon(room.polygon_xy)
        walls = p.boundary
        for d in layout.doorways:
            if room.id in (d.from_room, d.to_room) and d.is_open:
                walls = walls.difference(_door_line(d).buffer(0.2, cap_style=2))
        for line in getattr(walls, "geoms", [walls]):
            ax.plot(*line.xy, color="black", lw=2)
        c = p.representative_point()
        ax.text(c.x, c.y, f"{room.id}\n{room.room_type}", alpha=0.5)
    for d in layout.doorways:
        ax.plot(*_door_line(d).xy, color="white", lw=5)
        ax.plot(*_door_line(d).xy, color="cyan", lw=2)
    for poly in plan.corridor_keepout_polys:
        ax.add_patch(Patch(poly, facecolor="gold", alpha=0.3))
    for s in plan.anchored_segments:
        if s.effective_length_m:
            ax.annotate(
                "",
                xy=s.end_xy,
                xytext=s.start_xy,
                arrowprops=dict(arrowstyle="->", color="#444444", lw=1.5),
            )
            ax.text(*s.start_xy, str(s.seg_id), fontsize=8)
    for lm in plan.landmark_anchors:
        ax.scatter(*lm.position_xy, c="royalblue")
        ax.annotate(
            lm.asset_query,
            lm.position_xy,
            xytext=(5, 5),
            textcoords="offset points",
            color="royalblue",
        )
    for z in plan.blocking_zones:
        if z.polygon_xy:
            ax.add_patch(Patch(z.polygon_xy, color="darkorange", alpha=0.8))
        else:
            s = plan.anchored_segments[z.seg_id]
            ax.annotate("wall blocks", s.end_xy, color="darkorange", fontsize=8)
    for z in plan.detour_obstacles:
        ax.add_patch(Patch(z.polygon_xy, color="crimson", alpha=0.75))
        ax.annotate(
            z.asset_hint or z.pattern,
            z.position_xy,
            xytext=(4, 4),
            textcoords="offset points",
            color="crimson",
            fontsize=8,
        )
    ax.scatter(*plan.start_pose[:2], c="green", s=80, label="start", zorder=5)
    ax.scatter(
        *plan.anchored_segments[-1].end_xy,
        c="red",
        marker="x",
        s=80,
        label="end",
        zorder=6,
    )
    ax.set(
        aspect="equal",
        xlabel="World X (m)",
        ylabel="World Y (m)",
        title="Stage 1 navigation corridors (no furniture placed)",
    )
    ax.legend()
    ax.grid(alpha=0.15)
    output_png = Path(output_png)
    output_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(output_png, dpi=160, bbox_inches="tight")
    plt.close(fig)
