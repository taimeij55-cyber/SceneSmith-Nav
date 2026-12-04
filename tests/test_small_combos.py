"""Offline checks for the prototype combination builder's geometry contracts."""

import importlib.util

from pathlib import Path

import numpy as np

spec = importlib.util.spec_from_file_location(
    "build_small_combos",
    Path(__file__).resolve().parents[1] / "scripts/build_small_combos.py",
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_transform_includes_support_and_composite_members():
    p = {"translation": [3, 4, 1], "rotation_wxyz": [1, 0, 0, 0]}
    record = {
        "transform": p,
        "support_surfaces": [{"transform": p}],
        "metadata": {"member_assets": [{"transform": p}]},
    }
    t = np.eye(4)
    t[:3, 3] = [-3, -4, 0]
    result = module.transform_record(record, t)
    for pose in [
        result["transform"],
        result["support_surfaces"][0]["transform"],
        result["metadata"]["member_assets"][0]["transform"],
    ]:
        np.testing.assert_allclose(pose["translation"], [0, 0, 1])
    assert record["transform"]["translation"] == [3, 4, 1]


def test_book_limit_counts_stack_members():
    root = {
        "object_id": "shelf",
        "support_surfaces": [{"surface_id": "s1"}, {"surface_id": "s2"}],
    }

    def book(oid, surface, count):
        return {
            "object_id": oid,
            "name": "book",
            "description": "book",
            "metadata": (
                {"member_assets": [{"name": "book"}] * count} if count > 1 else {}
            ),
            "placement_info": {"parent_surface_id": surface},
        }

    children = {
        str(i): book(str(i), "s1" if i % 2 else "s2", 3 if i == 0 else 1)
        for i in range(8)
    }
    records, count = module.select_bookshelf(children, root, 5)
    assert records[0] is root
    assert count <= 5
    assert count == sum(module.book_count(o) for o in records[1:])


def test_saved_paths_resolve_in_bundle_not_source_scene(tmp_path):
    result = module.absolute_paths(
        {"metadata": {"member_assets": [{"sdf_path": "assets/a.sdf"}]}}, tmp_path
    )
    assert result["metadata"]["member_assets"][0]["sdf_path"] == str(
        tmp_path / "assets/a.sdf"
    )
