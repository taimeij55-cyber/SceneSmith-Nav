"""Build the first bookshelf/dining prototypes from a retained SceneSmith scene.

No LLM calls. Dining cutlery is retrieved from the local prepared asset cache.
These prototypes require visual review before use in the navigation pipeline.
"""

import argparse
import hashlib
import json
import math
import os
import shutil

from copy import deepcopy
from pathlib import Path

import numpy as np

from scipy.spatial.transform import Rotation

PROJECT = Path(__file__).resolve().parents[1]


def matrix(pose):
    result = np.eye(4)
    result[:3, :3] = Rotation.from_quat(
        pose["rotation_wxyz"], scalar_first=True
    ).as_matrix()
    result[:3, 3] = pose["translation"]
    return result


def pose(matrix):
    return {
        "translation": matrix[:3, 3].tolist(),
        "rotation_wxyz": Rotation.from_matrix(matrix[:3, :3])
        .as_quat(scalar_first=True)
        .tolist(),
    }


def transform_record(value, transform):
    """Native composite-member and support-surface poses use room coordinates."""
    if isinstance(value, dict):
        return {
            k: (
                pose(transform @ matrix(v))
                if k == "transform" and isinstance(v, dict) and "rotation_wxyz" in v
                else transform_record(v, transform)
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [transform_record(v, transform) for v in value]
    return value


def book_count(obj):
    meta = obj["metadata"]
    members = meta.get("member_assets")
    if members is not None:
        return sum("book" in m["name"].lower() for m in members)
    return int("book" in (obj["name"] + " " + obj["description"]).lower())


def select_bookshelf(objects, root, limit):
    surfaces = {s["surface_id"] for s in root["support_surfaces"]}
    children = [
        o
        for o in objects.values()
        if (o.get("placement_info") or {}).get("parent_surface_id") in surfaces
    ]
    # Spread the retained books across different shelves, preserving verified poses.
    groups = {}
    for o in children:
        if book_count(o):
            groups.setdefault(o["placement_info"]["parent_surface_id"], []).append(o)
    selected, count = [], 0
    for index in range(max(map(len, groups.values()), default=0)):
        for group in groups.values():
            if index < len(group):
                o = group[index]
                n = book_count(o)
                if count + n <= limit:
                    selected.append(o)
                    count += n
    selected += [o for o in children if not book_count(o)][:2]
    return [root] + selected, count


def copy_dependencies(records, source_room, out):
    """Copy each native asset directory once; keep relative SDF dependencies intact."""
    copied = {}

    def walk(value):
        if isinstance(value, dict):
            return {
                k: (
                    relocate(v)
                    if k in {"geometry_path", "sdf_path", "image_path"} and v
                    else walk(v)
                )
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [walk(v) for v in value]
        return value

    def relocate(value):
        original = Path(value)
        if not original.is_absolute():
            original = source_room / original
        original = original.resolve()
        if original.is_relative_to(out):
            return str(original.relative_to(out))
        folder = original.parent
        if folder not in copied:
            dest = (
                out
                / "assets"
                / (
                    folder.name
                    + "_"
                    + hashlib.sha256(str(folder).encode()).hexdigest()[:8]
                )
            )
            shutil.copytree(folder, dest)
            copied[folder] = dest
            for gltf in dest.rglob("*.gltf"):
                data = json.loads(gltf.read_text())
                for entry in data.get("images", []) + data.get("buffers", []):
                    uri = entry.get("uri", "")
                    if not uri or uri.startswith("data:"):
                        continue
                    src = (folder / gltf.relative_to(dest).parent / uri).resolve()
                    if not src.is_relative_to(folder):
                        target = (
                            dest
                            / "dependencies"
                            / (
                                hashlib.sha256(str(src).encode()).hexdigest()[:8]
                                + "_"
                                + src.name
                            )
                        )
                        target.parent.mkdir(exist_ok=True)
                        shutil.copy2(src, target)
                        entry["uri"] = os.path.relpath(target, gltf.parent)
                gltf.write_text(json.dumps(data))
        return str((copied[folder] / original.name).relative_to(out))

    return walk(records)


def absolute_paths(value, root):
    if isinstance(value, dict):
        return {
            k: (
                str((root / v).resolve())
                if k in {"geometry_path", "sdf_path", "image_path"} and v
                else absolute_paths(v, root)
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [absolute_paths(v, root) for v in value]
    return value


def prepared_object(library, query, token, long_size, out):
    from scenesmith.agent_utils.sam3d_objects import inside

    candidates = library.search(query, "manipuland", top_k=64)
    candidates = [r for r in candidates if token in r["name"].lower()]
    # Prefer actual cached, correctly proportioned objects over fetching a shard.
    suitable = []
    for row in candidates:
        extent = np.array(row["bbox_max_xyz"]) - row["bbox_min_xyz"]
        if token in {"fork", "knife"} and (
            extent[2] > 0.06 or max(extent[:2]) / min(extent[:2]) < 3
        ):
            continue
        if token == "plate" and (
            extent[2] > 0.06 or max(extent[:2]) / min(extent[:2]) > 1.3
        ):
            continue
        ready = inside(library.root / "objects", row["object_uid"]) / ".ready.json"
        suitable.append((not ready.exists(), row))
    row = sorted(suitable, key=lambda r: r[0])[0][1]
    extent = np.array(row["bbox_max_xyz"]) - row["bbox_min_xyz"]
    scale = long_size / max(extent[:2])
    dest = out / "assets" / token
    sdf, visual, lower, upper, scale = library.copy_to(
        row, dest, (extent * scale).tolist()
    )
    return {
        "object_id": token,
        "object_type": "manipuland",
        "name": token,
        "description": query,
        "transform": {"translation": [0, 0, 0], "rotation_wxyz": [1, 0, 0, 0]},
        "geometry_path": str(visual),
        "sdf_path": str(sdf),
        "image_path": None,
        "support_surfaces": [],
        "placement_info": None,
        "metadata": {
            "asset_source": "sam3d_objects",
            "object_uid": row["object_uid"],
            "combo_role": token,
        },
        "bbox_min": lower.tolist(),
        "bbox_max": upper.tolist(),
        "immutable": False,
        "scale_factor": scale,
    }


def render_combo(out, port_base=8000, render_threads=16):
    import bpy

    from bpy_extras.object_utils import world_to_camera_view
    from mathutils import Vector

    from scenesmith.agent_utils.rendering import save_directive_as_blend

    blend = out / "combo.blend"
    save_directive_as_blend(
        out / "combo.dmd.yaml",
        blend,
        scene_dir=out,
        blender_server_port_range=(port_base, port_base + 4),
    )
    bpy.ops.wm.open_mainfile(filepath=str(blend))
    scene = bpy.context.scene
    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    scene.cycles.samples = 16
    scene.cycles.use_denoising = True
    scene.render.threads_mode = "FIXED"
    scene.render.threads = render_threads
    scene.render.resolution_x = 960
    scene.render.resolution_y = 720
    scene.render.resolution_percentage = 100
    meshes = [o for o in scene.objects if o.type == "MESH"]
    points = [o.matrix_world @ Vector(c) for o in meshes for c in o.bound_box]
    lo = Vector(tuple(min(p[i] for p in points) for i in range(3)))
    hi = Vector(tuple(max(p[i] for p in points) for i in range(3)))
    center = (lo + hi) / 2
    radius = max(hi - lo)
    bpy.ops.mesh.primitive_plane_add(size=200, location=(0, 0, lo.z - 0.015))
    floor = bpy.context.object
    floor.name = "PreviewGround"
    mat = bpy.data.materials.new("PreviewGroundMaterial")
    mat.diffuse_color = (0.65, 0.65, 0.65, 1)
    floor.data.materials.append(mat)
    for offset in [(2, -3, 4), (-3, -1, 3)]:
        light = bpy.data.lights.new("PreviewFill", "AREA")
        light.energy = 550
        light.size = 4
        obj = bpy.data.objects.new(light.name, light)
        scene.collection.objects.link(obj)
        obj.location = center + Vector(offset)
        obj.rotation_euler = (center - obj.location).to_track_quat("-Z", "Y").to_euler()
    camera = bpy.data.objects.new(
        "PreviewCamera", bpy.data.cameras.new("PreviewCamera")
    )
    scene.collection.objects.link(camera)
    scene.camera = camera
    camera.data.lens = 42
    out.joinpath("preview").mkdir(exist_ok=True)
    for label, offset in [
        ("front", (0, -1.8, 0.6)),
        ("side", (1.8, -0.4, 0.6)),
        ("top", (0, -0.01, 2.1)),
        ("robot", (0, -1.8, 0)),
    ]:
        camera.location = center + Vector(offset) * radius
        if label == "robot":
            camera.location.z = 0.50
        target = center if label != "robot" else Vector((center.x, center.y, 0.50))
        camera.rotation_euler = (
            (target - camera.location).to_track_quat("-Z", "Y").to_euler()
        )
        # Fit every real mesh corner with a margin, regardless of kit aspect ratio.
        for _ in range(30):
            bpy.context.view_layer.update()
            projected = [world_to_camera_view(scene, camera, point) for point in points]
            if all(
                p.z > 0 and 0.05 <= p.x <= 0.95 and 0.05 <= p.y <= 0.95
                for p in projected
            ):
                break
            camera.location = target + (camera.location - target) * 1.12
        else:
            raise ValueError("Cannot fit kit bounds into preview camera")
        scene.render.image_settings.file_format = "PNG"
        scene.render.filepath = str(out / "preview" / f"{label}.png")
        bpy.ops.render.render(write_still=True)
    # Save the clean combo (no studio floor/lights/camera) with packed textures.
    for obj in list(scene.objects):
        if obj not in meshes:
            bpy.data.objects.remove(obj, do_unlink=True)
    bpy.ops.file.pack_all()
    bpy.context.preferences.filepaths.save_version = 0
    bpy.ops.wm.save_as_mainfile(filepath=str(blend))
    bpy.ops.export_scene.gltf(filepath=str(out / "combo.glb"), export_format="GLB")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kind", choices=["bookshelf", "dining"])
    parser.add_argument(
        "--source-final", type=Path, default=PROJECT / "outputs/nav_natural_demo/final"
    )
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--max-books", type=int, default=18)
    parser.add_argument("--skip-render", action="store_true")
    parser.add_argument(
        "--render-only",
        action="store_true",
        help="Render a previously built combo without rebuilding it",
    )
    parser.add_argument("--port-base", type=int, default=8000)
    parser.add_argument("--render-threads", type=int, default=16)
    args = parser.parse_args()
    os.chdir(PROJECT)
    for key in ["NO_PROXY", "no_proxy"]:
        os.environ[key] = os.environ.get(key, "") + ",127.0.0.1,localhost"
    # This prototype must not download shards or call model APIs.
    os.environ["HF_HUB_OFFLINE"] = "1"
    import bpy  # Native initialization order: bpy before Drake.

    from scenesmith.agent_utils.house import HouseScene
    from scenesmith.agent_utils.room import RoomScene
    from scenesmith.agent_utils.sam3d_objects import Sam3DObjects

    source = args.source_final.resolve()
    out = args.out_dir.resolve()
    if args.render_only:
        render_combo(out, args.port_base, args.render_threads)
        return
    if args.kind is None:
        parser.error("--kind is required when building a combo")
    out.mkdir(parents=True, exist_ok=False)
    house = HouseScene.from_state_dict(
        json.loads((source / "scene_state.json").read_text()), house_dir=source
    )
    native = house.rooms["living_room"]
    objects = {str(k): o.to_dict() for k, o in native.objects.items()}
    root_id = "oak_bookshelf_0" if args.kind == "bookshelf" else "oak_dining_table_0"
    root = objects[root_id]
    inverse = np.linalg.inv(matrix(root["transform"]))
    count = 0
    if args.kind == "bookshelf":
        records, count = select_bookshelf(objects, root, args.max_books)
    else:
        records = (
            [root]
            + [objects[f"oak_dining_chair_{i}"] for i in range(4)]
            + [objects["filled_container_1"]]
        )
    records = transform_record(deepcopy(records), inverse)
    if args.kind == "dining":
        vase = records[-1]
        shift = np.eye(4)
        shift[:2, 3] = -np.array(vase["transform"]["translation"][:2])
        records[-1] = transform_record(vase, shift)
        library = Sam3DObjects({"cache_dir": "data/scenesmith_sam3d", "resize": True})
        specs = [
            ("ceramic dinner plate lying flat", "plate", 0.22),
            ("dinner fork lying flat", "fork", 0.18),
            ("table knife lying flat", "knife", 0.20),
            ("clear drinking glass tumbler", "glass", 0.075),
        ]
        templates = {
            token: prepared_object(library, q, token, size, out)
            for q, token, size in specs
        }
        top = root["bbox_max"][2]
        surface = max(
            records[0]["support_surfaces"],
            key=lambda s: s["transform"]["translation"][2],
        )
        for seat, (x, y) in enumerate(
            [(-0.40, -0.235), (0.40, -0.235), (-0.40, 0.235), (0.40, 0.235)], 1
        ):
            sign = 1 if y < 0 else -1
            for token, dx, dy in [
                ("plate", 0, 0),
                ("fork", -0.145, 0),
                ("knife", 0.145, 0),
                ("glass", 0.075, 0.15),
            ]:
                obj = deepcopy(templates[token])
                obj["object_id"] = f"{token}_{seat}"
                ext = np.array(obj["bbox_max"]) - obj["bbox_min"]
                angle = (math.pi if sign < 0 else 0) + (
                    math.pi / 2 if token in {"fork", "knife"} and ext[0] > ext[1] else 0
                )
                p = np.eye(4)
                p[:3, :3] = Rotation.from_euler("z", angle).as_matrix()
                center = np.array(
                    [
                        (obj["bbox_min"][0] + obj["bbox_max"][0]) / 2,
                        (obj["bbox_min"][1] + obj["bbox_max"][1]) / 2,
                        0,
                    ]
                )
                p[:3, 3] = [
                    x + sign * dx,
                    y + sign * dy,
                    top - obj["bbox_min"][2] + 0.001,
                ]
                p[:3, 3] -= p[:3, :3] @ center
                obj["transform"] = pose(p)
                obj["metadata"]["seat_id"] = seat
                surface_local = np.linalg.inv(matrix(surface["transform"])) @ p
                obj["placement_info"] = {
                    "parent_surface_id": surface["surface_id"],
                    "position_2d": surface_local[:2, 3].tolist(),
                    "rotation_2d": float(
                        np.arctan2(surface_local[1, 0], surface_local[0, 0])
                    ),
                    "placement_method": "combo_recipe",
                }
                records.append(obj)
    records = copy_dependencies(records, native.scene_dir, out)
    # Do not propagate the source scene's navigation locks into a reusable background combo.
    for o in records:
        o["immutable"] = False
        for key in ["nav_locked", "nav_kind", "nav_landmark_id"]:
            o["metadata"].pop(key, None)
    state = {
        "room_geometry": None,
        "objects": {o["object_id"]: o for o in records},
        "text_description": args.kind + " prototype",
    }
    scene = RoomScene(room_geometry=None, scene_dir=out)
    scene.restore_from_state_dict(absolute_paths(state, out))
    (out / "scene_state.json").write_text(json.dumps(state, indent=2))
    (out / "combo.dmd.yaml").write_text(
        scene.to_drake_directive(exclude_room_geometry=True, base_dir=out)
    )
    (out / "package.xml").write_text(
        '<package format="2"><name>scene</name><version>1.0.0</version><description>SceneSmith small combo</description><maintainer email="noreply@example.com">SceneSmith</maintainer><license>MIT</license></package>'
    )
    manifest = {
        "schema_version": 1,
        "kind": args.kind,
        "root_object_id": root_id,
        "status": "needs_visual_review",
        "source_scene": str(source),
        "coordinate_system": "root-local meters",
        "book_count": count if args.kind == "bookshelf" else None,
        "seat_count": 4 if args.kind == "dining" else None,
        "member_ids": list(state["objects"]),
        "relations": [
            {
                "object_id": o["object_id"],
                "support_surface_id": (o.get("placement_info") or {}).get(
                    "parent_surface_id"
                ),
                "seat_id": o["metadata"].get("seat_id"),
            }
            for o in records
        ],
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2))
    validation = {
        "status": "needs_visual_review",
        "member_count": len(records),
        "member_ids_unique": len(state["objects"]) == len(records),
        "book_count": count if args.kind == "bookshelf" else None,
        "tableware_counts": (
            {
                token: sum(o["metadata"].get("combo_role") == token for o in records)
                for token in ["plate", "fork", "knife", "glass"]
            }
            if args.kind == "dining"
            else {}
        ),
        "full_physics_validation_performed": False,
    }
    (out / "validation.json").write_text(json.dumps(validation, indent=2))
    if not args.skip_render:
        render_combo(out, args.port_base, args.render_threads)
    print(
        f"Created {out}; objects={len(records)}; status=needs_visual_review", flush=True
    )


if __name__ == "__main__":
    main()
