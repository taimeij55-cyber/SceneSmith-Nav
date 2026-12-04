"""Offline terminal occupancy, locks, blacklist and native navigation hooks."""

import json

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from shapely.geometry import box

from scenesmith.navigation.corridor_anchor import AnchoredNavPlan
from scenesmith.navigation.stage2_constraints import Stage2NavManifest
from scenesmith.navigation.verifier import (
    build_occupancy_grid,
    object_world_pose,
    sample_waypoints,
    verify_scene,
)

ROOT = Path(__file__).resolve().parents[1]


def fixture():
    source = ROOT / "outputs/nav_stage2/sample_02"
    return (
        json.loads((source / "scene_state.json").read_text()),
        AnchoredNavPlan.model_validate_json(
            (source / "anchored_plan.json").read_text()
        ),
        Stage2NavManifest.model_validate_json(
            (source / "stage2_manifest.json").read_text()
        ),
    )


def object_at(state, name, world_xyz):
    obj = deepcopy(state["rooms"]["living_room"]["objects"]["coffee_table_0"])
    obj.update(
        object_id=name,
        name=name,
        description=name,
        metadata={},
        immutable=False,
        bbox_min=[-0.1, -0.1, 0],
        bbox_max=[0.1, 0.1, 0.2],
    )
    obj["transform"] = dict(
        translation=[world_xyz[0] - 3, world_xyz[1] - 2.5, world_xyz[2]],
        rotation_wxyz=[1, 0, 0, 0],
    )
    state["rooms"]["living_room"]["objects"][name] = obj
    return obj


def occupied_at(grid, origin, xy):
    col, row = np.floor((np.array(xy) - origin) / 0.05).astype(int)
    return grid[row, col]


def test_real_doorway_is_open_in_both_shared_walls(tmp_path):
    state, plan, manifest = fixture()
    grid, origin = build_occupancy_grid(state, plan)
    cross = next(s for s in plan.anchored_segments if s.action == "cross_doorway")
    center = (np.array(cross.start_xy) + cross.end_xy) / 2
    assert not occupied_at(grid, origin, center)
    assert occupied_at(grid, origin, (0, center[1] + 1.0))
    result = verify_scene(state, plan, manifest, tmp_path)
    assert result.verification.passed
    assert result.verification.hard_clearance_ok
    assert (tmp_path / "occupancy_grid.npy").exists()
    assert (tmp_path / "nav_gt.json").exists()
    assert (tmp_path / "final_verify.png").stat().st_size > 1000
    saved = np.load(tmp_path / "occupancy_grid.npy")
    assert saved.dtype == np.bool_ and saved.shape == result.occupancy_grid.shape


def test_closed_doorway_blocks_cross_room_route(tmp_path):
    state, plan, manifest = fixture()
    for room in state["layout"]["placed_rooms"]:
        for wall in room["walls"]:
            wall["openings"] = [
                o for o in wall["openings"] if o["opening_id"] != "door_1"
            ]
    result = verify_scene(state, plan, manifest, tmp_path)
    assert not result.verification.passed
    assert not result.verification.hard_clearance_ok


@pytest.mark.parametrize("height,collides", [(0, True), (0.61, False)])
def test_height_slice_and_path_clearance(height, collides, tmp_path):
    state, plan, manifest = fixture()
    seg = plan.anchored_segments[-1]
    point = (np.array(seg.start_xy) + seg.end_xy) / 2
    object_at(state, "generic_obstacle", (*point, height))
    result = verify_scene(state, plan, manifest, tmp_path)
    assert result.verification.hard_clearance_ok != collides
    assert result.verification.passed != collides
    grid, origin = build_occupancy_grid(state, plan)
    assert bool(occupied_at(grid, origin, point)) == collides


@pytest.mark.parametrize("mode", ["missing", "unlocked", "blacklist"])
def test_terminal_semantic_failures(mode, tmp_path):
    state, plan, manifest = fixture()
    record = manifest.placed_landmarks[0]
    objects = state["rooms"][record.room_id]["objects"]
    if mode == "missing":
        del objects[record.object_id]
    elif mode == "unlocked":
        objects[record.object_id]["immutable"] = False
    else:
        # Landmark lm1 is at (1.8, 4.58) in living_room; (2.5, 4.5) is within 1.5m.
        object_at(state, plan.distractor_blacklist[0], (2.5, 4.5, 1.4))
    result = verify_scene(state, plan, manifest, tmp_path)
    assert not result.verification.passed
    assert result.verification.issues
    if mode == "blacklist":
        assert not result.verification.blacklist_clean
    else:
        assert not result.verification.landmarks_complete


