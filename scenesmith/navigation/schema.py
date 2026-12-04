"""Stage 0 contracts: an LLM plan and its robot-specific navigation blueprint."""

import math

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class RobotProfile(_Model):
    """Meters; safety distance is from the center, not extra body clearance.

    robot_height is the upper limit of the future 2D obstacle slice; objects
    entirely above the robot body are ignored by that NavDP abstraction.
    """

    agent_radius: float = Field(default=0.25, gt=0)
    safe_distance: float = Field(default=0.35, gt=0)
    min_door_width: float = Field(default=0.90, gt=0)
    robot_height: float = Field(default=0.60, gt=0)
    z_min: float = Field(default=0.03, ge=0)

    @model_validator(mode="after")
    def validate_geometry(self):
        if self.min_door_width < 2 * self.safe_distance:
            raise ValueError("min_door_width must be >= 2 * safe_distance")
        if self.z_min >= self.robot_height:
            raise ValueError("z_min must be < robot_height")
        return self


class RoomSpec(_Model):
    id: str = Field(min_length=1)
    room_type: str = Field(min_length=1)
    style: str = Field(min_length=1)


class TransitionSpec(_Model):
    id: str = Field(min_length=1)
    from_room: str
    to_room: str
    width_m: float = Field(default=0.90, gt=0)


TURN_ACTIONS = {"turn_left", "turn_right", "turn_around"}
ObstacleLevel = Literal["none", "low", "high"]


class PathSegment(_Model):
    seg_id: int = Field(ge=0)
    room_id: str
    action: Literal[
        "straight", "turn_left", "turn_right", "turn_around", "cross_doorway"
    ]
    length_m: float = 0.0
    turn_angle_deg: float = 0.0
    transition_id: Optional[str] = None
    end_blocking: Literal["none", "wall_or_furniture_ahead", "landmark_ahead"] = "none"
    detour_id: Optional[str] = None

    @model_validator(mode="after")
    def validate_action(self):
        if self.action == "straight":
            if self.length_m < 0.8 or self.turn_angle_deg != 0:
                raise ValueError(
                    "straight requires length_m >= 0.8 and turn_angle_deg == 0"
                )
        elif self.action == "cross_doorway":
            if (
                not self.transition_id
                or self.length_m < 0.6
                or self.turn_angle_deg != 0
            ):
                raise ValueError(
                    "cross_doorway requires transition_id, length_m >= 0.6 and zero turn"
                )
        else:
            if self.length_m != 0:
                raise ValueError("turn actions require length_m == 0")
            angle = self.turn_angle_deg
            valid = (
                self.action == "turn_left"
                and 45 <= angle <= 135
                or self.action == "turn_right"
                and -135 <= angle <= -45
                or self.action == "turn_around"
                and abs(angle) == 180
            )
            if not valid:
                raise ValueError(f"Invalid turn_angle_deg for {self.action}")
        if self.action != "cross_doorway" and self.transition_id is not None:
            raise ValueError("Only cross_doorway may reference a transition_id")
        return self


class LandmarkSpec(_Model):
    id: str = Field(min_length=1)
    room_id: str
    role: Literal["target", "waypoint_cue"]
    name_zh: str = Field(min_length=1)
    asset_query: str = Field(min_length=1)
    placement_level: Literal["floor", "surface"] = "floor"
    support_asset_query: Optional[str] = None
    anchor_seg_id: int = Field(ge=0)
    relation: Literal["ahead_of_end", "left_of_seg", "right_of_seg"] = "ahead_of_end"
    dist_m: float = Field(default=0.75, ge=0.4, le=2.0)

    @model_validator(mode="after")
    def validate_support(self):
        if self.placement_level == "surface" and not (
            self.support_asset_query and self.support_asset_query.strip()
        ):
            raise ValueError("surface landmark requires support_asset_query")
        return self


def _cross(a, b, c):
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _noncollinear_intersection(a, b, c, d):
    """Inclusive intersections (including T touches), excluding collinear overlap."""
    eps = 1e-8
    abc, abd = _cross(a, b, c), _cross(a, b, d)
    cda, cdb = _cross(c, d, a), _cross(c, d, b)
    if abs(abc) <= eps and abs(abd) <= eps:
        return False  # Reverse traversal along an existing line is permitted.
    if any(
        max(min(a[k], b[k]), min(c[k], d[k]))
        > min(max(a[k], b[k]), max(c[k], d[k])) + eps
        for k in (0, 1)
    ):
        return False

    def opposite_or_touch(x, y):
        return abs(x) <= eps or abs(y) <= eps or (x < 0) != (y < 0)

    return opposite_or_touch(abc, abd) and opposite_or_touch(cda, cdb)


