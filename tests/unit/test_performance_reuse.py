"""Reuse must preserve results and invalidate on scene/resource changes."""

import threading

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from scenesmith.agent_utils.performance_cache import (
    cache_collision_results,
    collision_query,
)


def fake_scene(tmp_path):
    asset = tmp_path / "model"
    asset.mkdir()
    (asset / "object.sdf").write_text("<sdf/>")
    (asset / "collision.obj").write_text("mesh")
    state = {"pose": [0, 0, 0], "joints": [0], "objects": ["a"]}
    scene = SimpleNamespace(
        room_geometry=None,
        scene_dir=tmp_path,
        objects={"a": SimpleNamespace(sdf_path=asset / "object.sdf")},
        to_state_dict=lambda: state,
    )
    return scene, state, asset


def test_collision_cache_invalidation_and_result_isolation(tmp_path, monkeypatch):
    monkeypatch.setenv("SCENESMITH_CACHE_COLLISIONS", "1")
    scene, state, asset = fake_scene(tmp_path)
    compute = MagicMock(return_value=[{"depth": 0.1}])

    @cache_collision_results
    def check(scene, threshold=0.001, furniture_id=None):
        return compute()

    result = check(scene)
    result[0]["depth"] = 99
    assert check(scene, threshold=0.001) == [{"depth": 0.1}]
    assert compute.call_count == 1
    check(scene, threshold=0.002)
    check(scene, threshold=0.002, furniture_id="a")
    state["pose"][0] = 1e-10  # Even tiny pose changes must invalidate.
    check(scene, threshold=0.002, furniture_id="a")
    state["joints"][0] = 0.5
    check(scene, threshold=0.002, furniture_id="a")
    state["objects"].append("b")
    check(scene, threshold=0.002, furniture_id="a")
    (asset / "collision.obj").write_text("changed mesh")
    check(scene, threshold=0.002, furniture_id="a")
    assert compute.call_count == 7
    monkeypatch.setenv("SCENESMITH_CACHE_COLLISIONS", "0")
    check(scene)
    check(scene)
    assert compute.call_count == 9


def test_failures_are_not_cached(tmp_path, monkeypatch):
    monkeypatch.setenv("SCENESMITH_CACHE_COLLISIONS", "1")
    scene, _, _ = fake_scene(tmp_path)
    compute = MagicMock(side_effect=[RuntimeError("failed"), []])

    @cache_collision_results
    def check(scene):
        return compute()

    with pytest.raises(RuntimeError):
        check(scene)
    assert check(scene) == []
    assert compute.call_count == 2


def test_external_mesh_dependency_invalidates_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("SCENESMITH_CACHE_COLLISIONS", "1")
    scene, _, asset = fake_scene(tmp_path)
    mesh = tmp_path / "external.obj"
    mesh.write_text("original")
    (asset / "object.sdf").write_text(
        "<sdf><mesh><uri>../external.obj</uri></mesh></sdf>"
    )
    compute = MagicMock(return_value=[])

    @cache_collision_results
    def check(scene):
        return compute()

    check(scene)
    check(scene)
    assert compute.call_count == 1
    mesh.write_text("changed")
    check(scene)
    assert compute.call_count == 2


def test_drake_reuse_invalidates_on_inclusion_or_scene_change(tmp_path, monkeypatch):
    monkeypatch.setenv("SCENESMITH_REUSE_COLLISION_DRAKE", "1")
    scene, state, _ = fake_scene(tmp_path)
    build = MagicMock(side_effect=lambda: object())
    first = collision_query(scene, ["a"], build)
    assert collision_query(scene, ["a"], build) is first
    assert collision_query(scene, None, build) is not first
    state["pose"][1] = 1
    collision_query(scene, None, build)
    assert build.call_count == 3


