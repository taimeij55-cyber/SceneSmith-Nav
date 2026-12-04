"""Offline single-agent/parallel-worker acceptance, including deterministic repair."""

import json
import threading
import time

from copy import deepcopy

import numpy as np
import pytest

from shapely.geometry import Polygon

from scenesmith.navigation.corridor_anchor import AnchoredNavPlan
from scenesmith.navigation.schema import RobotProfile
from scenesmith.navigation.stage2_constraints import Stage2NavManifest
from scenesmith.navigation.stage5_parallel import (
    ItemPlan,
    ParallelEngine,
    SurfacePlan,
    fit_candidate,
    load_stage5_tasks,
    populate_worker,
    run_parallel_stage5,
)
from scenesmith.navigation.stage5_tasks import export_stage4_furniture_manifest


def obj(oid, x, kind="furniture", z=0, locked=False):
    return dict(
        object_id=oid,
        object_type=kind,
        name=oid,
        description=oid,
        transform=dict(translation=[x, 0, z], rotation_wxyz=[1, 0, 0, 0]),
        bbox_min=[-0.5, -0.5, 0],
        bbox_max=[0.5, 0.5, 0.8],
        support_surfaces=[],
        metadata=dict(nav_locked=True) if locked else {},
        immutable=locked,
        geometry_path=None,
        sdf_path=None,
        image_path=None,
        placement_info=None,
        scale_factor=1,
    )


def surface(x=0, size=(1, 1), height=0.7):
    a, b = size[0] / 2, size[1] / 2
    return dict(
        surface_id="top",
        transform=dict(translation=[x, 0, 0.8], rotation_wxyz=[1, 0, 0, 0]),
        bounding_box_min=[-a, -b, 0],
        bounding_box_max=[a, b, height],
        mesh=dict(
            vertices=[[-a, -b, 0], [a, -b, 0], [a, b, 0], [-a, b, 0]],
            faces=[[0, 1, 2], [0, 2, 3]],
        ),
    )


def inputs(tmp_path, count=4):
    objects = {}
    for i in range(count):
        record = obj(f"table{i}", -6 + i * 4)
        record["support_surfaces"] = [surface(-6 + i * 4)]
        objects[record["object_id"]] = record
    state = dict(
        layout=dict(
            rooms=[dict(id="room", type="living_room")],
            placed_rooms=[
                dict(room_id="room", position=[0, 0], width=20, depth=20, walls=[])
            ],
        ),
        rooms=dict(room=dict(objects=objects, text_description="daily room")),
    )
    plan = AnchoredNavPlan(
        instruction="walk",
        robot_profile=RobotProfile(),
        room_id_map={"r": "room"},
        start_pose=(1, 1, 0),
        anchored_segments=[],
        corridor_keepout_polys=[],
        blocking_zones=[],
        landmark_anchors=[
            dict(
                id="lm",
                role="target",
                room_id="room",
                asset_query="plant",
                placement_level="floor",
                support_asset_query=None,
                position_xy=[4, 10],
                yaw_deg=0,
                anchor_seg_id=0,
            )
        ],
        distractor_blacklist=["plant"],
    )
    sp, pp, tp = (
        tmp_path / "scene_state.json",
        tmp_path / "anchored_plan.json",
        tmp_path / "stage5_furniture_manifest.json",
    )
    sp.write_text(json.dumps(state))
    pp.write_text(plan.model_dump_json())
    (tmp_path / "stage2_manifest.json").write_text(
        Stage2NavManifest().model_dump_json()
    )
    manifest = export_stage4_furniture_manifest(sp, pp, tp)
    return state, plan, manifest, sp, pp, tp


def write_task_files(path, settings):
    machine = deepcopy(settings)
    prompts_path = path.parent / "stage5_prompts.json"
    editable = json.loads(prompts_path.read_text())
    for task in machine["tasks"]:
        if "prompt" in task:
            editable["prompts"][task["furniture_id"]]["prompt"] = task.pop("prompt")
    path.write_text(json.dumps(machine))
    prompts_path.write_text(json.dumps(editable))