def _validate_path_intersections(segments):
    x = y = yaw = 0.0
    translations = []
    poses = {}
    for segment in segments:
        if segment.action in TURN_ACTIONS:
            yaw += math.radians(segment.turn_angle_deg)
            poses[segment.seg_id] = ((x, y), yaw)
            continue
        end = (
            x + segment.length_m * math.cos(yaw),
            y + segment.length_m * math.sin(yaw),
        )
        # Adjacent translation segments share a legitimate path joint.
        for start_old, end_old, old_id in translations[:-1]:
            if _noncollinear_intersection(start_old, end_old, (x, y), end):
                # A U-turn may retrace an earlier segment and then turn off it.
                # Its departure point necessarily touches that earlier segment;
                # this is an existing path joint, not a new T-shaped arrival.
                previous_start, previous_end, _ = translations[-1]
                on_old = all(
                    min(start_old[k], end_old[k]) - 1e-8
                    <= (x, y)[k]
                    <= max(start_old[k], end_old[k]) + 1e-8
                    for k in (0, 1)
                )
                reverse = (
                    sum(
                        (end_old[k] - start_old[k])
                        * (previous_end[k] - previous_start[k])
                        for k in (0, 1)
                    )
                    < 0
                )
                retraced_departure = (
                    on_old
                    and reverse
                    and abs(_cross(start_old, end_old, previous_start)) <= 1e-8
                    and abs(_cross(start_old, end_old, previous_end)) <= 1e-8
                )
                if retraced_departure:
                    continue
                raise ValueError(
                    f"Non-collinear path self-intersection: segments {old_id} and {segment.seg_id}"
                )
        translations.append(((x, y), end, segment.seg_id))
        x, y = end
        poses[segment.seg_id] = (end, yaw)
    return translations, poses


def _point_segment_distance(point, start, end):
    dx, dy = end[0] - start[0], end[1] - start[1]
    norm = dx * dx + dy * dy
    if norm == 0:
        return math.dist(point, start)
    t = max(
        0.0, min(1.0, ((point[0] - start[0]) * dx + (point[1] - start[1]) * dy) / norm)
    )
    return math.dist(point, (start[0] + t * dx, start[1] + t * dy))


def _segment_distance(a, b, c, d):
    if _noncollinear_intersection(a, b, c, d):
        return 0.0
    # Endpoint distances also detect collinear overlaps, unlike the path crossing check.
    return min(
        _point_segment_distance(a, c, d),
        _point_segment_distance(b, c, d),
        _point_segment_distance(c, a, b),
        _point_segment_distance(d, a, b),
    )


def _blocker_conflict_ids(translations, poses):
    """Find forward blocker probes occupied by any other planned translation."""
    conflicts = set()
    for seg_id, (end, yaw) in poses.items():
        a, b = [
            (end[0] + distance * math.cos(yaw), end[1] + distance * math.sin(yaw))
            for distance in (0.45, 1.00)
        ]
        for start_other, end_other, other_id in translations:
            if other_id == seg_id:
                continue
            distance = _segment_distance(a, b, start_other, end_other)
            if distance < 0.25:
                conflicts.add(seg_id)
                break
    return conflicts


class DetourObstacleSpec(_Model):
    id: str = Field(min_length=1)
    room_id: str
    anchor_seg_id: int = Field(ge=0)
    pattern: Literal["jog", "chicane", "corner"] = "jog"
    side: Literal["left", "right"] = "left"
    asset_hint: Optional[str] = None


