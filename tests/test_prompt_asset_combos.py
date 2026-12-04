"""Generic asset-tree contracts and geometry; no API or render calls."""

import json
import threading
import time

from types import SimpleNamespace

import numpy as np
import pytest

from pydantic import ValidationError

from scenesmith.asset_combos import (
    ComboRecipe,
    PlacementPlan,
    bounds,
    fit_on_surface,
    load_requests,
    place_tree,
    run_batch,
)


def node(id, parent=None, count=1, relation="on_surface"):
    return dict(
        id=id,
        asset_query="generic asset",
        category="furniture" if parent is None else "manipuland",
        dimensions_m=[1, 1, 1],
        count=count,
        parent=parent,
        relation="floor" if parent is None else relation,
    )


def recipe(members):
    return ComboRecipe.model_validate(
        {"title": "test", "style": "natural", "root_id": "root", "members": members}
    )


def obj(size, surfaces=()):
    return {
        "bbox_min": [-size[0] / 2, -size[1] / 2, 0],
        "bbox_max": [size[0] / 2, size[1] / 2, size[2]],
        "transform": {"translation": [0, 0, 0], "rotation_wxyz": [1, 0, 0, 0]},
        "support_surfaces": list(surfaces),
        "metadata": {},
        "placement_info": None,
    }


def surface(z=1):
    return {
        "surface_id": "S0",
        "transform": {"translation": [0, 0, z], "rotation_wxyz": [1, 0, 0, 0]},
        "bounding_box_min": [-0.5, -0.5, 0],
        "bounding_box_max": [0.5, 0.5, 1],
        "mesh": {
            "vertices": [
                [-0.5, -0.5, 0],
                [0.5, -0.5, 0],
                [0.5, 0.5, 0],
                [-0.5, 0.5, 0],
            ],
            "faces": [[0, 1, 2], [0, 2, 3]],
        },
    }


def test_per_parent_counts_and_parent_before_child():
    r = recipe(
        [node("cushion", "chair"), node("chair", "root", 4, "floor"), node("root")]
    )
    instances = r.instances()
    assert len(instances) == 9
    assert sum(i["spec_id"] == "cushion" for i in instances) == 4
    order = {i["id"]: n for n, i in enumerate(instances)}
    assert all(
        i["parent_id"] is None or order[i["parent_id"]] < order[i["id"]]
        for i in instances
    )


@pytest.mark.parametrize(
    "members",
    [
        [node("root"), node("x", "unknown")],
        [node("root"), node("x", "y"), node("y", "x")],
        [node("root"), node("root")],
        [node("root"), node("x", "root", 64), node("y", "x", 64)],
    ],
)
def test_invalid_tree_rejected(members):
    with pytest.raises(ValidationError):
        recipe(members)


def test_actual_surface_contains_rotated_objects_and_relocates_overlap():
    s = surface()
    small = obj([0.18, 0.18, 0.2])
    placed = {}
    t, xy = fit_on_surface(small, s, [0, 0], 45, placed, set())
    a = {
        **small,
        "transform": {"translation": t[:3, 3].tolist(), "rotation_wxyz": [1, 0, 0, 0]},
    }
    placed["first"] = a
    t2, xy2 = fit_on_surface(small, s, [0, 0], 0, placed, set())
    assert not np.allclose(xy, xy2)
    p, zlo, zhi = bounds(small, t2)
    assert p.bounds[0] >= -0.5 - 1e-6 and p.bounds[2] <= 0.5 + 1e-6
    assert zlo == pytest.approx(1.001)
    assert p.intersection(bounds(a)[0]).area < 1e-7


def test_oversized_object_fails_instead_of_hanging_over_edge():
    with pytest.raises(ValueError, match="No non-overlapping placement"):
        fit_on_surface(obj([2, 2, 0.1]), surface(), [0, 0], 0, {}, set())