class Retriever:
    def __init__(self, candidates=None, delay=0):
        self.candidates = candidates or [candidate()]
        self.delay = delay
        self.calls = []
        self.lock = threading.Lock()

    def search(self, query, size, top_k):
        time.sleep(self.delay)
        with self.lock:
            self.calls.append((query, size, top_k))
        return self.candidates

    def materialize(self, c, destination, scale):
        return dict(geometry_path=None, sdf_path=None, metadata={}, scale_factor=scale)


def candidate(size=(0.1, 0.1, 0.1), name="cup"):
    return dict(
        bbox_min=[-size[0] / 2, -size[1] / 2, 0],
        bbox_max=[size[0] / 2, size[1] / 2, size[2]],
        name=name,
        description=name,
    )


def item(query="cup", size=(0.1, 0.1, 0.1), xy=(0, 0)):
    return ItemPlan(
        asset_query=query, target_size_xyz=size, surface_id="top", local_xy=xy
    )


def local_task(size=(1, 1), height=1):
    raw = surface(size=size, height=height)
    return dict(
        furniture_id="table",
        room_id="room",
        prompt="cup",
        forbidden_queries=[],
        surfaces=[
            dict(
                surface_id="top",
                polygon_xy=[v[:2] for v in raw["mesh"]["vertices"]],
                surface_size_xy=list(size),
                surface_z=0.8,
                max_height_m=height,
                surface_world_pose=raw["transform"],
                occupied_footprints=[],
                source_surface=raw,
            )
        ],
    )


def test_manifest_has_surfaces_empty_prompts_and_near_landmark_queries(tmp_path):
    state, plan, manifest, sp, pp, tp = inputs(tmp_path)
    locked = obj("locked_cup", -5.8, kind="manipuland", z=0.8, locked=True)
    locked["bbox_min"], locked["bbox_max"] = [-0.05, -0.05, 0], [0.05, 0.05, 0.1]
    state["rooms"]["room"]["objects"]["locked_cup"] = locked
    sp.write_text(json.dumps(state))
    manifest = export_stage4_furniture_manifest(sp, pp, tp)
    assert manifest["retrieval_top_k"] == 16
    assert len(manifest["tasks"]) == 4
    assert all("prompt" not in t for t in manifest["tasks"])
    editable = json.loads((tmp_path / "stage5_prompts.json").read_text())
    assert set(editable) == {"room_style", "prompts"}
    assert set(editable["prompts"]) == {t["furniture_id"] for t in manifest["tasks"]}
    assert all(
        set(entry) == {"info", "prompt"} and entry["prompt"] == ""
        for entry in editable["prompts"].values()
    )
    assert editable["prompts"]["table0"]["info"] == "room | table0 | 1.00x1.00m"
    assert "surface_size_xy" not in json.dumps(editable)
    assert "polygon_xy" not in json.dumps(editable)
    assert "mesh" not in json.dumps(editable)
    assert set(manifest) == {"max_workers", "max_rounds", "retrieval_top_k", "tasks"}
    assert manifest == json.loads(tp.read_text())
    assert manifest["tasks"][0]["surfaces"][0]["source_surface"]["mesh"]
    first, last = manifest["tasks"][0], manifest["tasks"][-1]
    assert first["forbidden_queries"] == ["plant"] and last["forbidden_queries"] == []
    s = first["surfaces"][0]
    assert s["surface_size_xy"] == [1, 1] and s["surface_z"] == 0.8
    assert s["max_height_m"] == 0.7
    assert s["occupied_footprints"][0]["nav_locked"]
    assert s["occupied_footprints"][0]["local_bbox_xy"] == pytest.approx(
        [0.15, -0.05, 0.25, 0.05]
    )
    assert first["world_pose"]["translation"] == [4, 10, 0]


def finalize(state, plan, manifest, output, new_ids, cfg):
    (output / "scene_state.json").write_text(json.dumps(state))
    return state, {"passed": True}, []


