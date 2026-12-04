"""Fast Stage 5 contracts; no model requests, downloads, rendering or simulation."""

import json
import threading
import time

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import bpy  # noqa: F401
import numpy as np
import pytest

from shapely.geometry import box

from scenesmith.agent_utils.room import RoomScene, SceneObject
from scenesmith.asset_combos import ComboRecipe, PlacementPlan, pose_matrix
from scenesmith.navigation import stage5_combos as fast
from scenesmith.navigation.schema import RobotProfile
from scenesmith.navigation.stage35_constraints import FinalNavigationConstraints


def record(oid, x=0, z=0, kind="furniture"):
    return dict(
        object_id=oid,
        object_type=kind,
        name=oid,
        description=oid,
        transform=dict(translation=[x, 0, z], rotation_wxyz=[1, 0, 0, 0]),
        bbox_min=[-0.5, -0.5, 0],
        bbox_max=[0.5, 0.5, 0.8],
        geometry_path=None,
        sdf_path=None,
        image_path=None,
        support_surfaces=[],
        placement_info=None,
        metadata={},
        immutable=False,
        scale_factor=1,
    )


def recipe():
    return ComboRecipe.model_validate(
        dict(
            title="small",
            style="daily",
            root_id="table",
            members=[
                dict(
                    id="table",
                    asset_query="table",
                    category="furniture",
                    dimensions_m=[1, 1, 0.8],
                    relation="floor",
                ),
                dict(
                    id="cup",
                    asset_query="cup",
                    category="manipuland",
                    dimensions_m=[0.1, 0.1, 0.1],
                    parent="table",
                ),
            ],
        )
    )


def test_prompt_inventory_and_blank_entries_skip(tmp_path):
    table = record("table")
    filled = record("filled")
    filled["metadata"]["surface_populated"] = True
    state = dict(
        rooms={
            "living": dict(
                objects={
                    "table": table,
                    "filled": filled,
                    "floor": record("floor", kind="floor"),
                }
            )
        }
    )
    (tmp_path / "scene_state.json").write_text(json.dumps(state))
    output = tmp_path / "prompts.json"
    entries = fast.write_furniture_prompts(tmp_path, output)
    assert len(entries) == 1 and entries[0]["object_id"] == "table"
    assert fast.load_furniture_prompts(output) == {}
    entries[0]["prompt"] = "放一个杯子"
    output.write_text(json.dumps(entries))
    assert fast.load_furniture_prompts(output) == {("living", "table"): "放一个杯子"}


def test_recipe_cannot_regenerate_furniture_or_add_floor_items():
    value = recipe()
    fast.validate_small_object_recipe(value)
    value.members[1].category = "furniture"
    with pytest.raises(ValueError, match="existing furniture"):
        fast.validate_small_object_recipe(value)


def test_tree_maps_to_existing_rotated_root_and_preserves_surface_ids():
    root = record("real_table", x=2)
    root["transform"]["rotation_wxyz"] = [np.sqrt(0.5), 0, 0, np.sqrt(0.5)]
    root["support_surfaces"] = [dict(surface_id="original_surface")]
    generated = record("table_000")
    generated["support_surfaces"] = [
        dict(
            surface_id="table_000__original_surface",
            transform=dict(translation=[0, 0, 0.8], rotation_wxyz=[1, 0, 0, 0]),
        )
    ]
    child = record("cup_000", x=0.2, z=0.8, kind="manipuland")
    child["metadata"]["combo_parent_id"] = "table_000"
    child["placement_info"] = dict(
        parent_surface_id="table_000__original_surface",
        position_2d=[0.2, 0],
        rotation_2d=0,
        placement_method="prompt_combo",
    )
    before = deepcopy(root)
    result = fast.remap_placed_tree(
        {"table_000": generated, "cup_000": child}, "table_000", root, "unique__"
    )
    assert root == before and len(result["objects"]) == 1
    placed = result["objects"][0]
    np.testing.assert_allclose(pose_matrix(placed["transform"])[:3, 3], [2, 0.2, 0.8])
    assert placed["metadata"]["stage5_parent_id"] == "real_table"
    assert placed["placement_info"]["parent_surface_id"] == "original_surface"
    assert result["support_surfaces"][0]["surface_id"] == "original_surface"


def make_scene(tmp_path):
    scene = RoomScene(room_geometry=None, scene_dir=tmp_path, room_id="room")
    scene.objects["table"] = SceneObject.from_dict(record("table"))
    context = FinalNavigationConstraints.__new__(FinalNavigationConstraints)
    context.scene, context.origin, context.room, context.locked = (
        scene,
        np.zeros(2),
        box(-5, -5, 5, 5),
        {},
    )
    context.plan = SimpleNamespace(
        robot_profile=RobotProfile(),
        corridor_keepout_polys=[],
        landmark_anchors=[],
        distractor_blacklist=[],
    )
    scene.nav_constraints = context
    return scene


