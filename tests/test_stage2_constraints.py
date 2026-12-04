"""Offline Stage 2 geometry, transaction hooks and surface manifest contract."""

import json

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from shapely.geometry import LineString, Point, Polygon, box

from scenesmith.navigation.corridor_anchor import AnchoredNavPlan, extract_layout_2d
from scenesmith.navigation.stage2_constraints import (
    Stage2Constraints,
    Stage2NavManifest,
    bbox_projection,
    build_stage2_nav_prompt_block,
    is_blacklisted_asset,
    push_bbox_outward,
    render_stage2_preview,
    violates_corridor_keepout,
    violates_landmark_proximity,
)

ROOT = Path(__file__).resolve().parents[1]


def plan():
    return AnchoredNavPlan.model_validate_json(
        (ROOT / "outputs/nav_stage1/sample_02/anchored_plan.json").read_text()
    )


def pose(x=0, y=0, z=0, yaw=0):
    t = np.eye(4)
    a = np.radians(yaw)
    t[:2, :2] = [[np.cos(a), -np.sin(a)], [np.sin(a), np.cos(a)]]
    t[:3, 3] = [x, y, z]
    return t


@pytest.mark.parametrize("size,yaw", [(0.2, 0), (0.9, 0), (1.2, 35)])
def test_real_bbox_pushed_out_by_overlap_plus_margin(size, yaw):
    bounds = ([-size / 2, -size / 2, 0], [size / 2, size / 2, 1])
    corridor = list(box(-3, -0.5, 3, 0.5).exterior.coords)
    result = push_bbox_outward(
        bounds, pose(y=0.7, yaw=yaw), [corridor], box(-4, -4, 4, 4), (0, 1)
    )
    footprint = bbox_projection(bounds, result)
    assert box(-4, -4, 4, 4).covers(footprint)
    assert not Polygon(corridor).intersects(footprint)
    if size > 0.2:
        assert footprint.distance(Polygon(corridor)) == pytest.approx(0.05)
    else:
        assert result[1, 3] == 0.7  # No overlap: preserve anchor.


def test_infeasible_real_bbox_exposes_error():
    with pytest.raises(ValueError, match="cannot fit"):
        push_bbox_outward(
            ([-1, -1, 0], [1, 1, 1]),
            pose(y=0.7),
            [list(box(-3, -0.5, 3, 0.5).exterior.coords)],
            box(-4, -1, 4, 1),
            (0, 1),
        )


@pytest.mark.parametrize("bottom,expected", [(0, True), (0.61, False), (-0.5, False)])
def test_robot_height_slice(bottom, expected):
    p = plan()
    p.corridor_keepout_polys = [list(box(-1, -1, 1, 1).exterior.coords)]
    assert (
        violates_corridor_keepout(([-0.2, -0.2, 0], [0.2, 0.2, 0.2]), pose(z=bottom), p)
        == expected
    )


def test_rotated_bbox_height_slab():
    matrix = pose()
    angle = np.radians(60)
    matrix[:3, :3] = [
        [np.cos(angle), 0, np.sin(angle)],
        [0, 1, 0],
        [-np.sin(angle), 0, np.cos(angle)],
    ]
    bounds = ([-0.5, -0.2, 0], [0.5, 0.2, 2])
    full = bbox_projection(bounds, matrix)
    sliced = bbox_projection(bounds, matrix, (0.03, 0.2))
    assert not sliced.is_empty
    assert full.covers(sliced)
    assert sliced.area < full.area


@pytest.mark.parametrize(
    "name,expected",
    [
        ("Brass FLOOR-LAMP", True),
        ("floor_lamp", True),
        ("table lamp", False),
        ("floor lampshade", False),
    ],
)
def test_blacklist_phrase_normalization(name, expected):
    assert is_blacklisted_asset({"name": name}, ["floor lamp"]) == expected


def context(tmp_path, surface=False):
    from pydrake.all import RigidTransform

    from scenesmith.agent_utils.room import ObjectType, RoomScene, SceneObject, UniqueID

    p = plan()
    # Keep a roomy fake room and one generic synthetic landmark.
    p.room_id_map = {"logical": "actual"}
    lm = p.landmark_anchors[0]
    lm.room_id = "actual"
    lm.position_xy = (1, 2)
    lm.asset_query = "test marker"
    lm.placement_level = "surface" if surface else "floor"
    lm.support_asset_query = "test support" if surface else None
    p.landmark_anchors = [lm]
    p.blocking_zones = []
    s = p.anchored_segments[lm.anchor_seg_id]
    s.room_id = "actual"
    s.start_xy = (-1, 0)
    s.end_xy = (1, 0)
    p.corridor_keepout_polys = [list(box(-2, -0.5, 2, 0.5).exterior.coords)]
    p.distractor_blacklist = ["test marker", "test support"]
    data = {
        "rooms": [{"id": "actual", "type": "arbitrary room"}],
        "placed_rooms": [
            {
                "room_id": "actual",
                "position": [-4, -4],
                "width": 8,
                "depth": 8,
                "walls": [],
            }
        ],
    }
    house = SimpleNamespace(
        to_dict=lambda: data,
        get_placed_room=lambda _: SimpleNamespace(position=(-4, -4), width=8, depth=8),
        get_room_spec=lambda _: SimpleNamespace(
            room_type="arbitrary room", prompt="arbitrary style"
        ),
    )
    scene = RoomScene(room_geometry=None, scene_dir=tmp_path, room_id="actual")
    ctx = Stage2Constraints(p, house, scene)
    scene.nav_constraints = ctx
    asset = SceneObject(
        object_id=UniqueID("asset"),
        object_type=ObjectType.FURNITURE,
        name="test support" if surface else "test marker",
        description="a mock asset",
        transform=RigidTransform(),
        bbox_min=np.array([-0.1, -0.1, 0]),
        bbox_max=np.array([0.1, 0.1, 0.9]),
    )
    specs = {
        "assets": [
            {
                "id": lm.id,
                "query": lm.support_asset_query if surface else lm.asset_query,
                "dimensions": [0.2, 0.2, 0.9],
            }
        ]
    }
    calls = []

    def generate(request):
        calls.append(request)
        return SimpleNamespace(successful_assets=[asset], failed_assets=[])

    manager = SimpleNamespace(
        cfg=SimpleNamespace(openai=SimpleNamespace(model="mock")),
        vlm_service=SimpleNamespace(create_completion=lambda **_: json.dumps(specs)),
        generate_assets=generate,
    )
    return ctx, scene, manager, calls


