"""Offline geometry and adapter acceptance; no API or native agent execution."""

import json

from pathlib import Path

import pytest

from shapely.geometry import Point, Polygon, box
from shapely.ops import unary_union

from scenesmith.navigation.corridor_anchor import (
    AnchoredNavPlan,
    Doorway2D,
    Layout2D,
    Room2D,
    anchor_blueprint_to_layout,
    extract_layout_2d,
    render_corridor_preview,
)
from scenesmith.navigation.schema import NavBlueprint

ROOT = Path(__file__).resolve().parents[1]


def sample(n):
    return NavBlueprint.model_validate_json(
        (ROOT / f"outputs/nav_blueprints/sample_{n:02d}.json").read_text()
    )


def rectangle(id, kind, bounds):
    return Room2D(id, kind, list(box(*bounds).exterior.coords))


def assert_plan(bp, layout, plan, tmp_path):
    assert isinstance(plan, AnchoredNavPlan)
    assert len(plan.anchored_segments) == len(bp.segments)
    polys = {r.id: Polygon(r.polygon_xy) for r in layout.rooms}
    doors = {
        t.id: next(
            d
            for d in layout.doorways
            if {d.from_room, d.to_room}
            == {plan.room_id_map[t.from_room], plan.room_id_map[t.to_room]}
        )
        for t in bp.transitions
    }
    # Independent containment checks on emitted polygons, not the validator.
    moving = [s for s in plan.anchored_segments if s.effective_length_m]
    assert len(moving) == len(plan.corridor_keepout_polys)
    for segment, coords in zip(moving, plan.corridor_keepout_polys):
        corridor = Polygon(coords)
        if segment.action == "cross_doorway":
            allowed = unary_union(list(polys.values()))
            assert allowed.buffer(1e-8).covers(corridor)
        else:
            assert polys[segment.room_id].buffer(1e-8).covers(corridor)
    keepout = unary_union([Polygon(p) for p in plan.corridor_keepout_polys])
    for lm in plan.landmark_anchors:
        assert polys[lm.room_id].covers(Point(lm.position_xy))
        assert not keepout.intersects(Point(lm.position_xy))
    for a, b in zip(plan.anchored_segments, plan.anchored_segments[1:]):
        assert a.end_xy == pytest.approx(b.start_xy)
    for z in plan.blocking_zones:
        if not z.blocked_by_wall:
            assert not keepout.intersects(Polygon(z.polygon_xy))
    image = tmp_path / "preview.png"
    render_corridor_preview(layout, plan, image)
    assert image.read_bytes().startswith(b"\x89PNG")
    assert AnchoredNavPlan.model_validate_json(plan.model_dump_json()) == plan


@pytest.mark.parametrize("number", [1, 4])
def test_rectangle_samples(number, tmp_path):
    bp = sample(number)
    layout = Layout2D([rectangle("actual", bp.rooms[0].room_type, (0, 0, 7, 6))])
    assert_plan(bp, layout, anchor_blueprint_to_layout(bp, layout), tmp_path)


def test_l_shape(tmp_path):
    bp = sample(1)
    layout = Layout2D(
        [
            Room2D(
                "L",
                bp.rooms[0].room_type,
                [(0, 0), (7, 0), (7, 3), (3, 3), (3, 7), (0, 7)],
            )
        ]
    )
    assert_plan(bp, layout, anchor_blueprint_to_layout(bp, layout), tmp_path)


def two_rooms(bp, width=1.3):
    return Layout2D(
        [
            rectangle("entry", bp.rooms[0].room_type, (-5, -3, 0, 3)),
            rectangle("living", bp.rooms[1].room_type, (0, -3, 6, 5)),
        ],
        [Doorway2D("door", "entry", "living", (0, 0), (1, 0), width)],
    )


def test_cross_doorway_sample(tmp_path):
    bp = sample(2)
    layout = two_rooms(bp)
    plan = anchor_blueprint_to_layout(bp, layout)
    cross = next(s for s in plan.anchored_segments if s.action == "cross_doorway")
    assert cross.start_xy == pytest.approx((-0.6, 0))
    assert cross.end_xy == pytest.approx((0.6, 0))
    assert_plan(bp, layout, plan, tmp_path)