def child(oid, x=0, z=0.8, parent="table"):
    obj = record(oid, x=x, z=z, kind="manipuland")
    obj["bbox_min"], obj["bbox_max"] = [-0.05, -0.05, 0], [0.05, 0.05, 0.1]
    obj["metadata"].update(stage5_parent_id=parent, stage5_support_id="table")
    return obj


def test_merge_checks_other_furniture_jobs_and_preserves_parent(tmp_path):
    scene = make_scene(tmp_path)
    root_before = scene.objects["table"].transform.GetAsMatrix4().copy()
    results = [
        dict(support_object_id="table", support_surfaces=[], objects=[child("first")]),
        dict(
            support_object_id="table",
            support_surfaces=[],
            objects=[child("second"), child("descendant", parent="second")],
        ),
    ]
    report = fast.merge_results(scene, results)
    assert report["placed_object_ids"] == ["first"]
    assert [r["reason"] for r in report["skipped_items"]] == [
        "overlap_with_scene",
        "removed_support",
    ]
    np.testing.assert_array_equal(
        scene.objects["table"].transform.GetAsMatrix4(), root_before
    )


def test_merge_retains_exact_corridor_height_slice(tmp_path):
    scene = make_scene(tmp_path)
    scene.nav_constraints.plan.corridor_keepout_polys = [
        list(box(-1, -1, 1, 1).exterior.coords)
    ]
    results = [
        dict(
            support_object_id="table",
            support_surfaces=[],
            objects=[child("low", z=0.1), child("high", z=0.8)],
        )
    ]
    report = fast.merge_results(scene, results)
    assert report["placed_object_ids"] == ["high"]
    assert "corridor" in report["skipped_items"][0]["reason"]


def test_subprocess_jobs_are_concurrent_and_results_stay_in_input_order(
    tmp_path, monkeypatch
):
    active = 0
    peak = 0
    lock = threading.Lock()

    def run(command, **kwargs):
        nonlocal active, peak
        spec = json.loads(Path(command[-1]).read_text())
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        assert kwargs["check"] and kwargs["env"]["OMP_NUM_THREADS"] == "1"
        (Path(spec["out_dir"]) / "result.json").write_text(
            json.dumps(dict(id=spec["id"]))
        )
        with lock:
            active -= 1

    monkeypatch.setattr(fast.subprocess, "run", run)
    specs = [dict(id=i, out_dir=str(tmp_path / str(i))) for i in range(4)]
    assert [r["id"] for r in fast.run_jobs(specs, 2)] == list(range(4))
    assert peak == 2


def test_worker_reuses_real_root_instead_of_retrieving_it(tmp_path, monkeypatch):
    root = record("fixed", x=2)
    surfaces = [
        dict(
            surface_id="local_top",
            bounding_box_min=[-0.5, -0.5, 0],
            bounding_box_max=[0.5, 0.5, 1],
            transform=dict(translation=[0, 0, 0.8], rotation_wxyz=[1, 0, 0, 0]),
            mesh=dict(
                vertices=[
                    [-0.5, -0.5, 0],
                    [0.5, -0.5, 0],
                    [0.5, 0.5, 0],
                    [-0.5, 0.5, 0],
                ],
                faces=[[0, 1, 2], [0, 2, 3]],
            ),
        )
    ]
    from scenesmith.agent_utils import room

    def extract(scene, obj, cfg):
        obj.support_surfaces = SceneObject.from_dict(
            {**obj.to_dict(), "support_surfaces": surfaces}
        ).support_surfaces
        return obj.support_surfaces

    monkeypatch.setattr(room, "extract_and_propagate_support_surfaces", extract)
    monkeypatch.setattr(fast, "LanguageModel", lambda *args: SimpleNamespace(calls=2))
    monkeypatch.setattr(fast, "plan_small_object_recipe", lambda *args: recipe())

    def retrieve(r, out, model, workers, fixed_templates):
        assert set(fixed_templates) == {"table"}
        templates = dict(fixed_templates)
        templates["cup"] = child("cup", z=0)
        return templates

    monkeypatch.setattr(fast, "retrieve_templates", retrieve)
    monkeypatch.setattr(
        fast,
        "plan_placements",
        lambda *args: PlacementPlan.model_validate(
            dict(placements=[dict(id="cup_000", surface_index=0, xy=[0, 0], yaw_deg=0)])
        ),
    )
    result = fast.run_worker(
        dict(
            root=root,
            prompt="一个杯子",
            model="fake",
            asset_workers=2,
            prefix="task__",
            out_dir=str(tmp_path),
        )
    )
    assert result["support_object_id"] == "fixed" and len(result["objects"]) == 1
    assert result["objects"][0]["object_type"] == "manipuland"
    assert result["objects"][0]["transform"]["translation"][0] == pytest.approx(2)


