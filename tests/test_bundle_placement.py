"""Native bundle transactions, cache discovery and Stage 5 opt-out; no API."""

import json

from copy import deepcopy
from types import SimpleNamespace

import bpy  # noqa: F401 -- precedes Drake
import numpy as np
import pytest

from shapely.geometry import box

from scenesmith.agent_utils.room import RoomScene, SceneObject
from scenesmith.navigation.bundle_cache import (
    BundlePlacement,
    load_bundles,
    summarize_available_bundles,
)
from scenesmith.navigation.schema import RobotProfile
from scenesmith.navigation.stage2_constraints import (
    Stage2Constraints,
    Stage2NavManifest,
)


def record(oid, parent=None, size=1, x=0, name=None):
    return dict(
        object_id=oid,
        object_type="furniture" if parent is None else "manipuland",
        name=name or oid,
        description=name or oid,
        transform=dict(
            translation=[x, 0, 0 if parent is None else 1], rotation_wxyz=[1, 0, 0, 0]
        ),
        geometry_path=None,
        sdf_path=None,
        image_path=None,
        support_surfaces=[],
        placement_info=None,
        bbox_min=[-size / 2, -size / 2, 0],
        bbox_max=[size / 2, size / 2, 0.2],
        metadata=dict(combo_parent_id=parent, combo_spec_id=oid),
        immutable=False,
        scale_factor=1.0,
    )


def write_bundle(directory, name, size=1, children=(), room_types=None):
    p = directory / name
    p.mkdir(parents=True)
    (p / "assets").mkdir()
    objects = {"root": record("root", size=size)}
    for child in children:
        objects[child["object_id"]] = child
    relations = [
        dict(
            id=oid,
            parent_id=obj["metadata"]["combo_parent_id"],
            relation="floor" if obj["object_type"] == "furniture" else "on_surface",
        )
        for oid, obj in objects.items()
    ]
    manifest = dict(
        root_object_id="root",
        relations=relations,
        category="generic",
        prompt="wood daily kit",
        style="wood",
    )
    if room_types is not None:
        manifest["room_types"] = room_types
    (p / "manifest.json").write_text(json.dumps(manifest))
    (p / "scene_state.json").write_text(json.dumps(dict(objects=objects)))
    return p


