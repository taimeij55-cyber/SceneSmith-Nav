"""Asset-tree transform compatibility for cached bundle placement."""

from copy import deepcopy

import numpy as np

from scenesmith.navigation.kit_library import transform_kit


def object_record(oid="root", parent=None, z=0, size=0.5):
    return dict(
        object_id=oid,
        object_type="furniture" if parent is None else "manipuland",
        name=oid,
        description=oid,
        transform=dict(translation=[0, 0, z], rotation_wxyz=[1, 0, 0, 0]),
        geometry_path=None,
        sdf_path=None,
        image_path=None,
        bbox_min=[-size / 2, -size / 2, 0],
        bbox_max=[size / 2, size / 2, 0.2],
        support_surfaces=[],
        placement_info=None,
        metadata=dict(combo_parent_id=parent, combo_spec_id=oid),
        immutable=False,
        scale_factor=1.0,
    )


def test_support_ids_and_frames_move_with_tree():
    root = object_record()
    child = object_record("child", "root", 0.2, 0.1)
    root["support_surfaces"] = [
        dict(surface_id="root__S0", transform=deepcopy(child["transform"]))
    ]
    child["placement_info"] = dict(
        parent_surface_id="root__S0", position_2d=[0, 0], rotation_2d=0
    )
    transform = np.eye(4)
    transform[:2, 3] = [3, 4]
    result = transform_kit({"root": root, "child": child}, transform, "room__")
    assert (
        result["room__child"]["placement_info"]["parent_surface_id"] == "room__root__S0"
    )
    assert result["room__root"]["support_surfaces"][0]["surface_id"] == "room__root__S0"
    np.testing.assert_allclose(
        result["room__root"]["support_surfaces"][0]["transform"]["translation"],
        [3, 4, 0.2],
    )