def test_template_retrieval_skips_fixed_furniture_and_reuses_its_surfaces(
    tmp_path, monkeypatch
):
    from scenesmith import asset_combos
    from scenesmith.agent_utils import sam3d_objects

    root = record("fixed")
    root["support_surfaces"] = [dict(surface_id="already_extracted")]
    selected = []

    class Library:
        rows = []

        def __init__(self, cfg):
            pass

        def select(self, query, category, dimensions, model, model_name):
            selected.append((query, category))
            return dict(object_uid="cup-model")

        def copy_to(self, row, directory, dimensions):
            return (
                directory / "cup.sdf",
                directory / "cup.gltf",
                np.zeros(3),
                np.ones(3) * 0.1,
                1,
            )

    monkeypatch.setattr(sam3d_objects, "Sam3DObjects", Library)
    templates = asset_combos.retrieve_templates(
        recipe(),
        tmp_path,
        SimpleNamespace(model="fake"),
        2,
        fixed_templates={"table": root},
    )
    assert selected == [("cup", "manipuland")]
    assert templates["table"] == root
    assert templates["table"] is not root


def test_agent_schedules_only_requested_furniture_and_writes_report(
    tmp_path, monkeypatch
):
    import asyncio

    from scenesmith.navigation import stage35_constraints

    scene = make_scene(tmp_path)
    prompts = tmp_path / "prompts.json"
    prompts.write_text(
        json.dumps([dict(room_id="room", object_id="table", prompt="一个杯子")])
    )
    agent = fast.ComboManipulandAgent(
        SimpleNamespace(), SimpleNamespace(output_dir=tmp_path), prompts, jobs=2
    )
    monkeypatch.setattr(stage35_constraints, "prepare_navigation", lambda *args: None)
    captured = []

    def run(specs, jobs):
        captured.extend(specs)
        assert jobs == 2
        return [
            dict(
                support_object_id="table",
                support_surfaces=[],
                objects=[child("cup")],
                seconds=1,
                model_calls=2,
            )
        ]

    monkeypatch.setattr(fast, "run_jobs", run)
    asyncio.run(
        agent.add_manipulands(
            scene,
            scene.nav_constraints.plan,
            None,
            SimpleNamespace(placed_landmarks=[]),
        )
    )
    assert len(captured) == 1 and captured[0]["prompt"] == "一个杯子"
    assert captured[0]["root"]["object_id"] == "table"
    report = json.loads((tmp_path / "combo_stage5_summary.json").read_text())
    assert report["placed_object_ids"] == ["cup"] and report["furniture_count"] == 1


@pytest.mark.parametrize("name", ["bookcase", "sofa", "coffee_table", "sideboard"])
def test_small_object_planner_injects_fixed_root_when_model_only_returns_children(name):
    root = record(name)
    original = deepcopy(root)
    responses = []

    class Model:
        def json(self, system, context):
            responses.append((system, json.loads(context)))
            return dict(
                title="decor",
                style="warm",
                members=[
                    dict(
                        id="books",
                        asset_query="books",
                        dimensions_m=[0.1, 0.15, 0.2],
                        count=2,
                        parent="existing_support",
                    ),
                    dict(
                        id="ornament",
                        asset_query="small ornament",
                        dimensions_m=[0.05, 0.05, 0.05],
                        parent="books",
                    ),
                ],
            )

    result = fast.plan_small_object_recipe(root, "放两本书和小摆件", Model())
    assert root == original
    assert len(responses) == 1
    assert "do not return the furniture or root_id" in responses[0][0]
    assert responses[0][1]["existing_support"]["name"] == name
    assert result.root_id == "existing_support"
    parent = result.members[0]
    assert parent.category == "furniture" and parent.parent is None
    assert parent.relation == "floor" and parent.count == 1
    assert parent.dimensions_m == (1, 1, 0.8)
    assert len(result.instances()) == 5  # Root, two books, one ornament per book.
    fast.validate_small_object_recipe(result)


@pytest.mark.parametrize(
    "member",
    [
        dict(id="chair", category="furniture"),
        dict(id="cup", relation="floor"),
        dict(id="cup", parent="missing"),
        dict(id="existing_support"),
    ],
)
def test_small_object_planner_rejects_invalid_children(member):
    data = dict(id="cup", asset_query="cup", dimensions_m=[0.1, 0.1, 0.1])
    data.update(member)
    model = SimpleNamespace(
        json=lambda *args: dict(title="test", style="warm", members=[data])
    )
    with pytest.raises(ValueError):
        fast.plan_small_object_recipe(record("table"), "放一个杯子", model)
