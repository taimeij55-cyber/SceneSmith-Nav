"""Rigid transforms and ID remapping for cached asset-tree members."""

from copy import deepcopy

from scenesmith.asset_combos import pose_dict, pose_matrix


def transform_kit(objects, transform, prefix):
    """Remap IDs and every world-frame support pose with one rigid transform."""
    result = {}
    for oid, original in objects.items():
        obj = deepcopy(original)
        obj["object_id"] = prefix + oid
        obj["transform"] = pose_dict(transform @ pose_matrix(obj["transform"]))
        for surface in obj["support_surfaces"]:
            surface["surface_id"] = prefix + surface["surface_id"]
            surface["transform"] = pose_dict(
                transform @ pose_matrix(surface["transform"])
            )
        if obj["placement_info"] is not None:
            obj["placement_info"]["parent_surface_id"] = (
                prefix + obj["placement_info"]["parent_surface_id"]
            )
        parent = obj["metadata"]["combo_parent_id"]
        obj["metadata"]["combo_parent_id"] = (
            prefix + parent if parent is not None else None
        )
        obj["metadata"].update(
            combo_instance_id=prefix, combo_populated=True, combo_locked=True
        )
        obj["immutable"] = True
        result[obj["object_id"]] = obj
    return result