def test_four_workers_parallel_and_world_pose_conversion(tmp_path):
    state, plan, manifest, sp, pp, tp = inputs(tmp_path)
    for task in manifest["tasks"]:
        task["prompt"] = "一个杯子"
    manifest["max_workers"], manifest["max_rounds"] = 4, 1
    write_task_files(tp, manifest)
    retriever = Retriever(delay=0.15)

    def planner(tasks, feedback, tool):
        tool(
            [
                SurfacePlan(
                    room_id=t["room_id"],
                    furniture_id=t["furniture_id"],
                    items=[item(xy=(0.2, 0.1))],
                )
                for t in tasks
            ]
        )

    result = run_parallel_stage5(
        sp,
        pp,
        tp,
        tmp_path / "stage5_prompts.json",
        retriever=retriever,
        planner=planner,
        finalizer=finalize,
    )
    assert len(result.placed_items) == 4
    assert result.timing["parallel_wall_sec"] < result.timing["worker_sum_sec"] * 0.65
    assert result.timing["parallel_speedup"] > 1.5
    assert result.placed_items[0]["position_xyz"] == pytest.approx([4.2, 10.1, 0.801])
    saved = json.loads(sp.read_text())["rooms"]["room"]["objects"]
    p = saved[result.placed_items[0]["object_id"]]
    assert p["transform"]["translation"] == pytest.approx([-5.8, 0.1, 0.801])
    assert all(call[2] == 16 for call in retriever.calls)
    timing = json.loads((tmp_path / "stage5_timing.json").read_text())
    assert (
        set(
            [
                "llm_plan_sec",
                "parallel_wall_sec",
                "worker_sum_sec",
                "parallel_speedup",
                "merge_and_settle_sec",
                "total_stage5_sec",
                "top_k_rank_distribution",
                "furniture_timings",
            ]
        )
        <= timing.keys()
    )
    assert timing["top_k_rank_distribution"] == {"1": 4}
    assert all(timing[k] >= 0 for k in timing if k.endswith("_sec"))


def test_blank_prompts_never_schedule_workers_or_agent(tmp_path):
    *_, sp, pp, tp = inputs(tmp_path)
    retriever = Retriever()
    result = run_parallel_stage5(
        sp,
        pp,
        tp,
        tmp_path / "stage5_prompts.json",
        retriever=retriever,
        planner=lambda *a: pytest.fail("No nonempty prompts"),
        finalizer=finalize,
    )
    assert result.placed_items == [] and retriever.calls == []
    assert result.timing["parallel_wall_sec"] == 0


def test_big_first_spiral_and_rotation(tmp_path):
    task = local_task()
    plan = SurfacePlan(
        room_id="room",
        furniture_id="table",
        items=[item("small", (0.1, 0.1, 0.1)), item("large", (0.4, 0.4, 0.1))],
    )

    class Sized(Retriever):
        def search(self, query, size, top_k):
            self.calls.append(query)
            return [candidate(size, query)]

    retrieval = Sized()
    result = populate_worker(task, plan, retrieval, 16, tmp_path)
    assert retrieval.calls == ["large", "small"]
    assert len(result["placed_items"]) == 2
    assert result["placed_items"][1]["local_xy"] != [0, 0]
    a, b = [Polygon(p["footprint_xy"]) for p in result["placed_items"]]
    assert a.intersection(b).area == 0
    # Requested position near the edge must be repaired inside 3cm margin.
    edge = fit_candidate(
        candidate((0.2, 0.2, 0.1)), item(xy=(0.48, 0)), task["surfaces"][0], [], 1
    )
    assert edge is not None and edge["local_xy"][0] < 0.48
    narrow = local_task(size=(0.8, 0.3))
    fit = fit_candidate(
        candidate((0.2, 0.6, 0.1)), item(), narrow["surfaces"][0], [], 1
    )
    assert fit["local_yaw_deg"] == 90