def test_reverse_normal(tmp_path):
    bp = sample(2)
    layout = two_rooms(bp)
    layout.doorways[0] = Doorway2D("door", "living", "entry", (0, 0), (-1, 0), 1.3)
    assert_plan(bp, layout, anchor_blueprint_to_layout(bp, layout), tmp_path)


@pytest.mark.parametrize("width,is_open", [(1.1, True), (1.3, False)])
def test_reject_narrow_or_closed(width, is_open):
    bp = sample(2)
    layout = two_rooms(bp, width)
    layout.doorways[0].is_open = is_open
    with pytest.raises(ValueError, match="doorway"):
        anchor_blueprint_to_layout(bp, layout)


def test_shorten_mult_room_straight(tmp_path):
    bp = sample(2)
    bp.segments[0].length_m = 5
    layout = two_rooms(bp)
    plan = anchor_blueprint_to_layout(bp, layout)
    assert 0.8 <= plan.anchored_segments[0].effective_length_m < 5
    assert_plan(bp, layout, plan, tmp_path)


def test_native_extractor_left_edge_and_global_coords(tmp_path):
    data = {
        "rooms": [{"id": "a", "type": "entryway"}, {"id": "b", "type": "living_room"}],
        "placed_rooms": [
            {
                "room_id": "a",
                "position": [10, 20],
                "width": 4,
                "depth": 5,
                "walls": [
                    {
                        "start_point": [14, 20],
                        "end_point": [14, 25],
                        "direction": "east",
                        "faces_rooms": ["b"],
                        "openings": [
                            {
                                "opening_id": "d",
                                "opening_type": "door",
                                "position_along_wall": 1,
                                "width": 1.3,
                            }
                        ],
                    }
                ],
            },
            {"room_id": "b", "position": [14, 20], "width": 5, "depth": 5, "walls": []},
        ],
    }
    file = tmp_path / "house_layout.json"
    file.write_text(json.dumps(data))
    layout = extract_layout_2d(file)
    assert layout.doorways[0].center_xy == pytest.approx((14, 21.65))
    assert layout.doorways[0].normal_xy == (1, 0)
    assert layout.doorways[0].is_open
    assert Polygon(layout.rooms[0].polygon_xy).bounds == (10, 20, 14, 25)


def test_runner_retries_once_and_keeps_blueprint(monkeypatch, tmp_path):
    from scenesmith.navigation import stage1_runner as runner

    bp = sample(1)
    calls = []

    def fake(bp, prompt, out):
        calls.append(prompt)
        return "unused"

    monkeypatch.setattr(runner, "generate_layout", fake)
    monkeypatch.setattr(
        runner,
        "extract_layout_2d",
        lambda _: Layout2D([rectangle("actual", bp.rooms[0].room_type, (0, 0, 7, 6))]),
    )
    real = runner.anchor_blueprint_to_layout
    count = 0

    def anchor(b, l):
        nonlocal count
        count += 1
        if count == 1:
            raise ValueError("Need larger room")
        return real(b, l)

    monkeypatch.setattr(runner, "anchor_blueprint_to_layout", anchor)
    runner.run(bp, tmp_path)
    assert len(calls) == 2
    assert calls[0] == runner.build_layout_prompt(bp)
    assert "Need larger room" in calls[1]
    assert (tmp_path / "anchored_plan.json").exists()


def test_single_room_scaling(tmp_path):
    bp = sample(1)
    layout = Layout2D([rectangle("small", bp.rooms[0].room_type, (0, 0, 3.3, 3.3))])
    plan = anchor_blueprint_to_layout(bp, layout)
    assert plan.anchored_segments[0].effective_length_m < bp.segments[0].length_m
    assert all(
        s.effective_length_m >= 0.8
        for s in plan.anchored_segments
        if s.action == "straight"
    )
    assert_plan(bp, layout, plan, tmp_path)