@pytest.mark.parametrize("surface", [False, True])
def test_preplacement_exempts_landmark_from_blacklist_and_records_support(
    tmp_path, surface
):
    ctx, scene, manager, calls = context(tmp_path, surface)
    manifest = ctx.preplace(manager)
    record = manifest.placed_landmarks[0]
    assert len(calls) == 1
    assert record.placement_level == ("surface" if surface else "floor")
    actual_id = record.support_object_id if surface else record.object_id
    assert actual_id in manifest.locked_object_ids
    assert (record.object_id is None) == surface
    assert (record.support_object_id is None) != surface
    obj = scene.get_object(actual_id)
    assert obj.immutable and obj.metadata["nav_locked"]
    assert not violates_corridor_keepout(
        (obj.bbox_min, obj.bbox_max), ctx.world_pose(obj), ctx.plan
    )
    assert Stage2NavManifest.model_validate_json(manifest.model_dump_json()) == manifest


def test_transactions_reject_moving_deleting_scaling_and_restore_of_locks(tmp_path):
    from pydrake.all import RigidTransform

    ctx, scene, manager, _ = context(tmp_path)
    manifest = ctx.preplace(manager)
    oid = manifest.locked_object_ids[0]
    with pytest.raises(ValueError, match="locked"):
        scene.move_object(oid, RigidTransform([0, 0, 0]))
    with pytest.raises(ValueError, match="locked"):
        scene.remove_object(oid)
    with pytest.raises(ValueError, match="locked"):
        ctx.check_rescale(oid, 2)
    state = scene.to_state_dict()
    ctx.check_restore(state)
    corrupted = deepcopy(state)
    corrupted["objects"].pop(oid)
    with pytest.raises(KeyError):
        scene.restore_from_state_dict(corrupted)
    assert scene.get_object(oid) is not None  # Transaction rejected before mutation.


def test_scene_add_rejects_corridor_and_blacklist(tmp_path):
    from pydrake.all import RigidTransform

    from scenesmith.agent_utils.room import ObjectType, SceneObject, UniqueID

    ctx, scene, _, _ = context(tmp_path)
    obj = SceneObject(
        object_id=UniqueID("background"),
        object_type=ObjectType.FURNITURE,
        name="generic cabinet",
        description="",
        transform=RigidTransform(),
        bbox_min=np.array([-0.2, -0.2, 0]),
        bbox_max=np.array([0.2, 0.2, 1]),
    )
    with pytest.raises(ValueError, match="corridor"):
        scene.add_object(obj)
    # Within 1.5m of landmark (1, 2) in same room -> rejected by proximity blacklist.
    obj.transform = RigidTransform([2, 2, 0])
    obj.name = "test marker"
    assert violates_landmark_proximity(
        obj,
        bbox_projection((obj.bbox_min, obj.bbox_max), ctx.world_pose(obj)),
        "actual",
        ctx.plan,
    )
    with pytest.raises(ValueError, match="blacklist|proximity"):
        scene.add_object(obj)
    # Cross-room with same XY is allowed.
    assert not violates_landmark_proximity(
        obj,
        bbox_projection((obj.bbox_min, obj.bbox_max), ctx.world_pose(obj)),
        "other_room",
        ctx.plan,
    )
    # >= 1.5m away from landmark (1, 2) in same room -> allowed.
    obj.transform = RigidTransform([-2, 2, 0])
    assert not violates_landmark_proximity(
        obj,
        bbox_projection((obj.bbox_min, obj.bbox_max), ctx.world_pose(obj)),
        "actual",
        ctx.plan,
    )
    scene.add_object(obj)
    with pytest.raises(ValueError, match="blacklist|proximity"):
        scene.move_object(obj.object_id, RigidTransform([2, 2, 0]))
    with pytest.raises(ValueError, match="corridor"):
        scene.move_object(obj.object_id, RigidTransform())
    assert np.allclose(obj.transform.translation(), [-2, 2, 0])


