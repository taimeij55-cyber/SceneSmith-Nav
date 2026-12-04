"""Offline Stage 0 acceptance tests: no API, simulator, rendering or sampling."""

import copy
import json

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from pydantic import ValidationError

from scenesmith.navigation import (
    NavBlueprint,
    NavigationPlanner,
    PlannerPlan,
    RobotProfile,
)
from scenesmith.navigation.planner import SAMPLE_INSTRUCTIONS, main


def seg(action="straight", room="room_0", length=2, angle=0, door=None):
    data = dict(room_id=room, action=action, length_m=length, turn_angle_deg=angle)
    if door:
        data["transition_id"] = door
    return data


def turn(action="turn_right", angle=-90, room="room_0"):
    return seg(action, room, 0, angle)


def make_plan(kind="single"):
    rooms = [dict(id="room_0", room_type="living room", style="modern")]
    doors = []
    segments = [seg(length=4), turn(), seg()]
    if kind in ("cross", "roundtrip"):
        rooms.append(dict(id="room_1", room_type="bedroom", style="modern"))
        doors = [dict(id="door_0_1", from_room="room_0", to_room="room_1", width_m=1.2)]
        segments = [
            seg(),
            seg("cross_doorway", "room_1", 0.8, door="door_0_1"),
            seg(room="room_1"),
            turn("turn_left", 90, "room_1"),
            seg(room="room_1"),
        ]
        if kind == "roundtrip":
            segments = [
                seg(),
                seg("cross_doorway", "room_1", 0.8, door="door_0_1"),
                seg(room="room_1"),
                turn("turn_around", 180, "room_1"),
                seg(room="room_1"),
                seg("cross_doorway", "room_0", 0.8, door="door_0_1"),
                seg(),
            ]
    if kind == "uturn":
        segments = [
            seg(length=4),
            turn("turn_around", 180),
            seg(length=1.5),
            turn(),
            seg(),
        ]
    if kind == "two_turns":
        segments = [seg(length=4), turn(), turn(), seg(length=1.5)]
    for i, item in enumerate(segments):
        item["seg_id"] = i
    for i, item in enumerate(segments):
        if item["action"] in {"turn_left", "turn_right", "turn_around"}:
            previous = i - 1
            while previous >= 0 and segments[previous]["action"] in {
                "turn_left",
                "turn_right",
                "turn_around",
            }:
                previous -= 1
            if previous >= 0 and segments[previous]["action"] == "straight":
                segments[previous]["end_blocking"] = "wall_or_furniture_ahead"
    if kind == "uturn":
        segments[2]["end_blocking"] = "none"  # Midway along the outbound path.
    segments[-1]["end_blocking"] = "landmark_ahead"
    landmarks = [
        dict(
            id="target_0",
            room_id=segments[-1]["room_id"],
            role="target",
            name_zh="花盆",
            asset_query="potted plant",
            anchor_seg_id=len(segments) - 1,
        )
    ]
    if kind == "surface":
        landmarks[0].update(
            asset_query="ceramic mug",
            placement_level="surface",
            support_asset_query="coffee table",
        )
    return dict(
        rooms=rooms,
        transitions=doors,
        segments=segments,
        landmarks=landmarks,
        distractor_blacklist=["potted plant", "flower pot"],
        layout_prompt_en="A spacious modern living room with a simple rectangular footprint.",
    )


def blueprint(data, profile=None):
    return NavBlueprint.model_validate(
        {
            **data,
            "instruction": "导航",
            "robot_profile": profile or RobotProfile().model_dump(),
        }
    )


@pytest.mark.parametrize(
    "kind", ["single", "cross", "surface", "uturn", "two_turns", "roundtrip"]
)
def test_valid_acceptance_plans(kind):
    result = blueprint(make_plan(kind))
    assert result.landmarks[0].role == "target"


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(min_door_width=0.65),
        dict(z_min=0.6),
        dict(z_min=-0.01),
        dict(robot_height=float("nan")),
        dict(agent_radius=0),
    ],
)
def test_invalid_robot_profile(kwargs):
    with pytest.raises(ValidationError):
        RobotProfile(**kwargs)