def make_scene(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    scene = RoomScene(
        room_geometry=None, scene_dir=tmp_path, room_id="room", room_type="living_room"
    )
    c = Stage2Constraints.__new__(Stage2Constraints)
    c.scene = scene
    c.origin = np.zeros(2)
    c.room = box(-10, -10, 10, 10)
    c.locked = {}
    c.manifest = Stage2NavManifest()
    c.plan = SimpleNamespace(
        robot_profile=RobotProfile(),
        landmark_anchors=[],
        distractor_blacklist=[],
        corridor_keepout_polys=[],
    )
    scene.nav_constraints = c
    return scene


def placement(scene, bundles, monkeypatch, seed=0):
    tool = BundlePlacement(
        scene,
        SimpleNamespace(reachability=SimpleNamespace(robot_width=0.5)),
        bundles,
        seed,
    )
    monkeypatch.setattr(tool, "check_physics", lambda: True)
    monkeypatch.setattr(tool, "check_reachability", lambda: True)
    monkeypatch.setattr(tool, "capture_baseline", lambda: None)
    return tool


def test_recursive_discovery_area_floor_members_and_room_summary(tmp_path):
    write_bundle(
        tmp_path / "batch_a", "large_01", size=2, children=[record("book", "root", 0.1)]
    )
    p = write_bundle(tmp_path / "batch_b", "small_01", room_types=["bedroom"])
    state = json.loads((p / "scene_state.json").read_text())
    chair = record("chair", size=0.5, x=2)
    state["objects"]["chair"] = chair
    (p / "scene_state.json").write_text(json.dumps(state))
    manifest = json.loads((p / "manifest.json").read_text())
    manifest["relations"].append(dict(id="chair", parent_id=None, relation="floor"))
    (p / "manifest.json").write_text(json.dumps(manifest))
    bundles = load_bundles(tmp_path)
    assert len(bundles) == 2
    assert {b["bundle_id"]: b["footprint_area"] for b in bundles} == {
        "batch_a/large_01": 4.0,
        "batch_b/small_01": 1.25,
    }
    assert summarize_available_bundles(bundles, "living_room")[0]["count"] == 1
    assert summarize_available_bundles(bundles, "bedroom")[0]["count"] == 2
    write_bundle(tmp_path / "batch_c", "new_01")
    assert len(load_bundles(tmp_path)) == 3


def test_seeds_vary_equal_size_choices(tmp_path, monkeypatch):
    for i in range(6):
        write_bundle(tmp_path / "cache", f"kit_{i}")
    bundles = load_bundles(tmp_path / "cache")
    selected = []
    for seed in range(5):
        scene = make_scene(tmp_path / f"scene_{seed}")
        tool = placement(scene, bundles, monkeypatch, seed)
        selected.append(tool.place_cached_bundle("generic", 0, 0, 45)["bundle_id"])
    assert len(set(selected)) > 1


def test_large_failure_rolls_back_then_smaller_success_at_same_pose(
    tmp_path, monkeypatch
):
    write_bundle(
        tmp_path / "cache", "large_01", 2, children=[record("cup", "root", 0.1)]
    )
    write_bundle(
        tmp_path / "cache", "small_01", 1, children=[record("cup", "root", 0.1)]
    )
    scene = make_scene(tmp_path / "scene")
    baseline = SceneObject.from_dict(record("existing", x=8))
    scene.objects[baseline.object_id] = baseline
    tool = placement(scene, load_bundles(tmp_path / "cache"), monkeypatch)
    seen = []

    def physics():
        ids = list(scene.objects)
        seen.append(ids)
        if len(seen) == 2:
            assert not any("large_01" in oid for oid in ids)
        return len(seen) == 2

    monkeypatch.setattr(tool, "check_physics", physics)
    result = tool.place_cached_bundle("generic", 2, 3, 45)
    assert result["fit"] and result["bundle_id"] == "small_01" and len(seen) == 2
    assert not any("large_01" in oid for oid in scene.objects)
    root = next(
        o
        for o in scene.objects.values()
        if o.metadata.get("combo_parent_id") is None and o is not baseline
    )
    assert root.metadata["surface_populated"] is True
    np.testing.assert_allclose(root.transform.translation()[:2], [2, 3])
    assert scene.objects["existing"] is baseline
    assert len(list((scene.scene_dir / "cached_bundles").iterdir())) == 1
    scene.nav_constraints.check_restore(scene.to_state_dict())


def test_all_failures_leave_no_objects_files_or_locks(tmp_path, monkeypatch):
    for i in range(6):
        write_bundle(tmp_path / "cache", f"kit_{i}")
    scene = make_scene(tmp_path / "scene")
    tool = placement(scene, load_bundles(tmp_path / "cache"), monkeypatch)
    calls = []

    def physics():
        calls.append(list(scene.objects))
        return False

    monkeypatch.setattr(tool, "check_physics", physics)
    result = tool.place_cached_bundle("generic", 0, 0, 0, max_attempts=3)
    assert result["fit"] is False and result["reason"] == "no_valid_placement"
    assert len(result["attempts"]) == 3
    assert all(a["reason"] == "new_hard_physics_violation" for a in result["attempts"])
    assert len(calls) == 3 and not scene.objects and not scene.nav_constraints.locked
    assert not scene.nav_constraints.manifest.locked_object_ids
    assert not list((scene.scene_dir / "cached_bundles").iterdir())


def test_reachability_failure_rolls_back(tmp_path, monkeypatch):
    write_bundle(tmp_path / "cache", "kit_01")
    scene = make_scene(tmp_path / "scene")
    tool = placement(scene, load_bundles(tmp_path / "cache"), monkeypatch)
    monkeypatch.setattr(tool, "check_reachability", lambda: False)
    assert not tool.place_cached_bundle("generic", 0, 0, 0)["fit"]
    assert not scene.objects


def test_corridor_rejection_reuses_exact_height_slice(tmp_path, monkeypatch):
    write_bundle(tmp_path / "cache", "kit_01")
    scene = make_scene(tmp_path / "scene")
    scene.nav_constraints.plan.corridor_keepout_polys = [
        list(box(-0.2, -5, 0.2, 5).exterior.coords)
    ]
    tool = placement(scene, load_bundles(tmp_path / "cache"), monkeypatch)
    assert not tool.place_cached_bundle("generic", 0, 0, 0)["fit"]
    assert not scene.objects
    assert tool.place_cached_bundle("generic", 3, 0, 0)["fit"]


def test_only_near_blacklisted_child_removed_after_checks(tmp_path, monkeypatch):
    write_bundle(
        tmp_path / "cache",
        "kit_01",
        children=[
            record("near", "root", 0.1, x=1, name="floor lamp"),
            record("far", "root", 0.1, x=4, name="floor lamp"),
            record("cup", "root", 0.1, x=2, name="cup"),
        ],
    )
    scene = make_scene(tmp_path / "scene")
    plan = scene.nav_constraints.plan
    plan.distractor_blacklist = ["floor lamp"]
    plan.landmark_anchors = [SimpleNamespace(room_id="room", position_xy=(0, 0))]
    tool = placement(scene, load_bundles(tmp_path / "cache"), monkeypatch)

    def physics():
        assert any(oid.endswith("__near") for oid in scene.objects)
        return True

    monkeypatch.setattr(tool, "check_physics", physics)
    result = tool.place_cached_bundle("generic", 0, 0, 0)
    assert result["fit"] and len(result["placed_object_ids"]) == 3
    assert len(result["skipped_items"]) == 1 and result["skipped_items"][0][
        "object_id"
    ].endswith("__near")
    assert any(oid.endswith("__far") for oid in scene.objects)
    assert any(oid.endswith("__cup") for oid in scene.objects)
    assert next(
        o for o in scene.objects.values() if o.metadata["combo_parent_id"] is None
    ).metadata["surface_populated"]


def test_loading_error_propagates_and_rolls_back(tmp_path, monkeypatch):
    write_bundle(tmp_path / "cache", "kit_01")
    scene = make_scene(tmp_path / "scene")
    tool = placement(scene, load_bundles(tmp_path / "cache"), monkeypatch)

    def physics():
        raise FileNotFoundError("missing original mesh")

    monkeypatch.setattr(tool, "check_physics", physics)
    with pytest.raises(FileNotFoundError, match="missing original mesh"):
        tool.place_cached_bundle("generic", 0, 0, 0)
    assert not scene.objects and not scene.nav_constraints.locked
    assert not list((scene.scene_dir / "cached_bundles").iterdir())


def test_bad_manifest_not_silently_skipped(tmp_path):
    p = tmp_path / "broken"
    p.mkdir()
    (p / "manifest.json").write_text("broken json")
    with pytest.raises(json.JSONDecodeError):
        load_bundles(tmp_path)


def test_stage5_excludes_populated_surface_even_if_mutable(tmp_path):
    from scenesmith.agent_utils.scene_analyzer import SceneAnalyzer

    scene = make_scene(tmp_path / "scene")
    obj = SceneObject.from_dict(record("support"))
    obj.metadata["surface_populated"] = True
    scene.objects[obj.object_id] = obj
    assert not obj.immutable
    assert (
        SceneAnalyzer.__new__(SceneAnalyzer).analyze_furniture_for_manipulands(
            scene, prompt_enum=None
        )
        == []
    )


def test_tool_has_expected_api(tmp_path):
    tool = BundlePlacement(make_scene(tmp_path), SimpleNamespace(), []).tool()
    assert tool.name == "place_cached_bundle"
    assert set(tool.params_json_schema["properties"]) == {
        "category",
        "x",
        "y",
        "yaw_deg",
        "style_hint",
        "max_attempts",
        "scale_factor",
        "bundle_id",
    }


def test_failed_pose_can_be_retried_with_rotation_and_uniform_scale(
    tmp_path, monkeypatch
):
    import xml.etree.ElementTree as ET

    directory = write_bundle(
        tmp_path / "cache", "kit_01", children=[record("cup", "root", 0.1, x=0.5)]
    )
    source = json.loads((directory / "scene_state.json").read_text())
    source["objects"]["root"]["sdf_path"] = "assets/shared.sdf"
    source["objects"]["cup"]["sdf_path"] = "assets/shared.sdf"
    source["objects"]["root"]["support_surfaces"] = [
        dict(
            surface_id="top",
            bounding_box_min=[-0.5, -0.5, 0],
            bounding_box_max=[0.5, 0.5, 0],
            transform=dict(translation=[0, 0, 1], rotation_wxyz=[1, 0, 0, 0]),
            mesh=dict(
                vertices=[[-0.5, -0.5, 0], [0.5, -0.5, 0], [0, 0.5, 0]],
                faces=[[0, 1, 2]],
            ),
        )
    ]
    source["objects"]["cup"]["placement_info"] = dict(
        parent_surface_id="top",
        position_2d=[0.5, 0],
        rotation_2d=0,
        placement_method="on_surface",
    )
    # Two instances of one asset must not cause double scaling of the SDF.
    sdf = directory / "assets/shared.sdf"
    sdf.write_text(
        '<sdf version="1.7"><model name="test"><link name="body">'
        '<visual name="v"><geometry><box><size>1 1 1</size></box></geometry></visual>'
        "</link></model></sdf>"
    )
    (directory / "scene_state.json").write_text(json.dumps(source))
    scene = make_scene(tmp_path / "scene")
    tool = placement(scene, load_bundles(tmp_path / "cache"), monkeypatch)
    first = tool.place_cached_bundle("generic", 20, 0, 0, max_attempts=1)
    assert not first["fit"] and not scene.objects
    assert first["attempts"][0]["reason"] == "navigation_or_room_bounds"
    result = tool.place_cached_bundle(
        "generic",
        2,
        3,
        90,
        max_attempts=1,
        scale_factor=0.9,
        bundle_id=first["attempts"][0]["bundle_id"],
    )
    assert result["fit"] and result["scale_factor"] == 0.9
    root = next(
        o for o in scene.objects.values() if o.metadata["combo_parent_id"] is None
    )
    cup = next(
        o for o in scene.objects.values() if o.metadata["combo_parent_id"] is not None
    )
    np.testing.assert_allclose(root.transform.translation(), [2, 3, 0])
    np.testing.assert_allclose(cup.transform.translation(), [2, 3.45, 0.9])
    np.testing.assert_allclose(root.bbox_max, [0.45, 0.45, 0.18])
    assert root.scale_factor == 0.9
    np.testing.assert_allclose(
        np.fromstring(ET.parse(root.sdf_path).findtext(".//box/size"), sep=" "),
        [0.9] * 3,
    )
    surface = root.support_surfaces[0]
    np.testing.assert_allclose(surface.transform.translation(), [2, 3, 0.9])
    np.testing.assert_allclose(surface.bounding_box_max, [0.45, 0.45, 0])
    np.testing.assert_allclose(surface.mesh.vertices[0], [-0.45, -0.45, 0])
    np.testing.assert_allclose(cup.placement_info.position_2d, [0.45, 0])
    assert cup.placement_info.parent_surface_id == surface.surface_id
    assert ET.parse(sdf).findtext(".//box/size") == "1 1 1"
    assert json.loads((directory / "scene_state.json").read_text()) == source


def test_prompt_exposes_only_room_categories_and_native_fallback(tmp_path):
    from scenesmith.navigation.stage2_constraints import build_stage2_nav_prompt_block

    write_bundle(tmp_path / "cache", "kit_01", room_types=["living_room"])
    write_bundle(tmp_path / "cache", "kit_02", room_types=["bedroom"])
    plan = SimpleNamespace(
        robot_profile=RobotProfile(),
        anchored_segments=[],
        corridor_keepout_polys=[],
        distractor_blacklist=[],
    )
    text = build_stage2_nav_prompt_block(
        plan,
        "room",
        dict(placed_landmarks=[], placed_blockers=[]),
        room_polygon=box(-5, -5, 5, 5),
        room_origin=(0, 0),
        available_bundles=load_bundles(tmp_path / "cache"),
        room_type="living_room",
    )
    assert "place_cached_bundle" in text and "fit=false" in text
    assert '"category":"generic","count":1' in text
    assert "room-local" in text
    assert "normal whole-room design" in text and "scale_factor" in text
    assert "revise_cached_bundle" in text and "remove_cached_bundle" in text


def test_accepted_group_can_be_revised_or_removed_during_critique(
    tmp_path, monkeypatch
):
    write_bundle(tmp_path / "cache", "kit_01", children=[record("cup", "root", 0.1)])
    write_bundle(tmp_path / "cache", "kit_02", children=[record("vase", "root", 0.1)])
    scene = make_scene(tmp_path / "scene")
    tool = placement(scene, load_bundles(tmp_path / "cache"), monkeypatch)
    first = tool.place_cached_bundle("generic", 0, 0, 0, bundle_id="kit_01")
    old_ids = set(first["placed_object_ids"])
    old_assets = {obj.sdf_path for obj in scene.objects.values()}
    state_before = scene.to_state_dict()
    locks_before = deepcopy(scene.nav_constraints.locked)
    manifest_before = list(scene.nav_constraints.manifest.locked_object_ids)

    failed = tool.revise_cached_bundle(first["root_object_id"], 20, 0, 0)
    assert not failed["fit"]
    assert scene.to_state_dict() == state_before
    assert scene.nav_constraints.locked == locks_before
    assert scene.nav_constraints.manifest.locked_object_ids == manifest_before
    revised = tool.revise_cached_bundle(first["root_object_id"], 2, 3, 90)
    assert revised["fit"] and not old_ids.intersection(scene.objects)
    np.testing.assert_allclose(
        scene.objects[revised["root_object_id"]].transform.translation(), [2, 3, 0]
    )
    assert old_assets == {obj.sdf_path for obj in scene.objects.values()}
    # Old copied files are retained for the native best-scene checkpoints.
    assert len(list((scene.scene_dir / "cached_bundles").iterdir())) == 2
    scene.nav_constraints.check_restore(scene.to_state_dict())
    scene.restore_from_state_dict(state_before)
    assert set(scene.objects) == old_ids
    assert set(scene.nav_constraints.locked) == old_ids
    assert set(scene.nav_constraints.manifest.locked_object_ids) == old_ids
    partial = deepcopy(state_before)
    del partial["objects"][
        next(oid for oid in old_ids if oid != first["root_object_id"])
    ]
    with pytest.raises(ValueError, match="locked cached bundle"):
        scene.restore_from_state_dict(partial)
    modified = deepcopy(state_before)
    modified["objects"][first["root_object_id"]]["transform"]["translation"][0] += 0.2
    with pytest.raises(ValueError, match="locked cached bundle"):
        scene.restore_from_state_dict(modified)
    swapped = tool.revise_cached_bundle(
        first["root_object_id"], 2, 3, 90, bundle_id="kit_02"
    )
    assert swapped["fit"] and swapped["bundle_id"] == "kit_02"
    assert set(scene.objects) == set(swapped["placed_object_ids"])
    tool.remove_cached_bundle(swapped["root_object_id"])
    assert not scene.objects and not scene.nav_constraints.locked
    assert not scene.nav_constraints.manifest.locked_object_ids


def test_group_tools_exposed_and_navigation_locks_not_editable(tmp_path, monkeypatch):
    write_bundle(tmp_path / "cache", "kit_01")
    scene = make_scene(tmp_path / "scene")
    tool = placement(scene, load_bundles(tmp_path / "cache"), monkeypatch)
    assert {t.name for t in tool.tools()} == {
        "place_cached_bundle",
        "revise_cached_bundle",
        "remove_cached_bundle",
    }
    result = tool.place_cached_bundle("generic", 0, 0, 0)
    root = scene.objects[result["root_object_id"]]
    root.metadata["nav_locked"] = True
    before = scene.to_state_dict()
    with pytest.raises(ValueError, match="locked navigation"):
        tool.remove_cached_bundle(root.object_id)
    with pytest.raises(ValueError, match="locked navigation"):
        tool.revise_cached_bundle(root.object_id, 1, 2, 30)
    assert scene.to_state_dict() == before


def test_tool_does_not_hide_asset_loading_exception(tmp_path, monkeypatch):
    import asyncio

    from scenesmith.navigation.bundle_cache import BundlePlacement

    placement = BundlePlacement(make_scene(tmp_path), SimpleNamespace(), [])

    def fail(*args):
        raise FileNotFoundError("missing mesh")

    monkeypatch.setattr(placement, "place_cached_bundle", fail)
    tool = placement.tool()
    with pytest.raises(FileNotFoundError, match="missing mesh"):
        asyncio.run(
            tool.on_invoke_tool(
                None,
                json.dumps(
                    dict(
                        category="generic",
                        x=0,
                        y=0,
                        yaw_deg=0,
                        style_hint=None,
                        max_attempts=5,
                    )
                ),
            )
        )


def test_native_validators_are_used_without_rendering(tmp_path, monkeypatch):
    from scenesmith.agent_utils import physics_tools, reachability

    scene = make_scene(tmp_path)
    cfg = SimpleNamespace(reachability=SimpleNamespace(robot_width=0.65))
    placement = BundlePlacement(scene, cfg, [])
    seen = []

    def physics(actual_scene, actual_cfg, return_details=False):
        assert actual_scene is scene and actual_cfg is cfg
        assert return_details
        seen.append("physics")
        return {}

    def reachable(scene, robot_width):
        assert robot_width == 0.65
        seen.append("reachability")
        return SimpleNamespace(is_fully_reachable=True)

    monkeypatch.setattr(physics_tools, "check_physics_violations", physics)
    monkeypatch.setattr(reachability, "compute_reachability", reachable)
    assert placement.check_physics() and placement.check_reachability()
    assert seen == ["physics", "reachability"]


@pytest.mark.parametrize(
    "new_issue",
    [None, "window_violations", "collisions", "door_violations", "deeper_collision"],
)
def test_native_trial_only_rejects_new_hard_issues(tmp_path, monkeypatch, new_issue):
    from scenesmith.agent_utils import physics_tools, reachability
    from scenesmith.agent_utils.physics_validation import CollisionPair

    write_bundle(tmp_path / "cache", "kit_01")
    scene = make_scene(tmp_path / "scene")
    tool = BundlePlacement(
        scene,
        SimpleNamespace(reachability=SimpleNamespace(robot_width=0.5)),
        load_bundles(tmp_path / "cache"),
    )
    calls = []

    def physics(actual_scene, cfg, return_details=False):
        assert return_details
        ids = list(actual_scene.objects)
        calls.append(ids)
        # This pre-existing collision and window warning belong to old objects.
        old = CollisionPair("old_a", "old_a", "old_b", "old_b", 0.005)
        details = {"collisions": [old], "window_violations": [old]}
        if ids and new_issue == "deeper_collision":
            old.penetration_depth = 0.02
        elif ids and new_issue:
            details.setdefault(new_issue, []).append(
                CollisionPair("new", str(ids[0]), "old_b", "old_b", 0.01)
            )
        return details

    monkeypatch.setattr(physics_tools, "check_physics_violations", physics)
    monkeypatch.setattr(
        reachability,
        "compute_reachability",
        lambda *args: SimpleNamespace(
            is_fully_reachable=True,
            num_disconnected_regions=1,
            blocking_furniture_ids=[],
        ),
    )
    result = tool.place_cached_bundle("generic", 0, 0, 0)
    expected = new_issue in (None, "window_violations")
    assert result["fit"] is expected
    assert calls[0] == [] and len(calls) == 2  # Baseline precedes temporary insertion.
    assert bool(scene.objects) is expected
    if not expected:
        assert not scene.nav_constraints.locked
        assert not list((scene.scene_dir / "cached_bundles").iterdir())


@pytest.mark.parametrize(
    "regions,blockers,expected",
    [
        (2, ["old"], True),
        (3, ["old"], False),
        (2, ["old", "new"], False),
        (0, [], False),
        (1, [], True),
    ],
)
def test_reachability_ignores_old_blockage_but_rejects_new(
    tmp_path, monkeypatch, regions, blockers, expected
):
    tool = BundlePlacement(make_scene(tmp_path), SimpleNamespace(), [])
    tool._reachability_baseline = (2, {"old"})
    monkeypatch.setattr(
        tool,
        "_reachability",
        lambda: SimpleNamespace(
            is_fully_reachable=regions == 1,
            num_disconnected_regions=regions,
            blocking_furniture_ids=blockers,
        ),
    )
    assert tool.check_reachability() is expected


def test_recreated_tool_keeps_preexisting_bundle_assets_and_ids(tmp_path, monkeypatch):
    write_bundle(tmp_path / "cache", "kit_01")
    bundles = load_bundles(tmp_path / "cache")
    scene = make_scene(tmp_path / "scene")
    first = placement(scene, bundles, monkeypatch).place_cached_bundle(
        "generic", 0, 0, 0
    )
    before = scene.to_state_dict()["objects"]
    second = placement(scene, bundles, monkeypatch).place_cached_bundle(
        "generic", 3, 0, 0
    )
    assert first["fit"] and second["fit"]
    assert set(first["placed_object_ids"]).isdisjoint(second["placed_object_ids"])
    assert all(
        scene.to_state_dict()["objects"][oid] == value for oid, value in before.items()
    )
    assert len(list((scene.scene_dir / "cached_bundles").iterdir())) == 2