def test_local_to_world_conversion_and_preview(tmp_path):
    ctx, scene, manager, _ = context(tmp_path)
    manifest = ctx.preplace(manager)
    # This synthetic fixture has one keepout polygon; expose its one path segment.
    prompt_plan = ctx.plan.model_copy(
        update={"anchored_segments": [ctx.plan.anchored_segments[-1]]}
    )
    block = build_stage2_nav_prompt_block(
        prompt_plan,
        "actual",
        manifest.model_dump(),
        room_polygon=ctx.room,
        room_origin=ctx.origin,
    )
    assert "Locked" in block and manifest.locked_object_ids[0] in block
    obj = next(iter(scene.objects.values()))
    obj_pose = ctx.world_pose(obj)
    assert obj_pose[:2, 3] == pytest.approx(
        obj.transform.translation()[:2] + ctx.origin
    )
    png = tmp_path / "stage2.png"
    render_stage2_preview(
        ctx.layout,
        ctx.plan,
        [
            {
                "name": obj.name,
                "bbox": (obj.bbox_min, obj.bbox_max),
                "pose": obj_pose,
                "kind": "landmark",
            }
        ],
        png,
    )
    assert png.read_bytes().startswith(b"\x89PNG")


def test_native_background_retrieval_filter_and_default_behavior(tmp_path):
    from scenesmith.agent_utils.asset_manager import (
        AssetGenerationRequest,
        AssetGenerationResult,
        AssetManager,
    )
    from scenesmith.agent_utils.room import ObjectType

    ctx, scene, mock, _ = context(tmp_path)
    asset = mock.generate_assets(None).successful_assets[0]
    # Requested alias is harmless; the actual library identity is blacklisted.
    asset.name = "decorative furnishing"
    asset.description = "generic decor"
    asset.metadata = {"asset_source": "sam3d_objects", "object_uid": "test-id"}
    manager = AssetManager.__new__(AssetManager)
    manager.general_asset_source = "sam3d_objects"
    manager.router = None
    manager.sam3d_objects = SimpleNamespace(
        rows=[{"object_uid": "test-id", "name": "test marker", "description": ""}]
    )
    manager._retrieve_sam3d_objects = lambda _: AssetGenerationResult(
        successful_assets=[asset], failed_assets=[]
    )
    request = AssetGenerationRequest(
        ["decor"], ["decor"], ObjectType.FURNITURE, [[0.2, 0.2, 0.9]]
    )
    original = deepcopy(asset.metadata)
    assert manager.generate_assets(request).successful_assets == [asset]
    assert asset.metadata == original  # No optional hook, unchanged metadata.
    # Retrieval no longer filters blacklisted items globally; it still attaches intrinsic metadata
    # so placement-time proximity checks and Stage 6 verification see the real asset name.
    result = manager.generate_assets(request, nav_plan=ctx.plan)
    assert result.successful_assets == [asset]
    assert not result.failed_assets
    assert asset.metadata["asset_name"] == "test marker"


def test_shared_asset_rescale_checks_locked_sibling(tmp_path):
    from scenesmith.agent_utils.room import copy_scene_object_with_new_pose

    ctx, scene, manager, _ = context(tmp_path)
    manifest = ctx.preplace(manager)
    locked = scene.get_object(manifest.locked_object_ids[0])
    background = copy_scene_object_with_new_pose(scene, locked, x=-2, y=2, z=0)
    background.name = "plain furnishing"
    background.metadata = {}
    background.immutable = False
    scene.add_object(background)
    with pytest.raises(ValueError, match="locked"):
        ctx.check_rescale(background.object_id, 0.5)


def test_native_scene_without_navigation_keeps_original_behavior(tmp_path):
    from pydrake.all import RigidTransform

    from scenesmith.agent_utils.room import ObjectType, RoomScene, SceneObject, UniqueID

    scene = RoomScene(room_geometry=None, scene_dir=tmp_path)
    assert scene.nav_constraints is None
    obj = SceneObject(
        object_id=UniqueID("ordinary"),
        object_type=ObjectType.FURNITURE,
        name="ordinary",
        description="",
        transform=RigidTransform(),
        bbox_min=None,
        bbox_max=None,
    )
    scene.add_object(obj)
    assert scene.move_object(obj.object_id, RigidTransform([1, 2, 3]))
    assert "nav_constraints" not in scene.to_state_dict()
    assert scene.remove_object(obj.object_id)


def test_snap_rejection_preserves_original_pose(monkeypatch, tmp_path):
    from pydrake.all import RigidTransform

    import scenesmith.furniture_agents.tools.scene_tools as module

    from scenesmith.agent_utils.room import ObjectType, SceneObject, UniqueID

    ctx, scene, _, _ = context(tmp_path)
    obj = SceneObject(
        object_id=UniqueID("background"),
        object_type=ObjectType.FURNITURE,
        name="plain cabinet",
        description="",
        transform=RigidTransform([2, 2, 0]),
        bbox_min=np.array([-0.1, -0.1, 0]),
        bbox_max=np.array([0.1, 0.1, 1]),
    )
    scene.add_object(obj)
    tools = module.SceneTools.__new__(module.SceneTools)
    tools.scene = scene
    tools.cfg = SimpleNamespace()
    scene.room_geometry = SimpleNamespace(wall_normals={})
    tools._validate_snap_inputs = lambda **_: (obj, obj)

    def mutate_copy(**kwargs):
        kwargs["obj"].transform = RigidTransform([0, 0, 0])

    monkeypatch.setattr(module, "resolve_collision_if_penetrating", mutate_copy)
    tools._compute_and_apply_orientation = lambda **_: (False, 0)
    monkeypatch.setattr(
        module, "select_and_execute_snap_algorithm", lambda **_: (np.zeros(3), 0)
    )
    with pytest.raises(ValueError, match="corridor"):
        tools._snap_to_object_impl("background", "background", "none")
    assert obj.transform.translation() == pytest.approx([2, 2, 0])