@pytest.mark.parametrize(
    "case",
    [
        "door_room_mismatch",
        "jump_room",
        "narrow_door",
        "right_positive",
        "three_turns",
        "cancel_turns",
        "anchor_turn",
        "anchor_wrong_room",
        "surface_missing_support",
        "no_target",
        "empty_rooms",
        "empty_segments",
        "nonconsecutive_ids",
        "wrong_start_room",
        "first_door",
        "last_door",
        "unknown_door",
        "same_door_rooms",
        "unknown_room",
        "multiple_rooms_without_door",
        "short_straight",
        "short_cross",
        "turn_translation",
        "bad_left",
        "bad_uturn",
        "duplicate_room",
        "duplicate_door",
        "duplicate_landmark",
        "unknown_anchor",
        "distance_outside",
    ],
)
def test_invalid_contracts(case):
    data = make_plan("cross")
    if case == "door_room_mismatch":
        data["rooms"].append(dict(id="room_2", room_type="study", style="modern"))
        data["transitions"][0]["to_room"] = "room_2"
    elif case == "jump_room":
        data["segments"][1].update(action="straight", length_m=2, transition_id=None)
    elif case == "narrow_door":
        data["transitions"][0]["width_m"] = 0.8
    elif case == "right_positive":
        data["segments"][3].update(action="turn_right", turn_angle_deg=90)
    elif case in ("three_turns", "cancel_turns"):
        data = make_plan("two_turns")
        if case == "three_turns":
            data["segments"].insert(3, turn())
        else:
            data["segments"][2].update(action="turn_left", turn_angle_deg=90)
        for i, item in enumerate(data["segments"]):
            item["seg_id"] = i
        data["landmarks"][0]["anchor_seg_id"] = len(data["segments"]) - 1
    elif case == "anchor_turn":
        data["landmarks"][0]["anchor_seg_id"] = 3
    elif case == "anchor_wrong_room":
        data["landmarks"][0]["room_id"] = "room_0"
    elif case == "surface_missing_support":
        data["landmarks"][0]["placement_level"] = "surface"
    elif case == "no_target":
        data["landmarks"][0]["role"] = "waypoint_cue"
    elif case == "empty_rooms":
        data["rooms"] = []
    elif case == "empty_segments":
        data["segments"] = []
    elif case == "nonconsecutive_ids":
        data["segments"][2]["seg_id"] = 20
    elif case == "wrong_start_room":
        data["segments"][0]["room_id"] = "room_1"
    elif case == "first_door":
        data["segments"][0].update(
            action="cross_doorway", length_m=0.8, transition_id="door_0_1"
        )
    elif case == "last_door":
        data["segments"][-1].update(
            action="cross_doorway", length_m=0.8, transition_id="door_0_1"
        )
    elif case == "unknown_door":
        data["segments"][1]["transition_id"] = "missing"
    elif case == "same_door_rooms":
        data["transitions"][0]["to_room"] = "room_0"
    elif case == "unknown_room":
        data["segments"][4]["room_id"] = "missing"
    elif case == "multiple_rooms_without_door":
        data = make_plan()
        data["rooms"].append(dict(id="room_1", room_type="bedroom", style="modern"))
    elif case == "short_straight":
        data["segments"][0]["length_m"] = 0.7
    elif case == "short_cross":
        data["segments"][1]["length_m"] = 0.5
    elif case == "turn_translation":
        data["segments"][3]["length_m"] = 1
    elif case == "bad_left":
        data["segments"][3]["turn_angle_deg"] = -90
    elif case == "bad_uturn":
        data["segments"][3].update(action="turn_around", turn_angle_deg=90)
    elif case == "duplicate_room":
        data["rooms"].append(copy.deepcopy(data["rooms"][0]))
    elif case == "duplicate_door":
        data["transitions"].append(copy.deepcopy(data["transitions"][0]))
    elif case == "duplicate_landmark":
        data["landmarks"].append(copy.deepcopy(data["landmarks"][0]))
    elif case == "unknown_anchor":
        data["landmarks"][0]["anchor_seg_id"] = 50
    elif case == "distance_outside":
        data["landmarks"][0]["dist_m"] = 0.3
    with pytest.raises(ValidationError):
        blueprint(data)