def test_tree_preserves_support_ids_and_duplicate_instances():
    r = recipe([node("root"), node("item", "root", 2)])
    template = {"root": obj([1, 1, 1], [surface()]), "item": obj([0.12, 0.12, 0.15])}
    layout = PlacementPlan.model_validate(
        {
            "placements": [
                {"id": "item_000", "xy": [-0.4, 0], "yaw_deg": 0},
                {"id": "item_001", "xy": [0.4, 0], "yaw_deg": 0},
            ]
        }
    )
    placed, relations = place_tree(r, template, layout)
    assert len(placed) == 3
    sid = placed["root_000"]["support_surfaces"][0]["surface_id"]
    assert placed["item_000"]["placement_info"]["parent_surface_id"] == sid
    assert placed["item_001"]["placement_info"]["parent_surface_id"] == sid
    assert placed["item_000"]["metadata"]["combo_parent_id"] == "root_000"


def test_prompt_files_accept_multiline_json_and_reject_duplicate_or_unsafe_ids(
    tmp_path,
):
    p = tmp_path / "prompts.json"
    p.write_text(json.dumps([{"id": "one", "prompt": "桌子\n一个杯子"}, "书架和书"]))
    assert len(load_requests(p)) == 2
    for items in [
        [{"id": "../bad", "prompt": "x"}],
        [{"id": "same", "prompt": "x"}, {"id": "same", "prompt": "y"}],
    ]:
        p.write_text(json.dumps(items))
        with pytest.raises(ValueError):
            load_requests(p)


def test_parallel_jobs_isolate_ports_and_keep_other_results_after_failure(
    monkeypatch, tmp_path
):
    import scenesmith.asset_combos as module

    active = 0
    peak = 0
    lock = threading.Lock()
    ports = []

    def child(command, **kwargs):
        nonlocal active, peak
        spec = json.loads(open(command[-1]).read())
        with lock:
            active += 1
            peak = max(peak, active)
            ports.append(spec["port_base"])
        time.sleep(0.03)
        with lock:
            active -= 1
        return SimpleNamespace(returncode=1 if spec["prompt"] == "fail" else 0)

    monkeypatch.setattr(module.subprocess, "run", child)
    requests = [{"id": str(i), "prompt": "fail" if i == 1 else "ok"} for i in range(3)]
    results = run_batch(requests, tmp_path, {"jobs": 2, "port_base": 22000})
    assert peak == 2 and len(set(ports)) == 3
    assert sum(r["status"] == "completed" for r in results) == 2
    assert sum(r["status"] == "failed" for r in results) == 1
    assert (tmp_path / "batch_summary.json").is_file()


def test_layout_repair_reports_fixed_instance_indices():
    from scenesmith.asset_combos import plan_placements

    r = recipe([node("root"), node("item", "root")])
    templates = {"root": obj([1, 1, 1], [surface()]), "item": obj([0.1, 0.1, 0.1])}

    class Model:
        def __init__(self):
            self.calls = 0

        def json(self, system, user):
            self.calls += 1
            if self.calls == 1:
                return {
                    "placements": [{"instance_index": 9, "xy": [0, 0], "yaw_deg": 0}]
                }
            assert "instance_index exactly once" in user and "item_000" in user
            return {"placements": [{"instance_index": 0, "xy": [0, 0], "yaw_deg": 0}]}

    model = Model()
    assert plan_placements(r, templates, model).placements[0].id == "item_000"
    assert model.calls == 2


def test_layout_invalid_after_repair_is_not_silently_accepted():
    from scenesmith.asset_combos import plan_placements

    r = recipe([node("root"), node("item", "root")])
    templates = {"root": obj([1, 1, 1], [surface()]), "item": obj([0.1, 0.1, 0.1])}
    model = SimpleNamespace(json=lambda *args: {"placements": []})
    with pytest.raises(ValueError, match="instance_index exactly once"):
        plan_placements(r, templates, model)