def test_blacklist_allows_far_same_room_and_cross_room_distractors(tmp_path):
    state, plan, manifest = fixture()
    # Far (> 1.5m) from landmark (1.8, 4.58) in same room -> allowed.
    object_at(state, plan.distractor_blacklist[0], (5.2, 1.5, 1.4))
    # Different room (hallway) even near landmark XY -> allowed.
    hall_obj = deepcopy(object_at(state, plan.distractor_blacklist[0], (0.0, 0.0, 1.4)))
    hall_obj["object_id"] = "hallway_distractor"
    hall_obj["transform"]["translation"] = [1.5, 1.5, 1.4]
    state["rooms"]["hallway"]["objects"]["hallway_distractor"] = hall_obj
    result = verify_scene(state, plan, manifest, tmp_path)
    assert result.verification.blacklist_clean
    assert result.verification.passed


def test_floor_and_surface_landmark_truth(tmp_path):
    state, plan, manifest = fixture()
    anchor = plan.landmark_anchors[0]
    anchor.placement_level = "surface"
    anchor.support_asset_query = "support furnishing"
    record = manifest.placed_landmarks[0]
    record.placement_level = "surface"
    record.support_object_id = "coffee_table_0"
    objects = state["rooms"][record.room_id]["objects"]
    objects["coffee_table_0"]["support_surfaces"] = [{"surface_id": "surface_test"}]
    obj = objects[record.object_id]
    obj["placement_info"] = {"parent_surface_id": "surface_test"}
    result = verify_scene(state, plan, manifest, tmp_path)
    assert result.verification.landmarks_complete
    assert result.landmarks[0].object_id == record.object_id
    assert result.landmarks[0].position_xyz == pytest.approx(
        (1.8, 4.578591660923401, 0)
    )
    obj["placement_info"]["parent_surface_id"] = "unrelated_surface"
    assert not verify_scene(state, plan, manifest, tmp_path).verification.passed


def test_sampling_spacing_and_terminal_yaw():
    _, plan, _ = fixture()
    points = np.array(sample_waypoints(plan))
    assert np.max(np.linalg.norm(np.diff(points[:, :2], axis=0), axis=1)) <= 0.20 + 1e-9
    assert points[-1] == pytest.approx(
        (*plan.anchored_segments[-1].end_xy, plan.anchored_segments[-1].yaw_deg)
    )


def test_rotation_and_room_origin():
    state, _, _ = fixture()
    obj = state["rooms"]["living_room"]["objects"]["living_room_floor_lamp_0"]
    pose = object_world_pose(obj, np.array([3, 2.5]))
    assert pose[:3, 3] == pytest.approx((1.8, 4.578591660923401, 0))
    assert np.linalg.det(pose[:3, :3]) == pytest.approx(1)


def test_native_wall_and_manipuland_transaction_hooks():
    import bpy  # noqa: F401

    from pydrake.all import RigidTransform

    from scenesmith.agent_utils.house import HouseScene
    from scenesmith.agent_utils.room import ObjectType, SceneObject
    from scenesmith.navigation.stage35_constraints import prepare_navigation

    state, plan, manifest = fixture()
    house = HouseScene.from_state_dict(state, ROOT / "outputs/nav_stage2/sample_02")
    scene = house.rooms["living_room"]
    prepare_navigation(scene, plan, house.layout, manifest)
    for kind in (ObjectType.WALL_MOUNTED, ObjectType.MANIPULAND):
        obj = SceneObject(
            object_id="test",
            object_type=kind,
            name="generic",
            description="generic",
            transform=RigidTransform([-0.6, 0.1285916609234, 0]),
            bbox_min=np.array([-0.1, -0.1, 0]),
            bbox_max=np.array([0.1, 0.1, 0.2]),
        )
        with pytest.raises(ValueError, match="corridor"):
            scene.add_object(obj)
        obj.transform = RigidTransform([-0.6, 0.1285916609234, 1.5])
        scene.add_object(obj)
        scene.remove_object(obj.object_id)
        # Blacklisted item within 1.5m of living_room landmark (local (-1.2, 2.08)) fails;
        # >= 1.5m away in the same room passes.
        distractor = SceneObject(
            object_id=f"distractor_{kind.value}",
            object_type=kind,
            name=plan.distractor_blacklist[0],
            description=plan.distractor_blacklist[0],
            transform=RigidTransform([-0.5, 2.08, 1.5]),
            bbox_min=np.array([-0.1, -0.1, 0]),
            bbox_max=np.array([0.1, 0.1, 0.2]),
        )
        with pytest.raises(ValueError, match="blacklist|proximity"):
            scene.add_object(distractor)
        distractor.transform = RigidTransform([2.2, -1.0, 1.5])
        scene.add_object(distractor)
        scene.remove_object(distractor.object_id)
    locked = manifest.placed_landmarks[0].object_id
    with pytest.raises(ValueError, match="locked"):
        scene.remove_object(locked)
    changed = scene.to_state_dict()
    changed["objects"][locked]["transform"]["translation"][0] += 0.2
    with pytest.raises(ValueError, match="locked"):
        scene.nav_constraints.check_restore(changed)
    supports = scene.to_state_dict()
    supports["objects"][locked]["support_surfaces"] = [
        {"surface_id": "new_hsm_surface"}
    ]
    scene.nav_constraints.check_restore(supports)