@pytest.mark.parametrize("last_length", [2.0, 3.0])
def test_rejects_t_arrival_and_proper_crossing(last_length):
    data = make_plan()
    # (0,0)->(4,0)->(4,2)->(2,2)->(2,0 or -1): T or transverse crossing.
    segments = [
        seg(length=4),
        turn("turn_left", 90),
        seg(),
        turn("turn_left", 90),
        seg(),
        turn("turn_left", 90),
        seg(length=last_length),
    ]
    for i, item in enumerate(segments):
        item["seg_id"] = i
    data["segments"] = segments
    data["landmarks"][0]["anchor_seg_id"] = 6
    with pytest.raises(ValidationError, match="self-intersection"):
        blueprint(data)


def fake_client(*values):
    client = MagicMock()
    client.chat.completions.create.side_effect = [
        SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=value))]
        )
        for value in values
    ]
    return client


def test_retry_feedback_and_python_injection(tmp_path):
    bad = make_plan()
    bad["segments"][1]["turn_angle_deg"] = 90
    good = make_plan()
    client = fake_client(json.dumps(bad), "```json\n" + json.dumps(good) + "\n```")
    planner = NavigationPlanner(client=client)
    result = planner.plan_and_save("直走右转", tmp_path / "nested/plan.json")
    assert result.instruction == "直走右转"
    assert result.robot_profile == RobotProfile()
    assert (
        NavBlueprint.model_validate_json((tmp_path / "nested/plan.json").read_text())
        == result
    )
    assert client.chat.completions.create.call_count == 2
    messages = client.chat.completions.create.call_args.kwargs["messages"]
    assert "Invalid turn_angle_deg" in messages[-1]["content"]
    assert "NavBlueprint" not in messages[0]["content"]
    assert "robot_profile" not in PlannerPlan.model_json_schema()["properties"]


def test_robot_specific_door_error_is_returned_to_model():
    bad = make_plan("cross")
    good = copy.deepcopy(bad)
    good["transitions"][0]["width_m"] = 1.5
    client = fake_client(json.dumps(bad), json.dumps(good))
    result = NavigationPlanner(
        client=client, robot_profile=RobotProfile(min_door_width=1.5)
    ).plan("进卧室")
    assert result.transitions[0].width_m == 1.5
    assert (
        "min_door_width"
        in client.chat.completions.create.call_args.kwargs["messages"][-1]["content"]
    )


def test_retries_exhaust_after_initial_plus_two():
    bad = make_plan()
    bad["landmarks"] = []
    client = fake_client(*([json.dumps(bad)] * 3))
    with pytest.raises(ValidationError):
        NavigationPlanner(client=client).plan("直走")
    assert client.chat.completions.create.call_count == 3


def test_malformed_json_is_retried():
    client = fake_client("not json", json.dumps(make_plan()))
    assert NavigationPlanner(client=client).plan("直走").rooms


@pytest.mark.parametrize("model", ["deepseek-chat", "deepseek-reasoner"])
def test_model_selection(model):
    client = fake_client(json.dumps(make_plan()))
    NavigationPlanner(client=client, model=model).plan("直走")
    assert client.chat.completions.create.call_args.kwargs["model"] == model
    assert "temperature" not in client.chat.completions.create.call_args.kwargs


def test_uses_existing_credential_loader_and_environment(monkeypatch):
    import scenesmith.navigation.planner as module

    monkeypatch.delenv("DEEPSEEK_MODEL", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline-test-placeholder")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://example.invalid/v1")
    loader = MagicMock()
    constructor = MagicMock()
    monkeypatch.setattr(module, "load_deepseek_credentials", loader)
    monkeypatch.setattr(module, "OpenAI", constructor)
    planner = NavigationPlanner()
    loader.assert_called_once()
    assert planner.model == "deepseek-chat"
    assert constructor.call_args.kwargs["base_url"] == "https://example.invalid/v1"


