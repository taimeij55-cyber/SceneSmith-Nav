import tarfile
import xml.etree.ElementTree as ET

from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest
import trimesh

from scenesmith.agent_utils.sam3d_objects import Sam3DObjects


def row(
    uid="chair-001",
    category="furniture",
    name="dining_chair",
    description="wood dining chair",
):
    return {
        "object_uid": uid,
        "category": category,
        "name": name,
        "description": description,
        "shard": "data/objects-00000.tar",
        "object_dir": "objects/" + uid,
        "sdf_path": f"objects/{uid}/chair.sdf",
        "visual_mesh_path": f"objects/{uid}/chair.gltf",
        "bbox_min_xyz": [-0.5, -0.5, 0.0],
        "bbox_max_xyz": [0.5, 0.5, 1.0],
    }


def test_category_search_and_llm_selection_are_cached(tmp_path):
    library = Sam3DObjects({"cache_dir": str(tmp_path), "llm_rerank": True})
    library._rows = [row(), row("plate", "manipuland", "plate", "dining plate")]
    service = MagicMock()
    service.create_completion.return_value = '{"object_uid":"chair-001"}'
    for _ in range(2):
        selected = library.select(
            "dining chair", "furniture", [1, 1, 1], service, "test"
        )
        assert selected["object_uid"] == "chair-001"
    service.create_completion.assert_called_once()
    assert library.search("dining chair", "ceiling_mounted") == []


def make_archive(tmp_path, malicious=False):
    source = tmp_path / "source"
    folder = source / "objects/chair-001"
    folder.mkdir(parents=True)
    files = trimesh.creation.box().export(file_type="gltf")
    main = next(k for k in files if k.endswith(".gltf"))
    for name, data in files.items():
        (folder / ("chair.gltf" if name == main else name)).write_bytes(data)
    (folder / "chair_collision_0.obj").write_text(
        "v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n"
    )
    (folder / "texture.png").write_bytes(b"texture")
    (folder / "chair.sdf").write_text(
        """<sdf version="1.7"><model name="chair"><link name="body">
      <inertial><mass>10</mass><inertia><ixx>1</ixx><iyy>1</iyy><izz>1</izz><ixy>0</ixy><ixz>0</ixz><iyz>0</iyz></inertia></inertial>
      <visual name="v"><geometry><mesh><uri>chair.gltf</uri></mesh></geometry></visual>
      <collision name="c"><geometry><mesh><uri>chair_collision_0.obj</uri></mesh></geometry></collision>
    </link></model></sdf>"""
    )
    archive = tmp_path / "pack.tar"
    with tarfile.open(archive, "w") as tar:
        for p in folder.iterdir():
            tar.add(p, arcname="objects/chair-001/" + p.name)
        tar.add(folder / "texture.png", arcname="objects/unselected/texture.png")
        if malicious:
            tar.add(folder / "texture.png", arcname="objects/chair-001/../../escape")
    return archive


def test_shard_extracts_only_selected_asset_and_preserves_dependencies(
    tmp_path, monkeypatch
):
    archive = make_archive(tmp_path)
    library = Sam3DObjects({"cache_dir": str(tmp_path / "cache")})
    download = MagicMock(return_value=archive)
    monkeypatch.setattr(library, "download", download)
    folder = library.materialize(row())
    assert (folder / "texture.png").exists()
    assert (folder / "chair_collision_0.obj").exists()
    assert not (folder.parent / "unselected").exists()
    assert library.materialize(row()) == folder
    download.assert_called_once_with("data/objects-00000.tar")
    sdf, visual, lower, upper, scale = library.copy_to(
        row(), tmp_path / "run", [2, 2, 2]
    )
    assert scale == 2
    np.testing.assert_allclose(upper - lower, [2, 2, 2])
    np.testing.assert_allclose(
        np.fromstring(
            ET.parse(sdf).findtext(".//collision/geometry/mesh/scale"), sep=" "
        ),
        [2, 2, 2],
    )
    assert ET.parse(folder / "chair.sdf").find(".//scale") is None
    assert visual.is_file()


def test_tar_cannot_escape_cache(tmp_path, monkeypatch):
    archive = make_archive(tmp_path, malicious=True)
    library = Sam3DObjects({"cache_dir": str(tmp_path / "cache")})
    monkeypatch.setattr(library, "download", lambda filename: archive)
    with pytest.raises(ValueError, match="Unsafe"):
        library.materialize(row())


def test_asset_manager_dispatches_prepared_source_before_router():
    from scenesmith.agent_utils.asset_manager import AssetManager

    request = SimpleNamespace(
        object_type=SimpleNamespace(value="furniture"), object_descriptions=["chair"]
    )
    manager = AssetManager.__new__(AssetManager)
    manager.general_asset_source = "sam3d_objects"
    manager.router = MagicMock()
    manager._retrieve_sam3d_objects = MagicMock(return_value="prepared")
    manager._generate_assets_with_router = MagicMock(
        side_effect=AssertionError("Must not reprocess ready SDF")
    )
    assert manager.generate_assets(request) == "prepared"
    manager._generate_assets_with_router.assert_not_called()


def test_prepared_sdf_becomes_registered_scene_object_without_conversion(
    tmp_path, monkeypatch
):
    from omegaconf import OmegaConf

    from scenesmith.agent_utils.asset_manager import (
        AssetGenerationRequest,
        AssetManager,
    )
    from scenesmith.agent_utils.asset_registry import AssetRegistry
    from scenesmith.agent_utils.room import ObjectType

    archive = make_archive(tmp_path)
    library = Sam3DObjects({"cache_dir": str(tmp_path / "cache"), "llm_rerank": False})
    library._rows = [row()]
    monkeypatch.setattr(library, "download", lambda filename: archive)
    manager = AssetManager.__new__(AssetManager)
    manager.sam3d_objects = library
    manager.cfg = OmegaConf.create({"openai": {"model": "test"}})
    manager.vlm_service = MagicMock()
    manager.registry = AssetRegistry()
    manager.images_dir = tmp_path / "run/images"
    manager.geometry_dir = tmp_path / "run/geometry"
    manager.sdf_dir = tmp_path / "run/sdf"
    manager._convert_mesh_to_simulation_asset = MagicMock(
        side_effect=AssertionError("Already prepared")
    )
    result = manager._retrieve_sam3d_objects(
        AssetGenerationRequest(
            object_descriptions=["dining chair"],
            short_names=["chair"],
            object_type=ObjectType.FURNITURE,
            desired_dimensions=[[2, 2, 2]],
        )
    )
    assert not result.failed_assets
    obj = result.successful_assets[0]
    assert obj.metadata["asset_source"] == "sam3d_objects"
    assert obj.sdf_path.exists() and obj.geometry_path.exists()
    assert obj.image_path is None
    assert manager.registry.get(obj.object_id) is obj
    np.testing.assert_allclose(obj.bbox_max - obj.bbox_min, [2, 2, 2])
    manager._convert_mesh_to_simulation_asset.assert_not_called()