def test_top_five_candidate_and_single_item_skip(tmp_path):
    task = local_task()
    retrieval = Retriever([candidate((0.1, 0.1, 2)) for _ in range(4)] + [candidate()])
    plan = SurfacePlan(room_id="room", furniture_id="table", items=[item()])
    result = populate_worker(task, plan, retrieval, 16, tmp_path)
    assert result["placed_items"][0]["top_k_rank"] == 5

    class Mixed(Retriever):
        def search(self, query, size, top_k):
            return [candidate((0.1, 0.1, 2))] * 16 if query == "bad" else [candidate()]

    plan.items = [item("bad", (0.2, 0.2, 0.2)), item("good")]
    result = populate_worker(task, plan, Mixed(), 16, tmp_path)
    assert len(result["placed_items"]) == 1
    assert result["skipped_items"][0]["asset_query"] == "bad"
    assert result["skipped_items"][0]["reason"] == "no_valid_candidate_placement"


def test_uniform_shrink_and_height_limit(tmp_path):
    task = local_task()
    plan = SurfacePlan(room_id="room", furniture_id="table", items=[item()])
    result = populate_worker(
        task, plan, Retriever([candidate((0.97, 0.97, 0.1))]), 16, tmp_path
    )
    assert result["placed_items"][0]["scale"] == 0.85
    result = populate_worker(
        task, plan, Retriever([candidate((0.2, 0.2, 1.1))]), 16, tmp_path
    )
    assert 0.85 <= result["placed_items"][0]["scale"] < 1
    assert result["placed_items"][0]["bbox_max"][2] <= 1


def test_forbidden_query_skips_before_retrieval(tmp_path):
    task = local_task()
    task["forbidden_queries"] = ["plant"]
    plan = SurfacePlan(
        room_id="room", furniture_id="table", items=[item("potted plant"), item("cup")]
    )
    retrieval = Retriever()
    result = populate_worker(task, plan, retrieval, 16, tmp_path)
    assert len(result["placed_items"]) == 1 and len(retrieval.calls) == 1
    assert result["skipped_items"][0]["reason"] == "landmark_1.5m_conflict"


def test_worker_does_not_swallow_retrieval_errors(tmp_path):
    class Broken(Retriever):
        def search(self, *args):
            raise OSError("broken asset index")

    with pytest.raises(OSError, match="broken asset index"):
        populate_worker(
            local_task(),
            SurfacePlan(room_id="room", furniture_id="table", items=[item()]),
            Broken(),
            16,
            tmp_path,
        )


def test_one_supplementary_round_preserves_success(tmp_path):
    state, plan, manifest, sp, pp, tp = inputs(tmp_path, 1)
    manifest["tasks"][0]["prompt"] = "杯子"
    manifest["max_rounds"] = 10
    write_task_files(tp, manifest)
    calls = []

    def planner(tasks, feedback, tool):
        calls.append(feedback)
        task = tasks[0]
        items = [item("plant")] if feedback else [item("cup"), item("bad")]
        tool(
            [
                SurfacePlan(
                    room_id="room", furniture_id=task["furniture_id"], items=items
                )
            ]
        )

    class Mixed(Retriever):
        def search(self, query, *args):
            return [] if query == "bad" else [candidate()]

    result = run_parallel_stage5(
        sp,
        pp,
        tp,
        tmp_path / "stage5_prompts.json",
        planner=planner,
        retriever=Mixed(),
        finalizer=finalize,
    )
    assert len(calls) == 2
    assert len(result.placed_items) == 1


def test_real_agent_tool_schema_and_single_batch(monkeypatch, tmp_path):
    import asyncio

    from types import SimpleNamespace

    import agents

    from scenesmith.navigation.stage5_parallel import run_agent
    from scenesmith.utils import llm_provider

    task = local_task()
    engine = ParallelEngine([task], Retriever(), tmp_path, 2, 16)
    seen = []
    monkeypatch.setattr(llm_provider, "agent_model", lambda model: "dummy")

    async def run(agent, input, **kwargs):
        seen.append(agent)
        args = dict(
            plans=[
                SurfacePlan(
                    room_id="room", furniture_id="table", items=[item()]
                ).model_dump()
            ]
        )
        await agent.tools[0].on_invoke_tool(
            agents.RunContextWrapper(context=None), json.dumps(args)
        )
        return SimpleNamespace(final_output="done", to_input_list=lambda: [])

    monkeypatch.setattr(agents.Runner, "run", run)
    elapsed = asyncio.run(run_agent(engine, dict(room_style="daily", max_rounds=2)))
    assert elapsed >= 0 and len(seen) == 1
    assert seen[0].tools[0].name == "batch_populate_surfaces"
    assert len(engine.results[0]["placed_items"]) == 1