def test_generic_blocker_places_width_across_route(tmp_path):
    from copy import copy

    from scenesmith.navigation.corridor_anchor import BlockingZone

    ctx, scene, manager, _ = context(tmp_path)
    ctx.room = box(-4, -4, 3.1, 4)
    segment = ctx.plan.anchored_segments[0]
    segment.room_id = "actual"
    segment.end_xy = (2, 0)
    segment.yaw_deg = 0
    ctx.plan.blocking_zones = [
        BlockingZone(
            seg_id=0,
            room_id="actual",
            blocked_by_wall=False,
            position_xy=(2.8, 0),
            # Reserve the whole 90-degree-rotated furnishing, not just a cue strip.
            polygon_xy=list(box(2.65, -0.6, 2.95, 0.6).exterior.coords),
        )
    ]
    base = manager.generate_assets(None).successful_assets[0]
    blocker = copy(base)
    blocker.name = "narrow furnishing"
    blocker.description = "generic floor furnishing"
    blocker.bbox_min = np.array([-0.55, -0.135, 0])
    blocker.bbox_max = np.array([0.55, 0.135, 0.8])
    lm = ctx.plan.landmark_anchors[0]
    specs = {
        "assets": [
            {"id": lm.id, "query": lm.asset_query, "dimensions": [0.2, 0.2, 0.9]},
            {"id": "0", "query": blocker.name, "dimensions": [1.1, 0.27, 0.8]},
        ]
    }
    manager.vlm_service.create_completion = lambda **_: json.dumps(specs)
    manager.generate_assets = lambda request: SimpleNamespace(
        successful_assets=[base if request.short_names[0] == base.name else blocker],
        failed_assets=[],
    )
    manifest = ctx.preplace(manager)
    record = manifest.placed_blockers[0]
    assert record.yaw_deg == 90
    obj = scene.get_object(record.object_id)
    poly = bbox_projection((obj.bbox_min, obj.bbox_max), ctx.world_pose(obj))
    assert ctx.room.covers(poly)
    assert Polygon(ctx.plan.blocking_zones[0].polygon_xy).covers(poly)
    assert poly.bounds[2] - poly.bounds[0] == pytest.approx(0.27)
    assert record.object_id in manifest.locked_object_ids


def test_preplace_retries_landmark_with_excluded_uid_when_too_large(tmp_path):
    from copy import copy

    ctx, scene, manager, calls = context(tmp_path)
    lm = ctx.plan.landmark_anchors[0]
    ctx.room = box(-4, -4, 4, 2.5)

    big_desk = manager.generate_assets(None).successful_assets[0]
    calls.clear()
    big_desk.name = "big_desk"
    big_desk.bbox_min = np.array([-0.8, -0.8, 0.0])
    big_desk.bbox_max = np.array([0.8, 0.8, 0.75])
    big_desk.metadata = {"object_uid": "big_desk_uid"}

    small_desk = copy(big_desk)
    small_desk.name = "compact_desk"
    small_desk.bbox_min = np.array([-0.3, -0.3, 0.0])
    small_desk.bbox_max = np.array([0.3, 0.3, 0.75])
    small_desk.metadata = {"object_uid": "compact_desk_uid"}

    specs = {
        "assets": [
            {"id": lm.id, "query": lm.asset_query, "dimensions": [1.6, 1.6, 0.75]}
        ]
    }
    manager.vlm_service.create_completion = lambda **_: json.dumps(specs)

    def generate(request):
        calls.append(request)
        if request.exclude_uids and "big_desk_uid" in request.exclude_uids:
            return SimpleNamespace(successful_assets=[small_desk], failed_assets=[])
        return SimpleNamespace(successful_assets=[big_desk], failed_assets=[])

    manager.generate_assets = generate
    manifest = ctx.preplace(manager)
    assert len(calls) == 2
    assert calls[0].exclude_uids is None
    assert calls[1].exclude_uids == ["big_desk_uid"]
    assert calls[1].desired_dimensions[0][0] < 1.6
    assert len(manifest.placed_landmarks) == 1
    assert (
        scene.get_object(manifest.placed_landmarks[0].object_id).metadata["object_uid"]
        == "compact_desk_uid"
    )