class PlannerPlan(_Model):
    rooms: list[RoomSpec] = Field(min_length=1)
    transitions: list[TransitionSpec]
    segments: list[PathSegment] = Field(min_length=1)
    landmarks: list[LandmarkSpec]
    distractor_blacklist: list[str]
    layout_prompt_en: str = Field(min_length=1)
    detour_obstacles: list[DetourObstacleSpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_topology(self):
        for label, items in (
            ("room", self.rooms),
            ("transition", self.transitions),
            ("landmark", self.landmarks),
            ("detour_obstacle", self.detour_obstacles),
        ):
            ids = [item.id for item in items]
            if len(ids) != len(set(ids)):
                raise ValueError(f"Duplicate {label} id")
        rooms = {room.id for room in self.rooms}
        transitions = {door.id: door for door in self.transitions}
        for door in self.transitions:
            if (
                door.from_room not in rooms
                or door.to_room not in rooms
                or door.from_room == door.to_room
            ):
                raise ValueError(f"Invalid transition room references: {door.id}")
        if [s.seg_id for s in self.segments] != list(range(len(self.segments))):
            raise ValueError("seg_id must be consecutive starting at 0")
        if self.segments[0].room_id != self.rooms[0].id:
            raise ValueError("First segment must start in rooms[0]")
        if (
            self.segments[0].action == "cross_doorway"
            or self.segments[-1].action == "cross_doorway"
        ):
            raise ValueError("First and last segments cannot be cross_doorway")
        consecutive_turns = 0
        for i, segment in enumerate(self.segments):
            if (
                i + 1 < len(self.segments)
                and self.segments[i + 1].action == "cross_doorway"
                and segment.end_blocking != "none"
            ):
                raise ValueError(
                    f"Segment {i} before cross_doorway must set end_blocking=none"
                )
            if segment.room_id not in rooms:
                raise ValueError(f"Unknown room_id for segment {i}")
            if segment.action in TURN_ACTIONS:
                consecutive_turns += 1
                if consecutive_turns > 2:
                    raise ValueError(
                        "At most two consecutive turn segments are allowed"
                    )
                if consecutive_turns == 2:
                    net = (
                        self.segments[i - 1].turn_angle_deg
                        + segment.turn_angle_deg
                        + 180
                    ) % 360 - 180
                    if abs(net) < 45:
                        raise ValueError(
                            "Consecutive turns must have a net angle of at least 45 degrees"
                        )
            else:
                consecutive_turns = 0
            if segment.action == "cross_doorway":
                door = transitions.get(segment.transition_id)
                previous = self.segments[i - 1]
                if (
                    door is None
                    or previous.room_id == segment.room_id
                    or {previous.room_id, segment.room_id}
                    != {door.from_room, door.to_room}
                ):
                    raise ValueError(
                        f"cross_doorway room pair does not match transition at segment {i}"
                    )
            elif i and segment.room_id != self.segments[i - 1].room_id:
                raise ValueError(f"Room change without cross_doorway at segment {i}")
        if len(rooms) > 1 and not any(
            s.action == "cross_doorway" for s in self.segments
        ):
            raise ValueError("Multiple rooms require at least one cross_doorway")
        if not any(item.role == "target" for item in self.landmarks):
            raise ValueError("At least one target landmark is required")
        for item in self.landmarks:
            if item.anchor_seg_id >= len(self.segments):
                raise ValueError(f"Unknown landmark anchor_seg_id: {item.id}")
            anchor = self.segments[item.anchor_seg_id]
            if anchor.action != "straight" or anchor.room_id != item.room_id:
                raise ValueError(
                    f"Landmark must anchor to a straight segment in the same room: {item.id}"
                )
        for segment in self.segments:
            anchored = [
                item for item in self.landmarks if item.anchor_seg_id == segment.seg_id
            ]
            if segment.end_blocking == "landmark_ahead":
                if not any(item.relation == "ahead_of_end" for item in anchored):
                    raise ValueError(
                        f"Segment {segment.seg_id}: landmark_ahead requires an ahead_of_end landmark"
                    )
                if any(
                    item.role == "target"
                    and item.relation in {"left_of_seg", "right_of_seg"}
                    for item in anchored
                ):
                    raise ValueError(
                        f"Segment {segment.seg_id}: side target cannot use landmark_ahead"
                    )
        for item in self.detour_obstacles:
            if item.anchor_seg_id >= len(self.segments):
                raise ValueError(f"Unknown detour anchor_seg_id: {item.id}")
            anchor = self.segments[item.anchor_seg_id]
            if anchor.room_id != item.room_id:
                raise ValueError(
                    f"Detour obstacle must anchor in the same room: {item.id}"
                )
            if item.pattern in {"jog", "chicane"} and anchor.action != "straight":
                raise ValueError(
                    f"Detour pattern '{item.pattern}' must anchor to a straight segment: {item.id}"
                )
            if item.pattern == "corner" and anchor.action not in {
                "turn_left",
                "turn_right",
            }:
                raise ValueError(
                    f"Detour pattern 'corner' must anchor to turn_left or turn_right: {item.id}"
                )
        translations, poses = _validate_path_intersections(self.segments)
        conflicts = _blocker_conflict_ids(translations, poses)
        for segment in self.segments:
            if (
                segment.end_blocking == "wall_or_furniture_ahead"
                and segment.seg_id in conflicts
            ):
                raise ValueError(
                    f"Segment {segment.seg_id}: 折返中途前方为已走路径，end_blocking 必须设为 none"
                )
        return self


class NavBlueprint(PlannerPlan):
    instruction: str = Field(min_length=1)
    robot_profile: RobotProfile
    obstacle_level: ObstacleLevel = "none"

    @model_validator(mode="after")
    def validate_door_clearance(self):
        self.distractor_blacklist = list(
            dict.fromkeys(
                value.strip().lower()
                for value in [
                    *self.distractor_blacklist,
                    *(item.asset_query for item in self.landmarks),
                ]
                if value.strip()
            )
        )
        for door in self.transitions:
            if door.width_m < self.robot_profile.min_door_width:
                raise ValueError(
                    f"Transition {door.id} width_m is below robot_profile.min_door_width"
                )
        return self
