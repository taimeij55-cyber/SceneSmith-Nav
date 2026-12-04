"""Collision dimensions match baked/SDF geometry and snapping reuses FCL objects."""

import xml.etree.ElementTree as ET

from unittest.mock import patch

import numpy as np
import pytest
import trimesh

from omegaconf import OmegaConf
from pydrake.all import RigidTransform

from scenesmith.agent_utils.room import ObjectType, SceneObject, UniqueID
from scenesmith.furniture_agents.tools.snapping_helpers import (
    resolve_collision_if_penetrating,
    snap_with_iterative_collision_check,
)
from scenesmith.utils.mesh_loading import (
    load_object_collision_geometry,
    load_object_visual_geometry,
)


def make_object(tmp_path, name, position=(0, 0, 0), source_scale=159.08):
    mesh = trimesh.creation.box(extents=[0.6, 0.4, 1.0])
    collision = tmp_path / f"{name}.obj"
    mesh.export(collision)
    visual = tmp_path / f"{name}.glb"
    # Visual GLTF is Y-up; match the same box after conversion to Z-up.
    trimesh.creation.box(extents=[0.6, 1.0, 0.4]).export(visual)
    sdf = tmp_path / f"{name}.sdf"
    sdf.write_text(
        f"""<sdf version="1.7"><model name="{name}"><link name="body">
      <visual name="visual"><geometry><mesh><uri>{visual.name}</uri></mesh></geometry></visual>
      <collision name="collision"><geometry><mesh><uri>{collision.name}</uri></mesh></geometry></collision>
    </link></model></sdf>"""
    )
    return SceneObject(
        object_id=UniqueID(name),
        name=name,
        description=name,
        object_type=ObjectType.FURNITURE,
        transform=RigidTransform(position),
        geometry_path=visual,
        sdf_path=sdf,
        scale_factor=source_scale,
        bbox_min=np.array([-0.3, -0.2, -0.5]),
        bbox_max=np.array([0.3, 0.2, 0.5]),
    )


@pytest.mark.parametrize("sdf_scale", [1.0, 0.5, 2.0])
def test_baked_geometry_not_multiplied_by_hssd_source_scale(tmp_path, sdf_scale):
    obj = make_object(tmp_path, "chair")
    tree = ET.parse(obj.sdf_path)
    for mesh in tree.findall(".//geometry/mesh"):
        ET.SubElement(mesh, "scale").text = " ".join([str(sdf_scale)] * 3)
    tree.write(obj.sdf_path)
    obj.scale_factor *= sdf_scale  # Support-surface bookkeeping also tracks resizes.
    expected = np.array([0.6, 0.4, 1.0]) * sdf_scale
    for loader in (load_object_collision_geometry, load_object_visual_geometry):
        loaded = trimesh.util.concatenate(loader(obj))
        np.testing.assert_allclose(loaded.extents, expected, atol=1e-6)
    # With no collision mesh, the visual fallback must also respect only SDF scale.
    collision = tree.find(".//collision")
    tree.find(".//link").remove(collision)
    tree.write(obj.sdf_path)
    np.testing.assert_allclose(
        load_object_collision_geometry(obj)[0].extents, expected, atol=1e-6
    )


def test_pushout_uses_actual_dimensions(tmp_path):
    obj = make_object(tmp_path, "chair")
    target = make_object(tmp_path, "desk", (3, 0, 0), 1.0)
    movement = resolve_collision_if_penetrating(obj, target, OmegaConf.create({}))
    np.testing.assert_array_equal(movement, np.zeros(3))


def test_iterative_snap_registers_once_and_updates_transforms(tmp_path):
    obj = make_object(tmp_path, "chair")
    target = make_object(tmp_path, "desk", (2, 0, 0), 1.0)
    cfg = OmegaConf.create(
        {
            "snap_to_object": {
                "iterative_snap_step_m": 0.1,
                "max_snap_distance_m": 3,
                "snap_margin_m": 0.01,
            }
        }
    )
    original = trimesh.collision.CollisionManager
    managers = []

    class RecordingManager(original):
        def __init__(self):
            super().__init__()
            self.registrations = 0
            self.updates = 0
            managers.append(self)

        def add_object(self, *args, **kwargs):
            self.registrations += 1
            return super().add_object(*args, **kwargs)

        def set_transform(self, *args, **kwargs):
            self.updates += 1
            return super().set_transform(*args, **kwargs)

    with patch("trimesh.collision.CollisionManager", RecordingManager):
        movement, distance = snap_with_iterative_collision_check(
            obj, target, np.array([1.0, 0, 0]), cfg
        )
    assert 1.2 < distance < 1.5
    np.testing.assert_allclose(movement, [distance, 0, 0])
    assert len(managers) == 2
    assert all(manager.registrations == 1 for manager in managers)
    assert managers[1].updates > 5
    assert all(len(manager._objs) == 1 for manager in managers)