def test_preplace_retries_blocker_with_clean_rollback_and_vlm_revision(tmp_path):
    from copy import copy

    from scenesmith.navigation.corridor_anchor import BlockingZone

    ctx, scene, manager, _ = context(tmp_path)
    ctx.room = box(-4, -4, 3.2, 4)
    segment = ctx.plan.anchored_segments[0]
    segment.room_id = "actual"
    segment.end_xy = (2, 0)
    segment.yaw_deg = 0
    ctx.plan.blocking_zones = [
        BlockingZone(
            seg_id=0,
            room_id="actual",
            blocked_by_wall=False,
            position_xy=(2.8, 0),
            polygon_xy=list(box(2.65, -0.45, 2.95, 0.45).exterior.coords),
        )
    ]
    lm = ctx.plan.landmark_anchors[0]
    base = manager.generate_assets(None).successful_assets[0]
    base.metadata = {"object_uid": "marker_uid"}

    bad_blocker = copy(base)
    bad_blocker.name = "oversized_cabinet"
    bad_blocker.bbox_min = np.array([-0.5, -0.6, 0.0])
    bad_blocker.bbox_max = np.array([0.5, 0.6, 0.8])
    bad_blocker.metadata = {"object_uid": "bad_cabinet_uid"}

    good_blocker = copy(base)
    good_blocker.name = "compact_side_table"
    good_blocker.bbox_min = np.array([-0.4, -0.12, 0.0])
    good_blocker.bbox_max = np.array([0.4, 0.12, 0.7])
    good_blocker.metadata = {"object_uid": "good_table_uid"}

    initial_specs = {
        "assets": [
            {"id": lm.id, "query": lm.asset_query, "dimensions": [0.2, 0.2, 0.9]},
            {"id": "0", "query": "large cabinet", "dimensions": [1.0, 1.2, 0.8]},
        ]
    }
    revised_spec = {"query": "compact side table", "dimensions": [0.8, 0.24, 0.7]}

    def create_completion(**kwargs):
        msg = kwargs["messages"][1]["content"]
        if "failed_dimensions" in msg:
            return json.dumps(revised_spec)
        return json.dumps(initial_specs)

    seen_blocker_requests = []

    def generate(request):
        if request.short_names[0] == lm.asset_query:
            return SimpleNamespace(successful_assets=[base], failed_assets=[])
        seen_blocker_requests.append(request)
        if request.exclude_uids and "bad_cabinet_uid" in request.exclude_uids:
            return SimpleNamespace(successful_assets=[good_blocker], failed_assets=[])
        return SimpleNamespace(successful_assets=[bad_blocker], failed_assets=[])

    manager.vlm_service.create_completion = create_completion
    manager.generate_assets = generate
    manifest = ctx.preplace(manager)
    assert len(seen_blocker_requests) == 2
    assert seen_blocker_requests[1].exclude_uids == ["bad_cabinet_uid"]
    assert seen_blocker_requests[1].short_names == ["compact side table"]
    assert len(manifest.placed_blockers) == 1
    assert len(scene.objects) == 2
    assert manifest.locked_object_ids == [
        manifest.placed_landmarks[0].object_id,
        manifest.placed_blockers[0].object_id,
    ]


def prompt_fixture(room_id):
    p = plan()
    data = json.loads(
        (
            ROOT / "outputs/nav_stage1/sample_02/layout_attempt_1/house_layout.json"
        ).read_text()
    )
    layout = extract_layout_2d(data)
    room = Polygon(next(r.polygon_xy for r in layout.rooms if r.id == room_id))
    placed = next(r for r in data["placed_rooms"] if r["room_id"] == room_id)
    origin = np.array(placed["position"]) + [placed["width"] / 2, placed["depth"] / 2]
    records = Stage2NavManifest().model_dump()
    for lm in p.landmark_anchors:
        records["placed_landmarks"].append(
            dict(
                landmark_id=lm.id,
                role=lm.role,
                room_id=lm.room_id,
                placement_level=lm.placement_level,
                object_id="locked_target",
                support_object_id=None,
                position_xy=lm.position_xy,
                yaw_deg=lm.yaw_deg,
            )
        )
    for zone in p.blocking_zones:
        if not zone.blocked_by_wall:
            records["placed_blockers"].append(
                dict(
                    seg_id=zone.seg_id,
                    room_id=zone.room_id,
                    object_id="locked_blocker",
                    position_xy=zone.position_xy,
                    yaw_deg=90,
                )
            )
    return p, room, origin, records


@pytest.mark.parametrize("room_id", ["hallway", "living_room"])
def test_prompt_local_two_decimal_and_compact(room_id):
    import re

    p, room, origin, records = prompt_fixture(room_id)
    original = p.model_dump_json()
    block = build_stage2_nav_prompt_block(
        p, room_id, records, room_polygon=room, room_origin=origin
    )
    assert len(block) < 1500
    assert "Room-center world offset" not in block
    assert "world XY" not in block
    assert "Route:" not in block and "[[" not in block
    assert "local_bbox" not in block
    assert "z=[0.03, 0.60]m" in block
    assert all(
        len(match.split(".")[-1]) == 2 for match in re.findall(r"-?\d+\.\d+", block)
    )
    assert (
        p.model_dump_json() == original
    )  # Prompt rounding cannot mutate exact geometry.
    if room_id == "hallway":
        assert "Locked key objects: none" in block
        assert block.count("Locked key objects") == 1
        assert "locked_target" not in block and "locked_blocker" not in block
        assert "(-0.65, 0.13) -> (0.60, 0.13)" in block
        assert "- seg 4 (" not in block
    else:
        assert "(-2.40, 0.13) -> (-1.20, 0.13)" in block
        assert "locked_target: kind=landmark, local (-1.20, 2.08)" in block
        assert "locked_blocker: kind=blocker, local (-0.40, 0.13)" in block
        assert "standing lamp, arc lamp, floor lamp" in block
        assert "1.50m" in block
        assert "Forbidden background asset phrases" not in block
        assert "normal residential density" in block