def test_side_target_and_wall_blocking(tmp_path):
    bp = sample(1)
    bp.landmarks[0].relation = "left_of_seg"
    bp.segments[-1].end_blocking = "none"
    layout = Layout2D([rectangle("side", bp.rooms[0].room_type, (0, 0, 5, 5))])
    plan = anchor_blueprint_to_layout(bp, layout)
    assert_plan(bp, layout, plan, tmp_path)
    # Exact contract check of the real-wall branch, independent of score choice.
    from scenesmith.navigation.corridor_anchor import _finish, _integrate

    mapping = {bp.rooms[0].id: "side"}
    bp.landmarks[0].relation = "right_of_seg"
    lengths = [s.length_m for s in bp.segments]
    segments = _integrate(bp, mapping, lengths, (1.7, 3), 0)
    fixed = _finish(
        bp, layout, mapping, {}, {"side": box(0, 0, 5, 5)}, segments, (1.7, 3, 0)
    )
    assert fixed.blocking_zones[0].blocked_by_wall
    assert fixed.blocking_zones[0].position_xy is None


def test_native_open_connection_deduplicated():
    rooms = [{"id": "a", "type": "entryway"}, {"id": "b", "type": "living_room"}]

    def placed(id, x, direction, suffix):
        return {
            "room_id": id,
            "position": [x, 0],
            "width": 4,
            "depth": 4,
            "walls": [
                {
                    "start_point": [4, 0],
                    "end_point": [4, 4],
                    "direction": direction,
                    "faces_rooms": ["b" if id == "a" else "a"],
                    "openings": [
                        {
                            "opening_id": "open_a_b" + suffix,
                            "opening_type": "open",
                            "position_along_wall": 0,
                            "width": 4,
                        }
                    ],
                }
            ],
        }

    data = {
        "rooms": rooms,
        "placed_rooms": [placed("a", 0, "east", ""), placed("b", 4, "west", "_b")],
    }
    assert len(extract_layout_2d(data).doorways) == 1


def test_runner_does_not_retry_api_failure(monkeypatch, tmp_path):
    from scenesmith.navigation import stage1_runner as runner

    def fail(*args):
        raise RuntimeError("API unavailable")

    monkeypatch.setattr(runner, "generate_layout", fail)
    with pytest.raises(RuntimeError, match="API unavailable"):
        runner.run(sample(1), tmp_path)


def test_runner_stops_after_two_layouts(monkeypatch, tmp_path):
    from scenesmith.navigation import stage1_runner as runner

    calls = []
    monkeypatch.setattr(
        runner, "generate_layout", lambda *args: calls.append(args) or "unused"
    )

    def missing(*args):
        raise ValueError("Missing doorway")

    monkeypatch.setattr(runner, "extract_layout_2d", missing)
    with pytest.raises(ValueError, match="Missing doorway"):
        runner.run(sample(2), tmp_path)
    assert len(calls) == 2


def test_entryway_native_hallway_alias(tmp_path):
    bp = sample(2)
    layout = two_rooms(bp)
    layout.rooms[0].room_type = "hallway"
    plan = anchor_blueprint_to_layout(bp, layout)
    assert plan.room_id_map[bp.rooms[0].id] == "entry"
    assert_plan(bp, layout, plan, tmp_path)


def test_shorten_to_leave_forward_landmark_space(tmp_path):
    bp = sample(2)
    layout = two_rooms(bp)
    layout.rooms[1] = rectangle("living", bp.rooms[1].room_type, (0, -3, 6, 2.9))
    plan = anchor_blueprint_to_layout(bp, layout)
    assert plan.anchored_segments[-1].effective_length_m < bp.segments[-1].length_m
    assert_plan(bp, layout, plan, tmp_path)


def test_exterior_opening_is_not_a_real_blocking_wall():
    data = {
        "rooms": [{"id": "a", "type": "hallway"}],
        "placed_rooms": [
            {
                "room_id": "a",
                "position": [0, 0],
                "width": 4,
                "depth": 4,
                "walls": [
                    {
                        "start_point": [4, 0],
                        "end_point": [4, 4],
                        "direction": "east",
                        "faces_rooms": [],
                        "openings": [
                            {
                                "opening_id": "exit",
                                "opening_type": "door",
                                "position_along_wall": 1,
                                "width": 1.3,
                            }
                        ],
                    }
                ],
            }
        ],
    }
    layout = extract_layout_2d(data)
    assert layout.doorways[0].to_room is None
    assert layout.doorways[0].center_xy == pytest.approx((4, 1.65))