def test_global_navigation_recheck_rejects_blacklist_candidate_and_corridor(tmp_path):
    from scenesmith.navigation.stage5_parallel import merge_items

    state, plan, manifest, *_ = inputs(tmp_path, 1)
    task = manifest["tasks"][0]
    # Recheck uses final world footprint even when a manually edited task removed forbidden_queries.
    task["forbidden_queries"] = []
    placed = populate_worker(
        task,
        SurfacePlan(room_id="room", furniture_id="table0", items=[item("plant")]),
        Retriever([candidate(name="plant")]),
        16,
        tmp_path,
    )
    added, skipped = merge_items(state, plan, [task], [placed])
    assert not added and skipped[0]["reason"] == "landmark_1.5m_conflict"
    # A low horizontal surface must still respect the exact robot-height corridor slice.
    task["surfaces"][0]["surface_world_pose"]["translation"][2] = 0.1
    plan.corridor_keepout_polys = [[[3, 9], [5, 9], [5, 11], [3, 11], [3, 9]]]
    placed = populate_worker(
        task,
        SurfacePlan(room_id="room", furniture_id="table0", items=[item()]),
        Retriever(),
        16,
        tmp_path,
    )
    added, skipped = merge_items(state, plan, [task], [placed])
    assert not added and skipped[0]["reason"] == "navigation_corridor_conflict"


def test_rotated_furniture_surface_maps_back_to_world(tmp_path):
    state, plan, manifest, sp, pp, tp = inputs(tmp_path, 1)
    root = state["rooms"]["room"]["objects"]["table0"]
    rotation = [float(np.sqrt(0.5)), 0, 0, float(np.sqrt(0.5))]
    root["transform"]["rotation_wxyz"] = rotation
    root["support_surfaces"][0]["transform"]["rotation_wxyz"] = rotation
    sp.write_text(json.dumps(state))
    manifest = export_stage4_furniture_manifest(sp, pp, tp)
    manifest["tasks"][0]["prompt"] = "cup"
    write_task_files(tp, manifest)

    def planner(tasks, feedback, tool):
        tool(
            [
                SurfacePlan(
                    room_id="room", furniture_id="table0", items=[item(xy=(0.2, 0.1))]
                )
            ]
        )

    result = run_parallel_stage5(
        sp,
        pp,
        tp,
        tmp_path / "stage5_prompts.json",
        retriever=Retriever(),
        planner=planner,
        finalizer=finalize,
    )
    assert result.placed_items[0]["position_xyz"] == pytest.approx([3.9, 10.2, 0.801])


def test_cli_routes_parallel_engine_only_after_stage4(tmp_path, monkeypatch):
    import sys

    from scenesmith.navigation import pipeline
    from scenesmith.utils import local_credentials

    monkeypatch.setattr(local_credentials, "load_deepseek_credentials", lambda: None)
    calls = []
    monkeypatch.setattr(
        pipeline, "continue_stage35", lambda *a, **kw: calls.append((a, kw))
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "pipeline",
            "--stage4-dir",
            str(tmp_path / "baseline"),
            "--stage5-engine",
            "parallel",
            "--stage5-manifest",
            str(tmp_path / "stage5_furniture_manifest.json"),
            "--furniture-prompts",
            str(tmp_path / "stage5_prompts.json"),
            "--out-dir",
            str(tmp_path / "out"),
            "--skip-video",
        ],
    )
    pipeline.main()
    assert (
        calls[0][1]["stage5_engine"] == "parallel" and calls[0][1]["start_stage"] == 5
    )