@pytest.mark.parametrize("angle", [45, 90, 135])
def test_prompt_selects_by_capsule_intersection_in_local_coordinates(angle):
    p = plan()
    start = np.array([10.0, 20.0])
    end = start + 2 * np.array([np.cos(np.radians(angle)), np.sin(np.radians(angle))])
    moving = p.anchored_segments[0].model_copy(
        update=dict(
            seg_id=7,
            room_id="different_room",
            start_xy=tuple(start),
            end_xy=tuple(end),
            effective_length_m=2.0,
            yaw_deg=float(angle),
        )
    )
    distant = moving.model_copy(
        update=dict(
            seg_id=8, room_id="current_room", start_xy=(50.0, 50.0), end_xy=(52.0, 50.0)
        )
    )
    p.anchored_segments = [moving, distant]
    capsules = [
        LineString([s.start_xy, s.end_xy]).buffer(0.5) for s in (moving, distant)
    ]
    p.corridor_keepout_polys = [list(c.exterior.coords) for c in capsules]
    room = box(9.5, 20.0, 11.5, 21.5)
    origin = np.array([10.5, 20.75])
    block = build_stage2_nav_prompt_block(
        p,
        "current_room",
        Stage2NavManifest().model_dump(),
        room_polygon=room,
        room_origin=origin,
    )
    assert f"- seg 7 (straight, yaw={angle:.2f}°): (-0.50, -0.75)" in block
    assert "- seg 8 (" not in block  # Matching room ID alone is insufficient.
    local_end = end - origin
    assert (
        f"-> ({local_end[0]:.2f}, {local_end[1]:.2f}), clearance_radius=0.50m" in block
    )
    assert "local_bbox" not in block


def test_prompt_surface_support_and_empty_blacklist():
    p, room, origin, records = prompt_fixture("living_room")
    record = records["placed_landmarks"][0]
    record.update(
        placement_level="surface", object_id=None, support_object_id="support_17"
    )
    p.distractor_blacklist = []
    block = build_stage2_nav_prompt_block(
        p, "living_room", records, room_polygon=room, room_origin=origin
    )
    assert "support_17: kind=surface_support, local (-1.20, 2.08)" in block
    assert "None" not in block and "null" not in block
    assert "do not move, delete, rescale, or duplicate" in block


def test_prompt_summary_does_not_replace_exact_polygon_interception():
    from shapely.geometry import LineString

    p = plan()
    segment = p.anchored_segments[0].model_copy(
        update=dict(
            start_xy=(0.0, 0.0),
            end_xy=(2.0, 2.0),
            yaw_deg=45.0,
            effective_length_m=np.sqrt(8.0),
        )
    )
    p.anchored_segments = [segment]
    exact = LineString([segment.start_xy, segment.end_xy]).buffer(0.5)
    p.corridor_keepout_polys = [list(exact.exterior.coords)]
    original = p.model_dump_json()
    build_stage2_nav_prompt_block(
        p,
        segment.room_id,
        Stage2NavManifest().model_dump(),
        room_polygon=box(-1, -1, 3, 3),
        room_origin=(1.0, 1.0),
    )
    assert p.model_dump_json() == original
    tiny = ([-0.001, -0.001, 0], [0.001, 0.001, 0.2])
    # Inside the capsule AABB but outside the exact diagonal capsule is allowed.
    assert box(*exact.bounds).contains(Point(0, 2))
    assert not violates_corridor_keepout(tiny, pose(0, 2), p)
    # A small intrusion inside a rounded cap must still be intercepted.
    near_cap = np.array([2.0, 2.0]) + np.array([1.0, 1.0]) / np.sqrt(2) * 0.495
    assert violates_corridor_keepout(tiny, pose(*near_cap), p)


def test_tight_gap_landmark_desk_fits_when_plus_y_faces_south(tmp_path):
    # Reproduces scene_05_bedroom_study (study room North wall gap = 4.20 - 3.518 = 0.682m).
    ctx, _, manager, _ = context(tmp_path)
    ctx.room = box(3.85, 0.0, 7.35, 4.20)
    ctx.plan.corridor_keepout_polys = [
        list(box(5.2, 0.968, 6.2, 3.518).exterior.coords)
    ]
    lm = ctx.plan.landmark_anchors[0]
    lm.position_xy = (5.7, 3.818)
    lm.yaw_deg = 180.0
    lm.asset_query = "desk"
    segment = ctx.plan.anchored_segments[lm.anchor_seg_id]
    segment.start_xy = (5.7, 1.468)
    segment.end_xy = (5.7, 3.018)
    segment.yaw_deg = 90.0

    desk = manager.generate_assets(None).successful_assets[0]
    desk.name = "writing_desk"
    desk.bbox_min = np.array([-0.6, -0.3, 0.0])
    desk.bbox_max = np.array([0.6, 0.3, 0.75])
    desk.metadata = {"object_uid": "writing_desk-test"}
    manager.vlm_service.create_completion = lambda **_: json.dumps(
        {"assets": [{"id": lm.id, "query": "desk", "dimensions": [1.2, 0.6, 0.75]}]}
    )
    manager.generate_assets = lambda *_: SimpleNamespace(
        successful_assets=[desk], failed_assets=[]
    )
    manifest = ctx.preplace(manager)
    assert len(manifest.placed_landmarks) == 1
    placed = ctx.scene.get_object(manifest.placed_landmarks[0].object_id)
    footprint = bbox_projection(
        (placed.bbox_min, placed.bbox_max), ctx.world_pose(placed)
    )
    assert ctx.room.buffer(1e-8).covers(footprint)
    assert footprint.bounds[2] - footprint.bounds[0] == pytest.approx(1.2)
    assert footprint.bounds[3] - footprint.bounds[1] == pytest.approx(0.6)