@pytest.mark.parametrize("requested_offset,room_top", [(0.8, 2.9), (1.5, 2.0)])
def test_compact_cross_room_landmark_clearance(requested_offset, room_top, tmp_path):
    bp = sample(2)
    bp.landmarks[0].dist_m = requested_offset
    layout = two_rooms(bp)
    layout.rooms[1] = rectangle("living", bp.rooms[1].room_type, (0, -3, 6, room_top))
    plan = anchor_blueprint_to_layout(bp, layout)
    landmark = plan.landmark_anchors[0]
    point = Point(landmark.position_xy)
    room = Polygon(layout.rooms[1].polygon_xy)
    keepout = unary_union([Polygon(p) for p in plan.corridor_keepout_polys])
    segment = plan.anchored_segments[landmark.anchor_seg_id]
    offset = point.distance(Point(segment.end_xy))
    assert room.boundary.distance(point) >= 0.35 - 1e-8
    assert keepout.distance(point) >= 0.25
    assert keepout.distance(point) >= 0.30 - 1e-8
    assert offset >= bp.robot_profile.safe_distance + 0.30 - 1e-8
    assert segment.effective_length_m >= 0.8
    if requested_offset == 1.5:
        assert segment.effective_length_m == pytest.approx(0.8)
        assert offset < requested_offset  # Only fall back at the minimum length.
    else:
        assert offset == pytest.approx(requested_offset)
    assert_plan(bp, layout, plan, tmp_path)


def test_preferred_offset_retained_by_cross_room_shortening():
    bp = sample(2)
    bp.landmarks[0].dist_m = 1.5
    layout = two_rooms(bp)
    layout.rooms[1] = rectangle("living", bp.rooms[1].room_type, (0, -3, 6, 3.0))
    plan = anchor_blueprint_to_layout(bp, layout)
    segment = plan.anchored_segments[-1]
    point = Point(plan.landmark_anchors[0].position_xy)
    assert segment.effective_length_m > 0.8
    assert point.distance(Point(segment.end_xy)) == pytest.approx(1.5)
    assert 3.0 - segment.end_xy[1] >= 1.5 + 0.35 - 1e-8


def test_reject_insufficient_minimum_landmark_reserve():
    bp = sample(2)
    layout = two_rooms(bp)
    layout.rooms[1] = rectangle("living", bp.rooms[1].room_type, (0, -3, 6, 1.9))
    with pytest.raises(ValueError, match="Landmark"):
        anchor_blueprint_to_layout(bp, layout)


def test_layout_prompt_requires_exact_room_inventory():
    from scenesmith.navigation.stage1_runner import build_layout_prompt

    bp = sample(2)
    prompt = build_layout_prompt(bp)
    assert prompt.startswith(bp.layout_prompt_en)
    assert f"exactly {len(bp.rooms)} rooms" in prompt
    for room in bp.rooms:
        assert f'"id": "{room.id}"' in prompt
        assert f'"room_type": "{room.room_type}"' in prompt
    assert "Do not add, omit, merge or split rooms" in prompt


@pytest.mark.parametrize(
    "types",
    [
        ["entryway", "living room", "kitchen"],  # Extra room.
        ["entryway"],  # Missing room.
        ["entryway", "bedroom"],  # Same count, wrong type.
        ["living room", "living room"],  # Wrong multiplicities.
    ],
)
def test_inventory_rejects_extra_missing_or_wrong_types(types):
    from scenesmith.navigation.stage1_runner import validate_room_inventory

    layout = Layout2D(
        [
            rectangle(str(i), kind, (i * 8, 0, i * 8 + 7, 7))
            for i, kind in enumerate(types)
        ]
    )
    with pytest.raises(ValueError, match="Room inventory mismatch"):
        validate_room_inventory(sample(2), layout)


def test_inventory_preserves_aliases_and_repeated_room_counts():
    from scenesmith.navigation.stage1_runner import validate_room_inventory

    bp = sample(2)
    layout = Layout2D(
        [
            rectangle("a", "corridor", (0, 0, 7, 7)),
            rectangle("b", "LIVING_ROOM", (7, 0, 14, 7)),
        ]
    )
    validate_room_inventory(bp, layout)
    # A repeated type must occur the corresponding number of times.
    bp = bp.model_copy(update={"rooms": [bp.rooms[1], bp.rooms[1]]})
    with pytest.raises(ValueError, match="Room inventory mismatch"):
        validate_room_inventory(bp, layout)
    layout.rooms[0].room_type = "livingroom"
    validate_room_inventory(bp, layout)