def test_native_settle_export_and_verifier_are_called(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from scenesmith.agent_utils import physical_feasibility
    from scenesmith.agent_utils.house import HouseScene
    from scenesmith.navigation import stage35_constraints, verifier
    from scenesmith.navigation.stage5_parallel import settle_and_export

    state, plan, settings, *_ = inputs(tmp_path, 1)
    new = obj("new", -6, kind="manipuland", z=0.8)
    new["bbox_min"], new["bbox_max"] = [-0.05, -0.05, 0], [0.05, 0.05, 0.1]
    state["rooms"]["room"]["objects"]["new"] = new
    objects = {
        oid: SimpleNamespace(**record)
        for oid, record in state["rooms"]["room"]["objects"].items()
    }
    calls = []
    scene = SimpleNamespace(
        objects=objects, room_id="room", to_state_dict=lambda: state["rooms"]["room"]
    )

    def prepare(scene, *args):
        from shapely.geometry import box

        scene.nav_constraints = SimpleNamespace(
            check_restore=lambda value: calls.append("lock_check"),
            world_pose=lambda obj: np.array(
                [[1, 0, 0, 4], [0, 1, 0, 10], [0, 0, 1, 0.8], [0, 0, 0, 1]]
            ),
            room=box(0, 0, 20, 20),
        )

    def settle(scene, **kwargs):
        assert kwargs["weld_furniture"] and kwargs["remove_fallen_manipulands"]
        calls.append("settle")
        return scene, []

    combined = tmp_path / "combined_house"
    combined.mkdir()
    (combined / "house.blend").write_text("stale")
    (combined / "house.glb").write_text("stale")

    def assemble(**kwargs):
        assert (
            not (combined / "house.blend").exists()
            and not (combined / "house.glb").exists()
        )
        calls.append("export")
        (combined / "house.blend").write_text("new scene")
        (combined / "house.glb").write_text("new scene")
        return combined

    house = SimpleNamespace(
        rooms={"room": scene},
        layout=object(),
        to_state_dict=lambda: state,
        assemble=assemble,
    )
    monkeypatch.setattr(HouseScene, "from_state_dict", lambda *a, **kw: house)
    monkeypatch.setattr(physical_feasibility, "apply_forward_simulation", settle)
    monkeypatch.setattr(stage35_constraints, "prepare_navigation", prepare)

    def verify(*args):
        calls.append("verify")
        return SimpleNamespace(
            verification=SimpleNamespace(model_dump=lambda: {"passed": True})
        )

    monkeypatch.setattr(verifier, "verify_scene", verify)
    final, verification, skipped = settle_and_export(
        state, plan, Stage2NavManifest(), tmp_path, {"new"}, cfg={}
    )
    assert calls == ["settle", "lock_check", "export", "verify"]
    assert verification["passed"] and not skipped


def test_identical_asset_names_across_furniture_have_unique_drake_model_names(tmp_path):
    import yaml

    from scenesmith.agent_utils.room import RoomScene, SceneObject
    from scenesmith.navigation.stage5_parallel import merge_items

    state, plan, manifest, *_ = inputs(tmp_path, 2)
    for task in manifest["tasks"]:
        task["surfaces"][0]["source_surface"] = state["rooms"]["room"]["objects"][
            task["furniture_id"]
        ]["support_surfaces"][0]
    retriever = Retriever([candidate(name="throw_pillow_cushion")])
    placed_a = populate_worker(
        manifest["tasks"][0],
        SurfacePlan(
            room_id="room", furniture_id="table0", items=[item("throw pillow")]
        ),
        retriever,
        16,
        tmp_path,
    )
    placed_b = populate_worker(
        manifest["tasks"][1],
        SurfacePlan(
            room_id="room", furniture_id="table1", items=[item("throw pillow")]
        ),
        retriever,
        16,
        tmp_path,
    )
    added, skipped = merge_items(state, plan, manifest["tasks"], [placed_a, placed_b])
    assert len(added) == 2 and not skipped
    for entry in added:
        state["rooms"]["room"]["objects"][entry["object_id"]]["sdf_path"] = str(
            tmp_path / "pillow.sdf"
        )

    objects = {
        oid: SceneObject.from_dict(record)
        for oid, record in state["rooms"]["room"]["objects"].items()
    }
    scene = RoomScene(room_geometry=None, scene_dir=tmp_path, objects=objects)
    directive = yaml.load(
        scene.to_drake_directive(exclude_room_geometry=True),
        Loader=yaml.BaseLoader,
    )
    model_names = [
        item_entry["add_model"]["name"]
        for item_entry in directive["directives"]
        if "add_model" in item_entry
    ]
    assert len(model_names) == 2
    assert len(set(model_names)) == 2
    assert all(name.startswith("throw_pillow_cushion_") for name in model_names)


def test_two_file_merge_filters_missing_blank_and_whitespace_prompts(tmp_path):
    _, _, manifest, sp, pp, mp = inputs(tmp_path)
    prompts_path = tmp_path / "stage5_prompts.json"
    editable = json.loads(prompts_path.read_text())
    editable["room_style"] = {"room": "human edited style"}
    editable["prompts"]["table0"]["prompt"] = "put a cup"
    editable["prompts"]["table1"]["prompt"] = " \n\t "
    del editable["prompts"]["table2"]
    prompts_path.write_text(json.dumps(editable))
    machine_before, human_before = mp.read_text(), prompts_path.read_text()
    settings = load_stage5_tasks(mp, prompts_path)
    assert settings["room_style"] == {"room": "human edited style"}
    assert len(settings["tasks"]) == 1
    assert settings["tasks"][0]["furniture_id"] == "table0"
    assert settings["tasks"][0]["prompt"] == "put a cup"
    assert settings["tasks"][0]["surfaces"] == manifest["tasks"][0]["surfaces"]
    seen = []

    def planner(tasks, feedback, tool):
        seen.extend(tasks)
        tool([SurfacePlan(room_id="room", furniture_id="table0", items=[item()])])

    result = run_parallel_stage5(
        sp,
        pp,
        mp,
        prompts_path,
        retriever=Retriever(),
        planner=planner,
        finalizer=finalize,
    )
    assert len(seen) == len(result.placed_items) == 1
    assert mp.read_text() == machine_before and prompts_path.read_text() == human_before


@pytest.mark.parametrize("prompt", ["", "cup"])
def test_unknown_furniture_prompt_is_an_error_even_when_blank(tmp_path, prompt):
    *_, sp, pp, mp = inputs(tmp_path)
    prompts_path = tmp_path / "stage5_prompts.json"
    editable = json.loads(prompts_path.read_text())
    editable["prompts"]["tabel0"] = dict(info="typo", prompt=prompt)
    prompts_path.write_text(json.dumps(editable))
    with pytest.raises(ValueError, match="Unknown furniture_id.*tabel0"):
        run_parallel_stage5(
            sp,
            pp,
            mp,
            prompts_path,
            retriever=Retriever(),
            planner=lambda *a: pytest.fail("Must validate before planning"),
            finalizer=finalize,
        )


def test_export_default_paths_and_no_surface_summary(tmp_path, monkeypatch):
    from scenesmith.navigation import stage5_tasks

    _, _, _, sp, pp, _ = inputs(tmp_path, 1)
    monkeypatch.setattr(stage5_tasks, "surface_records", lambda *a: [])
    manifest = export_stage4_furniture_manifest(sp, pp)
    assert manifest == json.loads(
        (tmp_path / "stage5_furniture_manifest.json").read_text()
    )
    human = json.loads((tmp_path / "stage5_prompts.json").read_text())
    assert human["prompts"]["table0"] == dict(
        info="room | table0 | no_surface", prompt=""
    )
    assert manifest["tasks"][0]["surfaces"] == []
    assert not (tmp_path / "stage5_furniture_manifest.surfaces.json").exists()


def test_repeated_room_local_ids_have_distinct_prompt_keys(tmp_path):
    state, _, _, sp, pp, mp = inputs(tmp_path, 1)
    state["rooms"]["other"] = deepcopy(state["rooms"]["room"])
    state["layout"]["placed_rooms"].append(
        dict(room_id="other", position=[20, 0], width=20, depth=20)
    )
    sp.write_text(json.dumps(state))
    manifest = export_stage4_furniture_manifest(sp, pp, mp)
    assert {t["furniture_id"] for t in manifest["tasks"]} == {
        "room/table0",
        "other/table0",
    }
    prompts_path = tmp_path / "stage5_prompts.json"
    editable = json.loads(prompts_path.read_text())
    editable["prompts"]["other/table0"]["prompt"] = "cup"
    prompts_path.write_text(json.dumps(editable))
    tasks = load_stage5_tasks(mp, prompts_path)["tasks"]
    assert len(tasks) == 1
    assert tasks[0]["room_id"] == "other" and tasks[0]["furniture_id"] == "table0"


def test_export_and_parallel_cli_pass_both_paths(tmp_path, monkeypatch):
    import sys

    from scenesmith.navigation import pipeline, stage5_parallel, stage5_tasks

    *_, sp, pp, _ = inputs(tmp_path, 1)
    machine = tmp_path / "metadata" / "furniture.json"
    human = tmp_path / "editable" / "prompts.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "stage5_tasks",
            "--stage4-dir",
            str(tmp_path),
            "--manifest-out",
            str(machine),
            "--prompts-out",
            str(human),
        ],
    )
    stage5_tasks.main()
    assert machine.is_file() and human.is_file()
    assert "prompt" not in json.dumps(json.loads(machine.read_text()))
    calls = []
    monkeypatch.setattr(pipeline, "main", lambda: calls.append(sys.argv[:]))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "stage5_parallel",
            "--stage4-dir",
            str(tmp_path),
            "--manifest",
            str(machine),
            "--prompts",
            str(human),
            "--out-dir",
            str(tmp_path / "out"),
        ],
    )
    stage5_parallel.main()
    assert calls[0][calls[0].index("--stage5-manifest") + 1] == str(machine)
    assert calls[0][calls[0].index("--furniture-prompts") + 1] == str(human)