def test_surface_spawn_offset_does_not_make_static_objects_float():
    s = surface(1.01)
    for point in s["mesh"]["vertices"]:
        point[2] = -0.01
    t, _ = fit_on_surface(obj([0.12, 0.12, 0.15]), s, [0, 0], 0, {}, set())
    assert t[2, 3] == pytest.approx(1.001)


def test_fit_on_surface_checks_actual_footprint_clearance_against_parent_mesh():
    import trimesh

    # Seat cushion with artificially low 0.08m edge clearance, plus a backrest wall at y > 0.35.
    s = surface(0.5)
    s["bounding_box_max"][2] = 0.08
    backrest = trimesh.creation.box(extents=[1.0, 0.2, 0.6])
    backrest.apply_translation([0.0, 0.45, 0.8])

    # Open center of the seat has full clearance above it -> 0.15m object fits.
    t, xy = fit_on_surface(
        obj([0.2, 0.2, 0.15]),
        s,
        [0, 0],
        0,
        {},
        set(),
        parent_mesh=backrest,
        surface_to_parent=np.array(
            [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0.5], [0, 0, 0, 1]], dtype=float
        ),
    )
    assert t[2, 3] == pytest.approx(0.501)

    # Full upper shelf at z = 0.62 (0.12m above seat) still blocks 0.15m object.
    shelf_above = trimesh.creation.box(extents=[1.2, 1.2, 0.05])
    shelf_above.apply_translation([0.0, 0.0, 0.645])
    with pytest.raises(ValueError, match="taller than the selected surface clearance"):
        fit_on_surface(
            obj([0.2, 0.2, 0.15]),
            s,
            [0, 0],
            0,
            {},
            set(),
            parent_mesh=shelf_above,
            surface_to_parent=np.array(
                [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0.5], [0, 0, 0, 1]], dtype=float
            ),
        )


def test_plan_placements_retries_invalid_surface_clearance():
    from scenesmith.asset_combos import plan_placements

    r = recipe([node("root"), node("item", "root")])
    low = surface(0.2)
    low["bounding_box_max"][2] = 0.05
    high = surface(0.8)
    templates = {"root": obj([1, 1, 1], [low, high]), "item": obj([0.1, 0.1, 0.15])}

    class Model:
        def __init__(self):
            self.calls = 0

        def json(self, system, user):
            self.calls += 1
            if self.calls == 1:
                return {
                    "placements": [
                        {
                            "instance_index": 0,
                            "surface_index": 0,
                            "xy": [0, 0],
                            "yaw_deg": 0,
                        }
                    ]
                }
            assert "taller than the selected surface clearance" in user
            return {
                "placements": [
                    {
                        "instance_index": 0,
                        "surface_index": 1,
                        "xy": [0, 0],
                        "yaw_deg": 0,
                    }
                ]
            }

    model = Model()
    plan = plan_placements(r, templates, model)
    assert plan.placements[0].surface_index == 1
    assert model.calls == 2


def test_sam3d_search_and_select_respect_exclude_uids(tmp_path):
    from scenesmith.agent_utils.sam3d_objects import Sam3DObjects

    lib = Sam3DObjects({"cache_dir": str(tmp_path), "llm_rerank": False})
    lib._rows = [
        {
            "object_uid": "pillow_big",
            "name": "throw_pillow",
            "description": "large throw pillow",
            "category": "manipuland",
            "bbox_min_xyz": [-0.3, -0.3, 0.0],
            "bbox_max_xyz": [0.3, 0.3, 0.2],
        },
        {
            "object_uid": "pillow_small",
            "name": "throw_pillow",
            "description": "compact throw pillow",
            "category": "manipuland",
            "bbox_min_xyz": [-0.15, -0.15, 0.0],
            "bbox_max_xyz": [0.15, 0.15, 0.1],
        },
    ]
    first = lib.select("throw pillow", "manipuland", [0.6, 0.6, 0.2])
    assert first["object_uid"] == "pillow_big"
    second = lib.select(
        "throw pillow",
        "manipuland",
        [0.6, 0.6, 0.2],
        exclude_uids=["pillow_big"],
    )
    assert second["object_uid"] == "pillow_small"