def test_runner_retries_inventory_before_anchoring(monkeypatch, tmp_path):
    from scenesmith.navigation import stage1_runner as runner

    bp = sample(1)
    valid = Layout2D([rectangle("actual", bp.rooms[0].room_type, (0, 0, 7, 6))])
    invalid = Layout2D(valid.rooms + [rectangle("extra", "kitchen", (7, 0, 14, 6))])
    layouts = iter([invalid, valid])
    prompts = []
    monkeypatch.setattr(
        runner,
        "generate_layout",
        lambda b, prompt, out: prompts.append(prompt) or "unused",
    )
    monkeypatch.setattr(runner, "extract_layout_2d", lambda _: next(layouts))
    original = runner.anchor_blueprint_to_layout
    anchored = []

    def anchor(b, layout):
        anchored.append(layout)
        return original(b, layout)

    monkeypatch.setattr(runner, "anchor_blueprint_to_layout", anchor)
    runner.run(bp, tmp_path)
    assert anchored == [valid]
    assert len(prompts) == 2
    assert (
        "Required room inventory" in prompts[0]
        and "Required room inventory" in prompts[1]
    )
    assert "Room inventory mismatch" in prompts[1]
    assert "at least" not in prompts[1]  # Don't enlarge rooms to fix a count mismatch.
    summary = json.loads((tmp_path / "run_summary.json").read_text())
    assert "Room inventory mismatch" in summary[0]["error"]
    assert (tmp_path / "anchored_plan.json").is_file()


def test_runner_rejects_persistent_inventory_mismatch(monkeypatch, tmp_path):
    from scenesmith.navigation import stage1_runner as runner

    bp = sample(1)
    invalid = Layout2D(
        [
            rectangle("actual", bp.rooms[0].room_type, (0, 0, 7, 6)),
            rectangle("extra", "kitchen", (7, 0, 14, 6)),
        ]
    )
    calls = []
    monkeypatch.setattr(
        runner, "generate_layout", lambda *a: calls.append(a) or "unused"
    )
    monkeypatch.setattr(runner, "extract_layout_2d", lambda _: invalid)
    monkeypatch.setattr(
        runner,
        "anchor_blueprint_to_layout",
        lambda *a: pytest.fail("Invalid inventory reached anchoring"),
    )
    with pytest.raises(ValueError, match="Room inventory mismatch"):
        runner.run(bp, tmp_path)
    assert len(calls) == 2
    assert not (tmp_path / "anchored_plan.json").exists()


def test_landmark_yaw_aligns_plus_y_front_with_approach_vector():
    bp = sample(1)
    layout = Layout2D([rectangle("actual", bp.rooms[0].room_type, (0, 0, 7, 6))])
    plan = anchor_blueprint_to_layout(bp, layout)
    for lm in plan.landmark_anchors:
        seg = plan.anchored_segments[lm.anchor_seg_id]
        # Landmark sits ahead of segment end along seg.yaw_deg; local +Y faces back (-seg.yaw_deg).
        expected_facing = (seg.yaw_deg + 180.0) % 360.0
        actual_front_dir = (lm.yaw_deg + 90.0) % 360.0
        assert actual_front_dir == pytest.approx(expected_facing)