def test_push_bbox_outward_relaxes_margin_in_tight_corridor_wall_gap():
    # Desk is 0.66m deep in a 0.682m gap: overlaps corridor by 0.01m; 5cm margin would hit wall,
    # while smaller positive margin fits cleanly inside room without intersecting corridor.
    bounds = ([-0.6, -0.33, 0.0], [0.6, 0.33, 0.75])
    corridor = list(box(5.2, 0.968, 6.2, 3.518).exterior.coords)
    room = box(3.85, 0.0, 7.35, 4.20)
    result = push_bbox_outward(
        bounds, pose(x=5.7, y=3.838, yaw=180.0), [corridor], room, (0, 1)
    )
    footprint = bbox_projection(bounds, result)
    assert room.buffer(1e-8).covers(footprint)
    assert not Polygon(corridor).intersects(footprint)


def test_preplace_detour_obstacle_locks_and_checks_height(tmp_path):
    from scenesmith.navigation.corridor_anchor import DetourObstacleZone
    from scenesmith.navigation.stage2_constraints import build_stage2_nav_prompt_block

    ctx, _, manager, _ = context(tmp_path)
    ctx.room = box(-4, -4, 6, 6)
    ctx.plan.corridor_keepout_polys = [list(box(-2, -0.35, 0, 0.35).exterior.coords)]
    ctx.plan.landmark_anchors = []
    ctx.plan.blocking_zones = []
    zone = DetourObstacleZone(
        id="det_0",
        room_id="actual",
        pattern="jog",
        seg_id=0,
        position_xy=(0.95, 0.08),
        yaw_deg=90.0,
        max_width_m=0.6,
        max_depth_m=0.6,
        polygon_xy=list(box(0.65, -0.22, 1.25, 0.38).exterior.coords),
        asset_hint="ottoman",
    )
    ctx.plan.detour_obstacles = [zone]

    ottoman = manager.generate_assets(None).successful_assets[0]
    ottoman.name = "round_ottoman"
    ottoman.bbox_min = np.array([-0.25, -0.25, 0.0])
    ottoman.bbox_max = np.array([0.25, 0.25, 0.42])
    ottoman.metadata = {"object_uid": "ottoman-uid-1"}
    manager.vlm_service.create_completion = lambda **_: json.dumps(
        {
            "assets": [
                {"id": "det_0", "query": "ottoman", "dimensions": [0.5, 0.5, 0.42]}
            ]
        }
    )
    manager.generate_assets = lambda *_: SimpleNamespace(
        successful_assets=[ottoman], failed_assets=[]
    )
    manifest = ctx.preplace(manager)
    assert len(manifest.placed_detour_obstacles) == 1
    rec = manifest.placed_detour_obstacles[0]
    assert rec.id == "det_0"
    assert rec.object_id in manifest.locked_object_ids
    with pytest.raises(ValueError, match="locked"):
        ctx.check_mutable(rec.object_id)
    prompt_plan = ctx.plan.model_copy(
        update={"anchored_segments": [ctx.plan.anchored_segments[-1]]}
    )
    block = build_stage2_nav_prompt_block(
        prompt_plan,
        "actual",
        manifest.model_dump(),
        room_polygon=ctx.room,
        room_origin=ctx.origin,
    )
    assert "kind=detour_obstacle" in block


@pytest.mark.parametrize("kind", ["blocker", "detour_obstacle"])
@pytest.mark.parametrize("yaw", [0, 45, 90])
def test_obstacle_rejects_partial_zone_overlap_before_locking(tmp_path, kind, yaw):
    ctx, scene, manager, _ = context(tmp_path)
    ctx.plan.distractor_blacklist = []
    asset = manager.generate_assets(None).successful_assets[0]
    asset.name = "obstacle"
    asset.bbox_min = np.array([-0.3, -0.1, 0])
    asset.bbox_max = np.array([0.3, 0.1, 0.7])
    zone = box(0.8, 1.8, 1.2, 2.2)
    footprint = bbox_projection(
        (asset.bbox_min, asset.bbox_max), pose(x=1, y=2, yaw=yaw)
    )
    assert zone.contains(footprint.centroid)
    assert zone.intersects(footprint) and not zone.covers(footprint)

    with pytest.raises(ValueError, match="fully contained.*navigation zone"):
        ctx._place(asset, (1, 2), yaw, (0, 1), kind, required_zone_poly=zone)

    assert not scene.objects
    assert not ctx.locked
    assert not ctx.manifest.locked_object_ids


@pytest.mark.parametrize("kind", ["blocker", "detour_obstacle"])
@pytest.mark.parametrize("yaw", [0, 45, 90])
def test_obstacle_accepts_whole_rotated_footprint_on_zone_boundary(tmp_path, kind, yaw):
    ctx, scene, manager, _ = context(tmp_path)
    ctx.plan.distractor_blacklist = []
    asset = manager.generate_assets(None).successful_assets[0]
    asset.name = "obstacle"
    zone = bbox_projection((asset.bbox_min, asset.bbox_max), pose(x=1, y=2, yaw=yaw))

    obj, _ = ctx._place(asset, (1, 2), yaw, (0, 1), kind, required_zone_poly=zone)

    footprint = bbox_projection((obj.bbox_min, obj.bbox_max), ctx.world_pose(obj))
    assert zone.buffer(1e-8).covers(footprint)
    assert scene.get_object(obj.object_id) is obj
    assert str(obj.object_id) in ctx.locked
    assert str(obj.object_id) in ctx.manifest.locked_object_ids