def test_real_drake_results_match_and_rebuild_after_motion(tmp_path, monkeypatch):
    import shutil

    from pathlib import Path

    import lxml.etree as ET

    from pydrake.all import RigidTransform

    from scenesmith.agent_utils import physics_validation as physics
    from scenesmith.agent_utils.house import RoomGeometry
    from scenesmith.agent_utils.room import ObjectType, RoomScene, SceneObject, UniqueID

    fixtures = Path(__file__).parents[1] / "test_data"
    for name in ("simple_room_geometry.sdf", "simple_box.sdf"):
        shutil.copy2(fixtures / name, tmp_path / name)
    room_path = tmp_path / "simple_room_geometry.sdf"
    scene = RoomScene(
        room_geometry=RoomGeometry(sdf_tree=ET.parse(room_path), sdf_path=room_path),
        scene_dir=tmp_path,
    )
    for name, x in (("a", 0.0), ("b", 0.2)):
        scene.add_object(
            SceneObject(
                object_id=UniqueID(name),
                object_type=ObjectType.FURNITURE,
                name=name,
                description=name,
                transform=RigidTransform([x, 0, 0.5]),
                sdf_path=tmp_path / "simple_box.sdf",
            )
        )
    monkeypatch.setenv("SCENESMITH_CACHE_COLLISIONS", "0")
    monkeypatch.setenv("SCENESMITH_REUSE_COLLISION_DRAKE", "0")
    expected = physics.compute_scene_collisions(scene)
    assert any({c.object_a_id, c.object_b_id} == {"a", "b"} for c in expected)
    build = MagicMock(wraps=physics.create_drake_plant_and_scene_graph_from_scene)
    monkeypatch.setattr(physics, "create_drake_plant_and_scene_graph_from_scene", build)
    monkeypatch.setenv("SCENESMITH_CACHE_COLLISIONS", "1")
    monkeypatch.setenv("SCENESMITH_REUSE_COLLISION_DRAKE", "1")
    assert physics.compute_scene_collisions(scene) == expected
    assert physics.compute_scene_collisions(scene) == expected
    # Different tolerances rerun the query, but need not rebuild the diagram.
    assert (
        physics.compute_scene_collisions(scene, penetration_threshold=0.002) == expected
    )
    assert build.call_count == 1
    scene.objects[UniqueID("b")].transform = RigidTransform([3.0, 0, 0.5])
    moved = physics.compute_scene_collisions(scene)
    assert not any({c.object_a_id, c.object_b_id} == {"a", "b"} for c in moved)
    assert build.call_count == 2


def test_export_server_reuse_failure_cleanup_and_rollback(monkeypatch):
    from scenesmith.agent_utils import rendering

    class Server:
        instances = []

        def __init__(self, **settings):
            self.running = False
            self.instances.append(self)

        def start(self):
            self.running = True

        def wait_until_ready(self):
            pass

        def is_running(self):
            return self.running

        def stop(self):
            self.running = False

    rendering._cleanup_export_server()
    monkeypatch.setattr(rendering, "BlenderServer", Server)
    monkeypatch.setenv("SCENESMITH_REUSE_BLENDER_EXPORTS", "1")
    try:
        with rendering._blend_export_server(host="localhost") as first:
            pass
        with rendering._blend_export_server(host="localhost") as second:
            assert second is first
        with pytest.raises(RuntimeError):
            with rendering._blend_export_server(host="localhost"):
                raise RuntimeError("export failed")
        assert not first.running
        with rendering._blend_export_server(host="localhost") as third:
            assert third is not first

        @rendering.cleanup_exports_after
        def room_worker():
            raise RuntimeError("room failed")

        with pytest.raises(RuntimeError):
            room_worker()
        assert not third.running
        monkeypatch.setenv("SCENESMITH_REUSE_BLENDER_EXPORTS", "0")
        with rendering._blend_export_server(host="localhost") as fourth:
            pass
        assert not fourth.running
    finally:
        rendering._cleanup_export_server()


def test_sam3d_four_workers_preserve_order_failures_and_main_thread_registration(
    tmp_path,
):
    from omegaconf import OmegaConf

    from scenesmith.agent_utils.asset_manager import (
        AssetGenerationRequest,
        AssetManager,
    )
    from scenesmith.agent_utils.room import ObjectType

    manager = AssetManager.__new__(AssetManager)
    barrier = threading.Barrier(4)
    main_thread = threading.get_ident()

    def select(description, *args):
        assert threading.get_ident() != main_thread
        barrier.wait(timeout=10)
        if description == "bad":
            raise ValueError("no suitable candidate")
        return {"object_uid": description}

    def register(**kwargs):
        assert threading.get_ident() == main_thread
        return kwargs["config"].name

    manager.sam3d_objects = SimpleNamespace(
        settings={"parallel_workers": 4},
        search=MagicMock(),
        select=MagicMock(side_effect=select),
        copy_to=MagicMock(return_value=("sdf", "visual", [0] * 3, [1] * 3, 1)),
    )
    descriptions = ["a", "b", "bad", "c", "b"]
    configs = [
        SimpleNamespace(name=f"{d}-{i}", sdf_dir=tmp_path / f"asset-{i}")
        for i, d in enumerate(descriptions)
    ]
    manager._create_asset_paths = MagicMock(return_value=configs)
    manager._create_scene_object = register
    manager.cfg = OmegaConf.create({"openai": {"model": "test"}})
    manager.vlm_service = MagicMock()
    result = manager._retrieve_sam3d_objects(
        AssetGenerationRequest(
            object_descriptions=descriptions,
            short_names=descriptions,
            object_type=ObjectType.FURNITURE,
            desired_dimensions=[[1, 1, 1]] * 5,
        )
    )
    assert result.successful_assets == ["a-0", "b-1", "c-3", "b-4"]
    assert manager.sam3d_objects.select.call_count == 4
    assert [item.index for item in result.failed_assets] == [2]