def test_scene5_like_north_wall_desk_places_width_parallel_to_wall():
    from scenesmith.navigation.corridor_anchor import AnchoredSegment, _finish

    bp = sample(1)
    seg_orig = bp.segments[0].model_copy(
        update=dict(seg_id=0, action="straight", length_m=1.55)
    )
    bp = bp.model_copy(
        update=dict(
            segments=[seg_orig],
            landmarks=[
                bp.landmarks[0].model_copy(
                    update=dict(
                        id="desk_0",
                        asset_query="desk",
                        relation="ahead_of_end",
                        dist_m=0.8,
                        anchor_seg_id=0,
                    )
                )
            ],
        )
    )
    layout = Layout2D(
        [rectangle("study", bp.rooms[0].room_type, (3.85, 0.0, 7.35, 4.2))]
    )
    anchored = AnchoredSegment(
        seg_id=0,
        room_id="study",
        action="straight",
        start_xy=(5.7, 1.468),
        end_xy=(5.7, 3.018),
        yaw_deg=90.0,
        effective_length_m=1.55,
    )
    plan = _finish(
        bp,
        layout,
        {bp.rooms[0].id: "study"},
        {},
        {"study": box(3.85, 0.0, 7.35, 4.2)},
        [anchored],
        (5.7, 1.468, 90.0),
    )
    desk = plan.landmark_anchors[0]
    assert desk.yaw_deg == pytest.approx(180.0)


def test_anchor_detour_jog_chicane_and_corner_pockets_clear_corridor(tmp_path):
    from scenesmith.navigation.planner import NavigationPlanner
    from scenesmith.navigation.schema import NavBlueprint, PlannerPlan, RobotProfile

    raw = {
        "rooms": [{"id": "room_0", "room_type": "living room", "style": "modern"}],
        "transitions": [],
        "segments": [
            {
                "seg_id": 0,
                "room_id": "room_0",
                "action": "straight",
                "length_m": 3.8,
                "turn_angle_deg": 0.0,
                "end_blocking": "wall_or_furniture_ahead",
            },
            {
                "seg_id": 1,
                "room_id": "room_0",
                "action": "turn_left",
                "length_m": 0.0,
                "turn_angle_deg": 90.0,
                "end_blocking": "none",
            },
            {
                "seg_id": 2,
                "room_id": "room_0",
                "action": "straight",
                "length_m": 3.0,
                "turn_angle_deg": 0.0,
                "end_blocking": "landmark_ahead",
            },
        ],
        "landmarks": [
            {
                "id": "target_0",
                "room_id": "room_0",
                "role": "target",
                "name_zh": "花盆",
                "asset_query": "potted plant",
                "anchor_seg_id": 2,
                "relation": "ahead_of_end",
                "dist_m": 0.8,
            }
        ],
        "distractor_blacklist": ["potted plant"],
        "layout_prompt_en": "A large living room.",
        "detour_obstacles": [
            {
                "id": "d_chicane",
                "room_id": "room_0",
                "anchor_seg_id": 0,
                "pattern": "chicane",
                "side": "right",
                "asset_hint": "coffee table",
            },
            {
                "id": "d_corner",
                "room_id": "room_0",
                "anchor_seg_id": 1,
                "pattern": "corner",
                "side": "left",
                "asset_hint": "side table",
            },
            {
                "id": "d_jog",
                "room_id": "room_0",
                "anchor_seg_id": 2,
                "pattern": "jog",
                "side": "left",
                "asset_hint": "ottoman",
            },
        ],
    }
    expanded = NavigationPlanner._expand_detour_obstacles(
        PlannerPlan.model_validate(raw), "high"
    )
    bp = NavBlueprint.model_validate(
        {
            **expanded.model_dump(),
            "instruction": "直走左转到花盆前",
            "robot_profile": RobotProfile().model_dump(),
            "obstacle_level": "high",
        }
    )
    layout = Layout2D([rectangle("living", "living room", (0, 0, 9, 8))])
    plan = anchor_blueprint_to_layout(bp, layout)
    assert len(plan.detour_obstacles) == 3
    room = Polygon(layout.rooms[0].polygon_xy)
    keepout = unary_union([Polygon(p) for p in plan.corridor_keepout_polys])
    for z in plan.detour_obstacles:
        poly = Polygon(z.polygon_xy)
        assert room.buffer(1e-8).covers(poly)
        assert not keepout.intersects(poly)
    assert_plan(bp, layout, plan, tmp_path)


def test_stage1_room_size_hints_stay_compact_per_room():
    from scenesmith.navigation.stage1_runner import _room_size_hints

    bp = sample(2)
    hint = _room_size_hints(bp)
    assert "both dimensions" not in hint
    for room in bp.rooms:
        assert room.id in hint
    assert "entryway (entryway): ~3.5m x 3.0m" in hint
    assert "living_room (living room): ~5.0m x 3.7m" in hint