def test_cli_samples_save_four_blueprints(tmp_path, monkeypatch, capsys):
    import scenesmith.navigation.planner as module

    monkeypatch.chdir(tmp_path)
    client = fake_client(
        *(json.dumps(make_plan(kind)) for kind in ["single", "cross", "cross", "uturn"])
    )
    real_planner = NavigationPlanner(client=client)
    monkeypatch.setattr(module, "NavigationPlanner", lambda **kwargs: real_planner)
    main(["--run-samples"])
    files = sorted((tmp_path / "outputs/nav_blueprints").glob("sample_*.json"))
    assert len(files) == 4
    for file, instruction in zip(files, SAMPLE_INSTRUCTIONS):
        assert (
            NavBlueprint.model_validate_json(file.read_text()).instruction
            == instruction
        )
    assert capsys.readouterr().out.count("elapsed_seconds") == 4


def test_retrace_blocker_error_is_returned_to_model():
    bad = make_plan("uturn")
    bad["segments"][2]["end_blocking"] = "wall_or_furniture_ahead"
    client = fake_client(json.dumps(bad), json.dumps(make_plan("uturn")))
    assert NavigationPlanner(client=client).plan("直走掉头再右转").rooms
    assert (
        "end_blocking"
        in client.chat.completions.create.call_args.kwargs["messages"][-1]["content"]
    )


def test_diagonal_figure_eight_is_rejected():
    data = make_plan()
    segments = [
        seg(length=4),
        turn("turn_left", 135),
        seg(length=4 * 2**0.5),
        turn("turn_right", -135),
        seg(length=4),
        turn("turn_right", -135),
        seg(length=4 * 2**0.5),
    ]
    for i, item in enumerate(segments):
        item["seg_id"] = i
    data["segments"] = segments
    data["landmarks"][0]["anchor_seg_id"] = 6
    with pytest.raises(ValidationError, match="self-intersection"):
        blueprint(data)


def test_turn_after_doorway_requires_straight_blocker_in_destination():
    data = make_plan("cross")
    del data["segments"][2]
    for i, item in enumerate(data["segments"]):
        item["seg_id"] = i
    data["landmarks"][0]["anchor_seg_id"] -= 1
    with pytest.raises(ValueError, match="destination room"):
        NavigationPlanner._validate_navigation_cues(PlannerPlan.model_validate(data))


def test_final_straight_requires_target_blocker():
    data = make_plan()
    data["segments"][-1]["end_blocking"] = "none"
    with pytest.raises(ValueError, match="final straight"):
        NavigationPlanner._validate_navigation_cues(PlannerPlan.model_validate(data))


@pytest.mark.parametrize("blocking", ["wall_or_furniture_ahead", "landmark_ahead"])
def test_before_doorway_cannot_be_blocked(blocking):
    data = make_plan("cross")
    data["segments"][0]["end_blocking"] = blocking
    with pytest.raises(ValidationError, match="before cross_doorway"):
        blueprint(data)


def test_before_doorway_none_is_valid():
    assert blueprint(make_plan("cross")).segments[0].end_blocking == "none"


@pytest.mark.parametrize("kind,index", [("uturn", 2)])
def test_blocker_probe_conflicts_with_retraced_path(kind, index):
    data = make_plan(kind)
    data["segments"][index]["end_blocking"] = "wall_or_furniture_ahead"
    with pytest.raises(ValidationError, match="折返中途前方为已走路径"):
        blueprint(data)


def test_retrace_none_is_accepted_by_schema_and_planner():
    plan = blueprint(make_plan("uturn"))
    NavigationPlanner._validate_navigation_cues(plan)
    assert plan.segments[2].end_blocking == "none"


