"""Locked state checks tolerate serialization noise, but reject real edits."""

from copy import deepcopy

import numpy as np
import pytest

from scenesmith.navigation.stage35_constraints import FinalNavigationConstraints


def locked_state():
    obj = {
        "transform": {
            "translation": [0.1566293079854747, 1.3998772099994494, 0.8018970380206015],
            "rotation_wxyz": [
                0.7071067700592728,
                -0.0001254445796269724,
                -0.0006430717112604112,
                -0.7071064887686822,
            ],
        },
        "bbox_min": [-0.1, -0.1, 0],
        "bbox_max": [0.1, 0.1, 0.02],
        "scale_factor": 1.0,
        "geometry_path": "magazine.gltf",
        "sdf_path": "magazine.sdf",
        "immutable": True,
        "metadata": {"combo_locked": True},
    }
    context = FinalNavigationConstraints.__new__(FinalNavigationConstraints)
    context.locked = {"magazine": deepcopy(obj)}
    return context, {"objects": {"magazine": obj}}


def test_locked_quaternion_round_trip_and_sign():
    context, state = locked_state()
    transform = state["objects"]["magazine"]["transform"]
    transform["rotation_wxyz"][2:] = [-0.0006430717112604113, -0.7071064887686823]
    context.check_restore(state)
    transform["rotation_wxyz"] = [-q for q in transform["rotation_wxyz"]]
    context.check_restore(state)
    transform["translation"][0] += 1e-15
    context.check_restore(state)


@pytest.mark.parametrize(
    "edit", ["position", "rotation", "scale", "metadata", "remove"]
)
def test_locked_real_edits_rejected(edit):
    context, state = locked_state()
    obj = state["objects"]["magazine"]
    if edit == "position":
        obj["transform"]["translation"][0] += 1e-5
    elif edit == "rotation":
        q = np.array(obj["transform"]["rotation_wxyz"])
        q[1] += 1e-5
        obj["transform"]["rotation_wxyz"] = (q / np.linalg.norm(q)).tolist()
    elif edit == "scale":
        obj["scale_factor"] += 1e-5
    elif edit == "metadata":
        obj["metadata"]["combo_locked"] = False
    else:
        del state["objects"]["magazine"]
    with pytest.raises(ValueError, match="locked navigation object"):
        context.check_restore(state)