def test_plan_and_place_with_recovery_reretrieves_unfit_small_object(tmp_path):
    from scenesmith.asset_combos import plan_and_place_with_recovery

    r = recipe([node("root"), node("item", "root")])
    small_surface = surface(0.5)
    for pt in small_surface["mesh"]["vertices"]:
        pt[0] *= 0.4
        pt[1] *= 0.4
    small_surface["bounding_box_min"] = [-0.2, -0.2, 0]
    small_surface["bounding_box_max"] = [0.2, 0.2, 1]

    oversized_item = obj([0.6, 0.6, 0.15])
    oversized_item["metadata"] = {
        "asset_source": "sam3d_objects",
        "object_uid": "big_uid",
    }
    templates = {"root": obj([1, 1, 1], [small_surface]), "item": oversized_item}

    class Model:
        model = "fake"

        def json(self, system, user):
            if "AssetRevision" in system:
                return {"asset_query": "compact item", "dimensions_m": [0.2, 0.2, 0.1]}
            return {
                "placements": [
                    {
                        "instance_index": 0,
                        "surface_index": 0,
                        "xy": [0, 0],
                        "yaw_deg": 0,
                    }
                ]
            }

    seen_excludes = []

    class Library:
        def select(
            self, query, category, dimensions, vlm, model_name, exclude_uids=None
        ):
            seen_excludes.append(list(exclude_uids or []))
            return {"object_uid": "small_uid"}

        def copy_to(self, row, directory, dimensions):
            return (
                directory / "item.sdf",
                directory / "item.gltf",
                np.array([-0.1, -0.1, 0.0]),
                np.array([0.1, 0.1, 0.1]),
                1.0,
            )

    layout, placed, _ = plan_and_place_with_recovery(
        r,
        templates,
        tmp_path,
        Model(),
        fixed_ids={"root"},
        library=Library(),
    )
    assert seen_excludes == [["big_uid"]]
    assert templates["item"]["metadata"]["object_uid"] == "small_uid"
    assert placed["item_000"]["metadata"]["object_uid"] == "small_uid"


def test_fit_on_surface_falls_back_to_valid_axis_aligned_yaw():
    narrow_surface = surface(0.5)
    for pt in narrow_surface["mesh"]["vertices"]:
        pt[0] *= 0.25  # X in [-0.125, 0.125], width=0.25
        pt[1] *= 0.40  # Y in [-0.20, 0.20], depth=0.40
    narrow_surface["bounding_box_min"] = [-0.125, -0.20, 0]
    narrow_surface["bounding_box_max"] = [0.125, 0.20, 1]

    # Object [0.22, 0.34] only fits at 0/180 deg, NOT at -15 or 90 deg.
    rect = obj([0.22, 0.34, 0.02])
    t, _ = fit_on_surface(rect, narrow_surface, [0, 0], -15.0, {}, set())
    poly, _, _ = bounds(rect, t)
    assert narrow_surface["bounding_box_min"][0] <= poly.bounds[0] + 1e-5
    assert poly.bounds[2] <= narrow_surface["bounding_box_max"][0] + 1e-5


def test_chinese_queries_are_translated_in_one_batch_without_rebuilding_recipe():
    from scenesmith.asset_combos import plan_recipe

    raw = recipe([node("root"), node("item", "root", count=2)]).model_dump()
    raw["members"][0]["asset_query"] = "深胡桃木玄关台，方腿"
    raw["members"][1]["asset_query"] = "暖色杂志，平放"
    raw["members"][1]["notes"] = "保留两本，摆在两侧"
    dimensions = [m["dimensions_m"] for m in raw["members"]]

    class Model:
        calls = 0

        def json(self, system, user):
            self.calls += 1
            if self.calls == 1:
                return raw
            assert json.loads(user) == ["深胡桃木玄关台，方腿", "暖色杂志，平放"]
            return {
                "queries": [
                    "dark walnut console table with square legs",
                    "warm colored magazine lying flat",
                ]
            }

    model = Model()
    result = plan_recipe("中文套件要求", model)
    assert model.calls == 2
    assert [m.asset_query for m in result.members] == [
        "dark walnut console table with square legs",
        "warm colored magazine lying flat",
    ]
    assert [m.dimensions_m for m in result.members] == dimensions
    assert result.members[1].count == 2
    assert result.members[1].parent == "root"
    assert result.members[1].notes == "保留两本，摆在两侧"