def test_forward_blocker_after_passing_original_start_is_valid():
    # Retrace beyond the original start; the probe is now clear of the old path.
    data = make_plan("uturn")
    data["segments"][2]["length_m"] = 5.0
    data["segments"] = data["segments"][:3]
    data["landmarks"][0].update(anchor_seg_id=2, relation="left_of_seg")
    data["segments"][2]["end_blocking"] = "wall_or_furniture_ahead"
    result = blueprint(data)
    assert result.segments[2].end_blocking == "wall_or_furniture_ahead"


def test_blocker_distance_includes_collinear_overlap_and_proximity():
    from scenesmith.navigation.schema import _segment_distance

    assert _segment_distance((0, 0), (1, 0), (0.2, 0), (0.8, 0)) == 0
    assert _segment_distance((0, 0), (1, 0), (0.5, -1), (0.5, 1)) == 0
    assert _segment_distance((0, 0), (1, 0), (0, 0.24), (1, 0.24)) == pytest.approx(
        0.24
    )
    assert _segment_distance((0, 0), (1, 0), (2, 0), (3, 0)) == pytest.approx(1)


@pytest.mark.parametrize(
    "offset,conflict", [(0.249, True), (0.25, False), (0.251, False)]
)
def test_probe_clearance_threshold(offset, conflict):
    from scenesmith.navigation.schema import _blocker_conflict_ids

    translations = [((0.45, offset), (1.00, offset), 0)]
    conflicts = _blocker_conflict_ids(translations, {1: ((0, 0), 0)})
    assert (1 in conflicts) == conflict


def test_probe_uses_heading_and_does_not_test_own_segment():
    import math

    from scenesmith.navigation.schema import _blocker_conflict_ids

    translations = [((0, -2), (0, 0), 1)]
    assert _blocker_conflict_ids(translations, {1: ((0, 0), math.pi / 2)}) == set()
    translations.append(((-1, 0.5), (1, 0.5), 0))
    assert 1 in _blocker_conflict_ids(translations, {1: ((0, 0), math.pi / 2)})


@pytest.mark.parametrize("relation", ["left_of_seg", "right_of_seg"])
def test_side_target_cannot_use_landmark_ahead(relation):
    data = make_plan()
    data["landmarks"][0]["relation"] = relation
    with pytest.raises(ValidationError, match="ahead_of_end|side target"):
        blueprint(data)


def test_side_target_rejected_even_with_another_forward_landmark():
    data = make_plan()
    cue = copy.deepcopy(data["landmarks"][0])
    cue.update(id="cue", role="waypoint_cue")
    data["landmarks"].append(cue)
    data["landmarks"][0]["relation"] = "left_of_seg"
    with pytest.raises(ValidationError, match="side target"):
        blueprint(data)


@pytest.mark.parametrize("relation", ["left_of_seg", "right_of_seg"])
def test_side_target_none_is_valid_for_schema_and_planner(relation):
    data = make_plan()
    data["landmarks"][0]["relation"] = relation
    data["segments"][-1]["end_blocking"] = "none"
    result = blueprint(data)
    NavigationPlanner._validate_navigation_cues(result)


def test_landmark_ahead_requires_anchor_on_that_segment():
    data = make_plan()
    data["landmarks"][0]["anchor_seg_id"] = 0
    with pytest.raises(ValidationError, match="ahead_of_end"):
        blueprint(data)


def test_blueprint_blacklist_normalizes_deduplicates_and_adds_all_landmarks():
    data = make_plan()
    data["distractor_blacklist"] = [" FLOWER POT ", "flower pot"]
    data["landmarks"][0]["asset_query"] = "Potted Plant"
    cue = copy.deepcopy(data["landmarks"][0])
    cue.update(id="cue", role="waypoint_cue", asset_query="Bookcase", anchor_seg_id=0)
    data["landmarks"].append(cue)
    assert PlannerPlan.model_validate(data).distractor_blacklist == [
        " FLOWER POT ",
        "flower pot",
    ]
    result = blueprint(data)
    assert result.distractor_blacklist == ["flower pot", "potted plant", "bookcase"]
    assert (
        NavBlueprint.model_validate(result).distractor_blacklist
        == result.distractor_blacklist
    )