def test_upright_candidate_rejected_for_flat_target_and_falls_back_to_flat(tmp_path):
    bench = local_task(size=(1.069, 0.38), height=0.6)
    retriever = Retriever(
        [
            candidate((0.468, 0.14, 0.42), "couch_throw_pillow_cushion"),
            candidate((0.22, 0.079, 0.205), "throw_pillow_cushion"),
            candidate((0.32, 0.285, 0.105), "throw_pillow"),
        ]
    )
    plan = SurfacePlan(
        room_id="room",
        furniture_id="table",
        items=[item("square throw pillow cushion", (0.4, 0.4, 0.12))],
    )
    result = populate_worker(bench, plan, retriever, 16, tmp_path)
    assert len(result["placed_items"]) == 1
    assert result["placed_items"][0]["name"] == "throw_pillow"
    assert result["placed_items"][0]["top_k_rank"] == 3

    # Legitimate upright target requests (e.g. standing picture frame) remain allowed.
    frame_plan = SurfacePlan(
        room_id="room",
        furniture_id="table",
        items=[
            ItemPlan(
                asset_query="picture frame",
                target_size_xyz=(0.16, 0.03, 0.20),
                surface_id="top",
                local_xy=(0.0, 0.0),
            )
        ],
    )
    frame_result = populate_worker(
        bench,
        frame_plan,
        Retriever([candidate((0.15, 0.025, 0.18), "picture_frame")]),
        16,
        tmp_path,
    )
    assert len(frame_result["placed_items"]) == 1
    assert frame_result["placed_items"][0]["top_k_rank"] == 1


def test_tilted_yaw_falls_back_to_axis_aligned_on_tight_seat():
    # Slightly tilted 0.42x0.42x0.14 pillow @ 0.85x clips a tapered 0.44x0.44 seat at yaw=10,
    # whereas axis-aligned fallback yaw=0 fits cleanly inside 0.03m margin.
    seat = local_task(size=(0.44, 0.44), height=0.5)["surfaces"][0]
    pillow = candidate((0.42, 0.419, 0.14), "throw_pillow_cushion")
    tilted_item = ItemPlan(
        asset_query="square throw pillow cushion",
        target_size_xyz=(0.4, 0.4, 0.12),
        surface_id="top",
        local_xy=(0.0, 0.0),
        local_yaw_deg=10.0,
    )
    fit = fit_candidate(pillow, tilted_item, seat, [], 0.85)
    assert fit is not None
    assert fit["local_yaw_deg"] == 0.0