def test_navigation_locked_manipuland_is_welded_for_physics():
    import bpy  # noqa: F401
    import yaml

    from scenesmith.agent_utils.house import HouseScene
    from scenesmith.agent_utils.room import ObjectType

    state, plan, manifest = fixture()
    house = HouseScene.from_state_dict(state, ROOT / "outputs/nav_stage2/sample_02")
    scene = house.rooms["living_room"]
    obj = scene.get_object(manifest.placed_landmarks[0].object_id)
    obj.object_type = ObjectType.MANIPULAND
    scene.objects = {obj.object_id: obj}

    def has_weld():
        data = yaml.load(
            scene.to_drake_directive(exclude_room_geometry=True), Loader=yaml.BaseLoader
        )
        return any("add_weld" in directive for directive in data["directives"])

    assert has_weld()
    obj.metadata.pop("nav_locked")
    assert not has_weld()  # Ordinary manipulands retain native free-body behavior.


def test_profile_override_rebuilds_corridors_without_mutating_source():
    from scenesmith.navigation.pipeline import apply_robot_overrides

    _, plan, _ = fixture()
    before = plan.model_dump_json()
    args = SimpleNamespace(robot_height=0.7, safe_distance=0.55, min_door_width=1.3)
    updated = apply_robot_overrides(plan, args)
    assert updated.robot_profile.robot_height == 0.7
    original = box(
        *__import__("shapely").Polygon(plan.corridor_keepout_polys[0]).bounds
    )
    expanded = __import__("shapely").Polygon(updated.corridor_keepout_polys[0])
    assert expanded.bounds[0] == pytest.approx(original.bounds[0] - 0.05)
    assert plan.model_dump_json() == before


def test_surface_priority_uses_native_placement_and_locks_result(tmp_path, monkeypatch):
    import bpy  # noqa: F401
    import trimesh

    from omegaconf import OmegaConf
    from pydrake.all import RigidTransform

    from scenesmith.agent_utils import room as room_module
    from scenesmith.agent_utils.house import HouseScene
    from scenesmith.agent_utils.room import ObjectType, SceneObject, SupportSurface
    from scenesmith.navigation.stage35_constraints import (
        prepare_navigation,
        preplace_surface_landmarks,
    )

    state, plan, manifest = fixture()
    anchor = plan.landmark_anchors[0]
    anchor.placement_level = "surface"
    anchor.support_asset_query = "support furnishing"
    record = manifest.placed_landmarks[0]
    record.placement_level = "surface"
    record.object_id = None
    record.support_object_id = "coffee_table_0"
    house = HouseScene.from_state_dict(state, ROOT / "outputs/nav_stage2/sample_02")
    scene = house.rooms["living_room"]
    scene.scene_dir = tmp_path
    support = scene.get_object(record.support_object_id)
    surface = SupportSurface(
        surface_id="native_support",
        bounding_box_min=np.array([-0.4, -0.4, 0]),
        bounding_box_max=np.array([0.4, 0.4, 0.7]),
        transform=RigidTransform([1.15, -0.43, 0.45]),
        mesh=trimesh.Trimesh(
            vertices=[[-0.4, -0.4, 0], [0.4, -0.4, 0], [0.4, 0.4, 0], [-0.4, 0.4, 0]],
            faces=[[0, 1, 2], [0, 2, 3]],
        ),
    )
    support.support_surfaces = [surface]
    monkeypatch.setattr(
        room_module, "extract_and_propagate_support_surfaces", lambda *args: [surface]
    )
    prepare_navigation(scene, plan, house.layout, manifest)
    geometry = tmp_path / "marker.glb"
    trimesh.creation.box(extents=[0.1, 0.1, 0.1]).export(geometry)
    asset = SceneObject(
        object_id="priority_asset",
        object_type=ObjectType.MANIPULAND,
        name=anchor.asset_query,
        description=anchor.asset_query,
        transform=RigidTransform(),
        geometry_path=geometry,
        bbox_min=np.array([-0.05, -0.05, 0]),
        bbox_max=np.array([0.05, 0.05, 0.1]),
    )
    calls = []

    def generate(request):
        calls.append(request)
        return SimpleNamespace(successful_assets=[asset])

    manager = SimpleNamespace(
        cfg=SimpleNamespace(openai=SimpleNamespace(model="mock")),
        vlm_service=SimpleNamespace(
            create_completion=lambda **kwargs: '{"dimensions":[0.1,0.1,0.1]}'
        ),
        generate_assets=generate,
        get_asset_by_id=lambda _: asset,
    )
    cfg = OmegaConf.load(
        ROOT / "configurations/manipuland_agent/base_manipuland_agent.yaml"
    )
    preplace_surface_landmarks(
        SimpleNamespace(cfg=cfg, asset_manager=manager), scene, plan, manifest
    )
    placed = scene.get_object(record.object_id)
    assert len(calls) == 1 and calls[0].object_descriptions == [anchor.asset_query]
    assert placed.immutable and placed.metadata["nav_locked"]
    assert placed.placement_info.parent_surface_id == surface.surface_id
    assert record.object_id in manifest.locked_object_ids
    assert record.position_xy == pytest.approx((4.15, 2.07))
    assert scene.nav_constraints.world_pose(placed)[2, 3] == pytest.approx(0.45)
    with pytest.raises(ValueError, match="locked"):
        scene.remove_object(record.object_id)