def test_prompt_is_architecture_only_and_narrows_blacklist():
    prompt = NavigationPlanner(client=MagicMock())._system_prompt()
    assert "ROOM ARCHITECTURE" in prompt
    assert "Do NOT invent absolute north/south/east/west" in prompt
    assert "placements will be injected by later stages" in prompt
    assert "SAME placement level" in prompt
    assert "BEFORE cross_doorway MUST" in prompt
    assert "before passing the original start" in prompt
    assert "NEVER" in prompt and "'landmark_ahead'" in prompt
    assert "lived-in" in prompt
    assert "minimalist" in prompt and "open clear floor area" in prompt


def test_blocker_probe_also_checks_future_translations():
    from scenesmith.navigation.schema import _blocker_conflict_ids

    assert 1 in _blocker_conflict_ids([((0.5, -1), (0.5, 1), 2)], {1: ((0, 0), 0)})


@pytest.mark.parametrize("angle", [90, -90, 45, -45])
def test_normal_turn_forward_blocker_is_clear_of_turn_vertex(angle):
    data = make_plan()
    data["segments"][1].update(
        action="turn_left" if angle > 0 else "turn_right", turn_angle_deg=angle
    )
    data["segments"][0]["end_blocking"] = "wall_or_furniture_ahead"
    result = blueprint(data)
    NavigationPlanner._validate_navigation_cues(result)
    assert result.segments[0].end_blocking == "wall_or_furniture_ahead"


@pytest.mark.parametrize("angle", [180, -180])
def test_dead_end_uturn_blocker_passes_but_mid_retrace_blocker_fails(angle):
    data = make_plan("uturn")
    data["segments"][1]["turn_angle_deg"] = angle
    data["segments"][0]["end_blocking"] = "wall_or_furniture_ahead"
    result = blueprint(data)
    NavigationPlanner._validate_navigation_cues(result)
    assert result.segments[0].end_blocking == "wall_or_furniture_ahead"
    data["segments"][2]["end_blocking"] = "wall_or_furniture_ahead"
    with pytest.raises(ValidationError, match="折返中途前方为已走路径"):
        blueprint(data)


def test_obstacle_level_low_expands_jog_and_preserves_clean_instruction():
    base = make_plan()
    base["segments"][0]["length_m"] = 3.2
    base["detour_obstacles"] = [
        dict(
            id="det_0",
            room_id="room_0",
            anchor_seg_id=0,
            pattern="jog",
            side="left",
            asset_hint="ottoman",
        )
    ]
    client = fake_client(json.dumps(base))
    planner = NavigationPlanner(client=client, obstacle_level="low")
    result = planner.plan("直走，右转，在花盆前面停")
    assert result.instruction == "直走，右转，在花盆前面停"
    assert result.obstacle_level == "low"
    assert len(result.detour_obstacles) == 1
    assert [s.action for s in result.segments] == [
        "straight",
        "turn_left",
        "straight",
        "turn_right",
        "straight",
        "turn_right",
        "straight",
    ]
    assert result.segments[1].detour_id == "det_0"
    assert result.detour_obstacles[0].anchor_seg_id == 0
    assert result.landmarks[0].anchor_seg_id == len(result.segments) - 1
    assert (
        "LOW (1 mid-route furniture detour)"
        in client.chat.completions.create.call_args.kwargs["messages"][0]["content"]
    )