def test_english_recipe_needs_no_translation_call():
    from scenesmith.asset_combos import plan_recipe

    raw = recipe([node("root"), node("item", "root")]).model_dump()

    class Model:
        calls = 0

        def json(self, *args):
            self.calls += 1
            assert self.calls == 1
            return raw

    model = Model()
    assert plan_recipe("任意提示词", model).members[1].asset_query == "generic asset"
    assert model.calls == 1


def test_mixed_query_translation_does_not_change_english_members():
    from scenesmith.asset_combos import plan_recipe

    raw = recipe([node("root"), node("item", "root")]).model_dump()
    raw["members"][1]["asset_query"] = "米色小杯"

    class Model:
        calls = 0

        def json(self, system, user):
            self.calls += 1
            if self.calls == 1:
                return raw
            assert json.loads(user) == ["米色小杯"]
            return {"queries": ["small beige ceramic mug"]}

    result = plan_recipe("组合", Model())
    assert result.members[0].asset_query == "generic asset"
    assert result.members[1].asset_query == "small beige ceramic mug"


def test_query_translation_contract_exposes_invalid_output():
    from scenesmith.asset_combos import plan_recipe

    raw = recipe([node("root")]).model_dump()
    raw["members"][0]["asset_query"] = "木桌"

    class Model:
        calls = 0

        def json(self, *args):
            self.calls += 1
            return raw if self.calls == 1 else {"queries": ["还是中文"]}

    with pytest.raises(ValidationError, match="pattern"):
        plan_recipe("桌子", Model())


def test_indexed_layout_maps_reordered_rows_to_exact_long_instance_ids():
    from scenesmith.asset_combos import plan_placements

    group = "navy_books_lower"
    r = recipe([node("root"), node(group, "root", 2)])
    templates = {"root": obj([1, 1, 1], [surface()]), group: obj([0.1, 0.1, 0.1])}

    class Model:
        def json(self, system, user):
            context = json.loads(user)
            assert [p["instance_index"] for p in context["placement_instances"]] == [
                0,
                1,
            ]
            assert [p["id"] for p in context["placement_instances"]] == [
                group + "_000",
                group + "_001",
            ]
            return {
                "placements": [
                    {"instance_index": 1, "xy": [0.5, 0], "yaw_deg": 0},
                    {"instance_index": 0, "xy": [-0.5, 0], "yaw_deg": 0},
                ]
            }

    result = plan_placements(r, templates, Model())
    assert [p.id for p in result.placements] == [group + "_001", group + "_000"]
    placed, _ = place_tree(r, templates, result)
    assert set(placed) == {"root_000", group + "_000", group + "_001"}
    assert all("instance_index" not in p for p in result.model_dump()["placements"])


@pytest.mark.parametrize("indices", [[0, 0], [0, 2], [0]])
def test_indexed_layout_rejects_duplicate_missing_or_unknown_indices(indices):
    from scenesmith.asset_combos import plan_placements

    r = recipe([node("root"), node("books", "root", 2)])
    templates = {"root": obj([1, 1, 1], [surface()]), "books": obj([0.1, 0.1, 0.1])}
    model = SimpleNamespace(
        json=lambda *args: {
            "placements": [
                {"instance_index": i, "xy": [0, 0], "yaw_deg": 0} for i in indices
            ]
        }
    )
    with pytest.raises(ValueError, match="instance_index exactly once"):
        plan_placements(r, templates, model)