@pytest.mark.parametrize(
    "start_stage,stop_after_stage,skip_video",
    [
        (3, 5, False),
        (3, 4, False),
        (5, 5, True),
    ],
)
def test_pipeline_native_stage_order_shared_loop_and_checkpoint_paths(
    tmp_path, monkeypatch, start_stage, stop_after_stage, skip_video
):
    import asyncio

    import bpy  # noqa: F401

    from omegaconf import OmegaConf

    from scenesmith.agent_utils.house import HouseScene
    from scenesmith.ceiling_agents import stateful_ceiling_agent
    from scenesmith.manipuland_agents import stateful_manipuland_agent
    from scenesmith.navigation import pipeline, stage35_constraints
    from scenesmith.utils.omegaconf import register_resolvers
    from scenesmith.wall_agents import stateful_wall_agent

    if not OmegaConf.has_resolver("not"):
        register_resolvers()
    state, plan, manifest = fixture()
    source = tmp_path / "source"
    source.mkdir()
    (source / "scene_state.json").write_text(json.dumps(state))
    (source / "anchored_plan.json").write_text(plan.model_dump_json())
    (source / "stage2_manifest.json").write_text(manifest.model_dump_json())
    prior_timings = []
    if start_stage == 5:
        (source / "pipeline_checkpoint.json").write_text(
            json.dumps({"completed_stage": 4})
        )
        prior_timings = [
            dict(room_id=rid, stage=stage, seconds=1)
            for rid in state["rooms"]
            for stage in ("stage3_wall", "stage4_ceiling")
        ]
        (source / "pipeline_timings.json").write_text(json.dumps(prior_timings))
    material = tmp_path / "material.bin"
    material.write_bytes(b"material")
    (source / "floor.gltf").write_text(
        json.dumps({"images": [{"uri": "../material.bin"}]})
    )
    out = tmp_path / "deeper" / ("stage4" if stop_after_stage == 4 else "final")
    calls = []

    def room(rid):
        return SimpleNamespace(
            room_id=rid,
            scene_dir=out / f"room_{rid}",
            room_geometry=SimpleNamespace(wall_height=2.8, wall_thickness=0.05),
            objects={},
            to_state_dict=lambda: {"objects": {}},
            action_log_path=None,
        )

    def fake_assemble(cfg=None, **kwargs):
        combined = out / "combined_house"
        combined.mkdir(parents=True, exist_ok=True)
        (combined / "house.blend").write_bytes(b"blend")
        (combined / "house.glb").write_bytes(b"glb")
        calls.append(("assemble", cfg is not None))
        return combined

    house = SimpleNamespace(
        rooms={rid: room(rid) for rid in state["rooms"]},
        layout=SimpleNamespace(
            get_room_spec=lambda _: SimpleNamespace(room_type="generic")
        ),
        to_state_dict=lambda: state,
        assemble=fake_assemble,
    )
    monkeypatch.setattr(HouseScene, "from_state_dict", lambda *args, **kwargs: house)

    def prepare(scene, *args):
        scene.nav_constraints = SimpleNamespace(
            check_restore=lambda _: None, check_object=lambda _: None
        )

    monkeypatch.setattr(stage35_constraints, "prepare_navigation", prepare)

    def agent_class(method):
        class Agent:
            def __init__(self, **kwargs):
                pass

            async def run(self, scene, **kwargs):
                calls.append(
                    (scene.room_id, method, id(asyncio.get_running_loop()), set(kwargs))
                )
                prepare(scene)

            def cleanup(self):
                pass

        setattr(Agent, method, Agent.run)
        return Agent

    monkeypatch.setattr(
        stateful_wall_agent, "StatefulWallAgent", agent_class("add_wall_objects")
    )
    monkeypatch.setattr(
        stateful_ceiling_agent,
        "StatefulCeilingAgent",
        agent_class("add_ceiling_objects"),
    )
    monkeypatch.setattr(
        stateful_manipuland_agent,
        "StatefulManipulandAgent",
        agent_class("add_manipulands"),
    )
    verification_calls = []

    def verify(*args):
        verification_calls.append(args)
        return SimpleNamespace(
            verification=SimpleNamespace(model_dump_json=lambda **kwargs: "{}")
        )

    monkeypatch.setattr(pipeline, "verify_scene", verify)
    video_commands = []

    def render_video(command, **kwargs):
        video_commands.append(command)
        assert (out / "combined_house/house.blend").is_file()
        assert kwargs["check"] is True
        (out / "navigation_video/robot_navigation.mp4").write_bytes(b"video")

    monkeypatch.setattr(pipeline.subprocess, "run", render_video)
    pipeline.continue_stage35(
        source,
        out,
        start_stage=start_stage,
        stop_after_stage=stop_after_stage,
        skip_video=skip_video,
    )
    assert len(verification_calls) == (0 if stop_after_stage == 4 else 1)
    assert len(video_commands) == (1 if stop_after_stage == 5 and not skip_video else 0)
    if video_commands:
        command = video_commands[0]
        assert command[command.index("--final-dir") + 1] == str(out)
        for flag, value in {
            "--camera-height": "0.50",
            "--speed": "0.40",
            "--turn-speed": "45",
            "--fps": "20",
            "--width": "960",
            "--height": "540",
        }.items():
            assert command[command.index(flag) + 1] == value
    agent_calls = [c for c in calls if c[0] != "assemble"]
    assert ("assemble", True) in calls
    methods = [
        (3, "add_wall_objects"),
        (4, "add_ceiling_objects"),
        (5, "add_manipulands"),
    ]
    assert [c[1] for c in agent_calls] == [
        method for stage, method in methods if start_stage <= stage <= stop_after_stage
    ] * 2
    assert len({c[2] for c in agent_calls}) == 1
    assert all(
        c[3]
        == (
            set()
            if c[1] == "add_ceiling_objects"
            else {"nav_plan", "nav_layout", "nav_manifest"}
        )
        for c in agent_calls
    )
    uri = json.loads((out / "floor.gltf").read_text())["images"][0]["uri"]
    assert (out / uri).resolve() == material
    assert json.loads((source / "scene_state.json").read_text()) == state
    timings = json.loads((out / "pipeline_timings.json").read_text())
    assert len(timings) == len(prior_timings) + len(agent_calls) + len(video_commands)
    checkpoint = json.loads((out / "pipeline_checkpoint.json").read_text())
    assert checkpoint["completed_stage"] == stop_after_stage
    assert checkpoint["stage5_pending"] is (stop_after_stage == 4)
    if stop_after_stage == 4:
        assert not (out / "navigation_video").exists()
        assert not (out / "nav_gt.json").exists()
        assert not any(out.glob("room_*/stage5_manipulands"))
    else:
        assert (out / "full_pipeline_summary.log").is_file()


def test_wall_raster_uses_native_bbox_pose_not_symmetric_layout_stroke():
    state, plan, _ = fixture()
    grid, origin = build_occupancy_grid(state, plan)
    assert occupied_at(grid, origin, (0.025, 0.9))
    assert not occupied_at(grid, origin, (0.075, 0.9))
    west = next(
        w
        for w in state["layout"]["room_geometries"]["living_room"]["walls"]
        if w["object_id"] == "west_wall"
    )
    west["transform"]["translation"][0] += 0.05
    grid, origin = build_occupancy_grid(state, plan)
    assert occupied_at(grid, origin, (0.075, 0.9))