def test_obstacle_level_high_expands_chicane_jog_and_corner():
    base = make_plan("cross")
    base["transitions"].append(
        dict(id="door_1_2", from_room="room_1", to_room="room_2", width_m=1.0)
    )
    base["rooms"].append(dict(id="room_2", room_type="study", style="modern"))
    base["segments"] = [
        seg(length=3.2),
        seg("cross_doorway", "room_1", 0.8, door="door_0_1"),
        seg(room="room_1", length=3.8),
        turn("turn_left", 90, "room_1"),
        seg(room="room_1", length=1.6),
        seg("cross_doorway", "room_2", 0.8, door="door_1_2"),
        seg(room="room_2", length=3.0),
    ]
    for i, item in enumerate(base["segments"]):
        item["seg_id"] = i
    base["segments"][2]["end_blocking"] = "wall_or_furniture_ahead"
    base["segments"][6]["end_blocking"] = "landmark_ahead"
    base["landmarks"][0].update(room_id="room_2", anchor_seg_id=6)
    base["detour_obstacles"] = [
        dict(
            id="d1",
            room_id="room_0",
            anchor_seg_id=0,
            pattern="jog",
            side="left",
            asset_hint="bench",
        ),
        dict(
            id="d2",
            room_id="room_1",
            anchor_seg_id=2,
            pattern="chicane",
            side="right",
            asset_hint="coffee table",
        ),
        dict(
            id="d3",
            room_id="room_1",
            anchor_seg_id=3,
            pattern="corner",
            side="left",
            asset_hint="potted plant",
        ),
        dict(
            id="d4",
            room_id="room_2",
            anchor_seg_id=6,
            pattern="jog",
            side="right",
            asset_hint="side table",
        ),
    ]
    client = fake_client(json.dumps(base))
    result = NavigationPlanner(client=client, obstacle_level="high").plan(
        "穿过门进卧室再到书房"
    )
    assert result.obstacle_level == "high"
    assert len(result.detour_obstacles) == 4
    corner = next(d for d in result.detour_obstacles if d.id == "d3")
    assert result.segments[corner.anchor_seg_id].action == "turn_left"
    assert result.landmarks[0].anchor_seg_id == len(result.segments) - 1


def test_obstacle_level_rejects_short_segment_and_jog_between_doors():
    bad = make_plan("cross")
    bad["transitions"].append(
        dict(id="door_1_2", from_room="room_1", to_room="room_2", width_m=1.0)
    )
    bad["rooms"].append(dict(id="room_2", room_type="study", style="modern"))
    bad["segments"] = [
        seg(length=1.6),
        seg("cross_doorway", "room_1", 0.8, door="door_0_1"),
        seg(room="room_1", length=2.8),
        seg("cross_doorway", "room_2", 0.8, door="door_1_2"),
        seg(room="room_2", length=1.6),
    ]
    for i, item in enumerate(bad["segments"]):
        item["seg_id"] = i
    bad["segments"][4]["end_blocking"] = "landmark_ahead"
    bad["landmarks"][0].update(room_id="room_2", anchor_seg_id=4)
    bad["detour_obstacles"] = [
        dict(id="d1", room_id="room_1", anchor_seg_id=2, pattern="jog", side="left"),
    ]
    with pytest.raises(ValueError, match="between two doorways"):
        NavigationPlanner._expand_detour_obstacles(
            PlannerPlan.model_validate(bad), "low"
        )

    short = make_plan()
    short["segments"][0]["length_m"] = 2.0
    short["detour_obstacles"] = [
        dict(id="d1", room_id="room_0", anchor_seg_id=0, pattern="jog", side="left")
    ]
    with pytest.raises(ValueError, match="at least 2.6m"):
        NavigationPlanner._expand_detour_obstacles(
            PlannerPlan.model_validate(short), "low"
        )

    with pytest.raises(ValueError, match="obstacle_level='none'"):
        NavigationPlanner._expand_detour_obstacles(
            PlannerPlan.model_validate(short), "none"
        )


def test_plan_autofills_missing_turn_blocker_on_base_straight():
    base = make_plan("cross")
    base["segments"][2]["length_m"] = 3.0
    base["segments"][2]["end_blocking"] = "none"
    base["detour_obstacles"] = [
        dict(
            id="det_0",
            room_id="room_1",
            anchor_seg_id=2,
            pattern="jog",
            side="left",
            asset_hint="ottoman",
        )
    ]
    client = fake_client(json.dumps(base))
    result = NavigationPlanner(client=client, obstacle_level="low").plan("进客厅左转")
    assert client.chat.completions.create.call_count == 1
    assert result.segments[-3].end_blocking == "wall_or_furniture_ahead"