@pytest.mark.parametrize("kind", ["blocker", "detour_obstacle"])
def test_obstacle_checks_zone_against_pose_after_corridor_push(tmp_path, kind):
    ctx, scene, manager, _ = context(tmp_path)
    asset = manager.generate_assets(None).successful_assets[0]
    zone = box(0.9, 0.4, 1.1, 0.6)
    bounds = (asset.bbox_min, asset.bbox_max)
    initial = pose(x=1, y=0.5)
    assert zone.buffer(1e-8).covers(bbox_projection(bounds, initial))
    moved = push_bbox_outward(
        bounds, initial, ctx.plan.corridor_keepout_polys, ctx.room, (0, 1)
    )
    assert not zone.covers(bbox_projection(bounds, moved))

    with pytest.raises(ValueError, match="fully contained.*navigation zone"):
        ctx._place(asset, (1, 0.5), 0, (0, 1), kind, required_zone_poly=zone)

    assert not scene.objects
    assert not ctx.locked


@pytest.mark.parametrize("kind", ["blocker", "detour_obstacle"])
@pytest.mark.parametrize("fitting_attempt", [2, 16, None])
def test_preplace_rejects_oversized_sideboard_and_retries(
    tmp_path, kind, fitting_attempt
):
    from copy import copy

    from scenesmith.navigation.corridor_anchor import BlockingZone, DetourObstacleZone

    ctx, scene, manager, _ = context(tmp_path)
    ctx.plan.landmark_anchors = []
    ctx.plan.distractor_blacklist = []
    zone = DetourObstacleZone(
        id="sideboard",
        room_id="actual",
        pattern="jog",
        seg_id=0,
        position_xy=(1, 2),
        yaw_deg=90,
        max_width_m=0.48,
        max_depth_m=0.48,
        polygon_xy=list(box(0.76, 1.76, 1.24, 2.24).exterior.coords),
        asset_hint="sideboard",
    )
    if kind == "detour_obstacle":
        ctx.plan.detour_obstacles = [zone]
        task_id = zone.id
    else:
        ctx.plan.anchored_segments[0].yaw_deg = 0
        ctx.plan.blocking_zones = [
            BlockingZone(
                seg_id=0,
                room_id="actual",
                blocked_by_wall=False,
                position_xy=zone.position_xy,
                polygon_xy=zone.polygon_xy,
            )
        ]
        task_id = "0"
    # Actual proportions from the failed high run: the 0.48m requested width
    # became 1.09m after uniform scaling to a 0.70m height.
    oversized = manager.generate_assets(None).successful_assets[0]
    oversized.name = "compact sideboard"
    oversized.bbox_min = np.array([-1.0905 / 2, -0.3776 / 2, 0])
    oversized.bbox_max = np.array([1.0905 / 2, 0.3776 / 2, 0.7])
    oversized.metadata = {"object_uid": "oversized_sideboard"}
    fitting = copy(oversized)
    fitting.name = "compact stool"
    fitting.bbox_min = np.array([-0.15, -0.15, 0])
    fitting.bbox_max = np.array([0.15, 0.15, 0.5])
    fitting.metadata = {"object_uid": "fitting_stool"}
    requests, revisions = [], []

    def completion(**kwargs):
        payload = json.loads(kwargs["messages"][1]["content"])
        if "failed_dimensions" in payload:
            revisions.append(payload)
            return json.dumps({"query": "compact stool", "dimensions": [0.3, 0.3, 0.5]})
        return json.dumps(
            {
                "assets": [
                    {
                        "id": task_id,
                        "query": "compact sideboard",
                        "dimensions": [0.48, 0.45, 0.7],
                    }
                ]
            }
        )

    def generate(request):
        requests.append(request)
        assert not scene.objects  # Rejected assets never leak into the scene.
        asset = fitting if len(requests) == fitting_attempt else oversized
        return SimpleNamespace(successful_assets=[asset], failed_assets=[])

    manager.vlm_service.create_completion = completion
    manager.generate_assets = generate
    if fitting_attempt is not None:
        manifest = ctx.preplace(manager)
        assert len(requests) == fitting_attempt
        records = (
            manifest.placed_detour_obstacles
            if kind == "detour_obstacle"
            else manifest.placed_blockers
        )
        record = records[0]
        obj = scene.get_object(record.object_id)
        assert obj.metadata["object_uid"] == "fitting_stool"
        assert Polygon(zone.polygon_xy).covers(
            bbox_projection((obj.bbox_min, obj.bbox_max), ctx.world_pose(obj))
        )
        assert len(scene.objects) == len(ctx.locked) == 1
    else:
        with pytest.raises(ValueError, match="fully contained.*navigation zone"):
            ctx.preplace(manager)
        assert len(requests) == 16
        assert not scene.objects
        assert not ctx.locked
        assert not ctx.manifest.locked_object_ids
        assert not ctx.manifest.placed_detour_obstacles
        assert not ctx.manifest.placed_blockers
    assert len(revisions) == len(requests) - 1
    assert requests[1].exclude_uids == ["oversized_sideboard"]
    assert "fully contained" in revisions[0]["error"]
    assert revisions[0]["failed_dimensions"] == pytest.approx([1.0905, 0.3776, 0.7])
