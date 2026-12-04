"""Build and render a flat outdoor layout in a separate bpy process."""

import json
import math
import sys

from pathlib import Path

import bpy

from mathutils import Matrix, Vector
from shapely import affinity
from shapely.geometry import box
from shapely.ops import triangulate

from outdoor.assets import write_json
from outdoor.planning import Plan, route_shape


def material(name, color, noise=False):
    mat = bpy.data.materials.new(name)
    mat.diffuse_color = (*color, 1)
    mat.use_nodes = True
    nodes = mat.node_tree.nodes
    shader = nodes.get("Principled BSDF")
    shader.inputs["Base Color"].default_value = (*color, 1)
    shader.inputs["Roughness"].default_value = 0.85
    if noise:
        texture = nodes.new("ShaderNodeTexNoise")
        texture.inputs["Scale"].default_value = 5
        coordinates = nodes.new("ShaderNodeTexCoord")
        mat.node_tree.links.new(coordinates.outputs["Object"], texture.inputs["Vector"])
        ramp = nodes.new("ShaderNodeValToRGB")
        ramp.color_ramp.elements[0].color = (*(v * 0.65 for v in color), 1)
        ramp.color_ramp.elements[1].color = (*(min(1, v * 1.25) for v in color), 1)
        mat.node_tree.links.new(texture.outputs["Fac"], ramp.inputs["Fac"])
        mat.node_tree.links.new(ramp.outputs["Color"], shader.inputs["Base Color"])
        bump = nodes.new("ShaderNodeBump")
        bump.inputs["Strength"].default_value = 0.2
        bump.inputs["Distance"].default_value = 0.025
        mat.node_tree.links.new(texture.outputs["Fac"], bump.inputs["Height"])
        mat.node_tree.links.new(bump.outputs["Normal"], shader.inputs["Normal"])
    return mat


def cube(name, location, dimensions, mat):
    bpy.ops.mesh.primitive_cube_add(size=1, location=location)
    obj = bpy.context.object
    obj.name = name
    obj.scale = dimensions
    obj.data.materials.append(mat)
    return obj


def procedural(kind, mats):
    if kind == "tree":
        bpy.ops.mesh.primitive_cylinder_add(
            vertices=12, radius=0.07, depth=0.65, location=(0, 0, 0.325)
        )
        bpy.context.object.data.materials.append(mats["bark"])
        for x, y, z, radius in [
            (0, 0, 0.72, 0.28),
            (-0.12, 0, 0.62, 0.22),
            (0.12, 0.08, 0.67, 0.22),
        ]:
            bpy.ops.mesh.primitive_uv_sphere_add(
                segments=16, ring_count=8, radius=radius, location=(x, y, z)
            )
            bpy.context.object.data.materials.append(mats["leaves"])
    elif kind == "shrub":
        bpy.ops.mesh.primitive_uv_sphere_add(
            segments=16, ring_count=8, radius=0.5, location=(0, 0, 0.5)
        )
        bpy.context.object.scale = (1.3, 1.1, 1)
        bpy.context.object.data.materials.append(mats["leaves"])
    elif kind == "planter":
        bpy.ops.mesh.primitive_cone_add(
            vertices=24, radius1=0.3, radius2=0.45, depth=1, location=(0, 0, 0.5)
        )
        bpy.context.object.data.materials.append(mats["stone"])
    else:
        cube(
            kind,
            (0, 0, 0.5),
            (2, 0.8, 1),
            mats["leaves" if kind == "hedge" else "stone"],
        )


def load_template(asset_id, records, mats):
    before = set(bpy.data.objects)
    if asset_id.startswith("procedural:"):
        procedural(asset_id.split(":")[1], mats)
    else:
        path = Path(records[asset_id]["path"])
        suffix = path.suffix.lower()
        if suffix in {".gltf", ".glb"}:
            bpy.ops.import_scene.gltf(filepath=str(path))
        elif suffix == ".fbx":
            bpy.ops.import_scene.fbx(filepath=str(path))
        elif suffix == ".obj":
            bpy.ops.wm.obj_import(filepath=str(path))
        elif suffix == ".blend":
            # Append data only: do not load the asset's scene, settings or scripts.
            with bpy.data.libraries.load(str(path), link=False) as (source, target):
                target.objects = source.objects
            for obj in target.objects:
                if obj:
                    bpy.context.collection.objects.link(obj)
        else:
            raise ValueError(f"Unsupported outdoor model format: {suffix}")
    bpy.context.view_layer.update()
    imported = set(bpy.data.objects) - before
    meshes = [obj for obj in imported if obj.type == "MESH"]
    if not meshes:
        raise ValueError(f"No meshes in {asset_id}")
    corners = [obj.matrix_world @ Vector(v) for obj in meshes for v in obj.bound_box]
    lower = Vector(tuple(min(v[i] for v in corners) for i in range(3)))
    upper = Vector(tuple(max(v[i] for v in corners) for i in range(3)))
    dimensions = upper - lower
    if dimensions.z < 1e-6:
        raise ValueError(f"Zero-height asset: {asset_id}")
    center = Vector(((lower.x + upper.x) / 2, (lower.y + upper.y) / 2, lower.z))
    data = []
    for obj in meshes:
        mesh = obj.data.copy()
        mesh.transform(Matrix.Translation(-center) @ obj.matrix_world)
        data.append(mesh)
    for obj in imported:
        bpy.data.objects.remove(obj, do_unlink=True)
    return data, dimensions


def find_position(obj, dimensions, site, forbidden, occupied, clearance):
    scale = obj.height / dimensions.z
    w, d = dimensions.x * scale, dimensions.y * scale
    shape = affinity.rotate(
        box(-w / 2, -d / 2, w / 2, d / 2), obj.yaw_degrees, origin=(0, 0)
    )
    # A fixed, small geometric search, not repeated LLM critiques or simulation.
    offsets = [(0, 0)]
    for ring in range(1, 7):
        radius = ring * 0.5
        for step in range(16):
            angle = step * math.tau / 16
            offsets.append((radius * math.cos(angle), radius * math.sin(angle)))
    for dx, dy in offsets:
        x, y = obj.position[0] + dx, obj.position[1] + dy
        footprint = affinity.translate(shape, xoff=x, yoff=y)
        padded = footprint.buffer(clearance)
        if (
            site.covers(padded)
            and not padded.intersects(forbidden)
            and not any(padded.intersects(s) for s in occupied)
        ):
            return (x, y), footprint
    return None, None


def camera(name, position, target, ortho=None):
    data = bpy.data.cameras.new(name)
    obj = bpy.data.objects.new(name, data)
    bpy.context.collection.objects.link(obj)
    obj.location = position
    obj.rotation_euler = (
        (Vector(target) - obj.location).to_track_quat("-Z", "Y").to_euler()
    )
    if ortho:
        data.type = "ORTHO"
        data.ortho_scale = ortho
    else:
        data.lens = 38
        data.clip_end = 500
    return obj


def build(folder):
    cfg = json.loads((folder / "config.json").read_text())
    plan = Plan.model_validate_json((folder / "plan.json").read_text())
    records = json.loads((folder / "asset_manifest.json").read_text())
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.unit_settings.system = "METRIC"
    mats = {
        "ground": material("Grass ground (procedural)", (0.15, 0.23, 0.065), True),
        "paving": material("Paving (procedural)", (0.48, 0.46, 0.40), True),
        "leaves": material("Foliage (procedural)", (0.075, 0.22, 0.035), True),
        "bark": material("Bark", (0.17, 0.09, 0.035), True),
        "stone": material("Stone", (0.32, 0.31, 0.28), True),
    }
    width, length = plan.size
    site = box(-width / 2, -length / 2, width / 2, length / 2)
    cube("Ground", (0, 0, -0.12), (width, length, 0.24), mats["ground"])
    routes = route_shape(plan).intersection(site)
    vertices, faces = [], []
    for triangle in triangulate(routes):
        if not routes.covers(triangle):
            continue
        start = len(vertices)
        vertices.extend((x, y, 0.012) for x, y in list(triangle.exterior.coords)[:3])
        faces.append((start, start + 1, start + 2))
    mesh = bpy.data.meshes.new("Paths")
    mesh.from_pydata(vertices, [], faces)
    paths = bpy.data.objects.new("Connected paths", mesh)
    bpy.context.collection.objects.link(paths)
    mesh.materials.append(mats["paving"])
    templates, occupied, placed, omitted = {}, [], [], []
    for obj in plan.objects:
        if obj.asset_id not in templates:
            templates[obj.asset_id] = load_template(obj.asset_id, records, mats)
        data, dimensions = templates[obj.asset_id]
        position, footprint = find_position(
            obj, dimensions, site, routes, occupied, cfg["limits"]["clearance_m"]
        )
        if position is None:
            omitted.append(
                {
                    "name": obj.name,
                    "reason": "No clear placement within 3m of planned location",
                }
            )
            continue
        root = bpy.data.objects.new(obj.name, None)
        bpy.context.collection.objects.link(root)
        root.location = (*position, 0)
        root.rotation_euler.z = math.radians(obj.yaw_degrees)
        root.scale = (obj.height / dimensions.z,) * 3
        root["asset_id"] = obj.asset_id
        for index, data_block in enumerate(data):
            child = bpy.data.objects.new(f"{obj.name}_mesh_{index}", data_block)
            bpy.context.collection.objects.link(child)
            child.parent = root
        occupied.append(footprint)
        placed.append(
            {
                **obj.model_dump(),
                "position": position,
                "adjusted": math.dist(position, obj.position) > 0.001,
                "footprint": list(footprint.exterior.coords),
                "scale": obj.height / dimensions.z,
            }
        )
    write_json(
        folder / "layout.json",
        {
            "title": plan.title,
            "units": "meters",
            "axes": "Z up; X east; Y north",
            "size": plan.size,
            "paths": [p.model_dump() for p in plan.paths],
            "objects": placed,
            "omitted": omitted,
            "notes": plan.notes,
            "validation": "Conservative XY bounding boxes; not robot physics or a navmesh",
        },
    )
    world = bpy.data.worlds.new("Daylight")
    scene.world = world
    world.use_nodes = True
    world.node_tree.nodes["Background"].inputs[0].default_value = (0.65, 0.78, 1.0, 1)
    world.node_tree.nodes["Background"].inputs[1].default_value = 0.6
    sun_data = bpy.data.lights.new("Sun", "SUN")
    sun_data.energy = 3
    sun_data.angle = math.radians(15)
    sun = bpy.data.objects.new("Sun", sun_data)
    scene.collection.objects.link(sun)
    sun.rotation_euler = (math.radians(25), math.radians(-20), math.radians(-30))
    extent = max(width, length)
    overview = camera(
        "Overview", (width * 0.95, -length * 1.1, extent * 0.9), (0, 0, 0)
    )
    top = camera(
        "Top",
        (0, 0, extent * 2),
        (0, 0, 0),
        max(width, length * cfg["render"]["width"] / cfg["render"]["height"]) * 1.12,
    )
    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    scene.cycles.samples = cfg["render"]["samples"]
    scene.cycles.use_denoising = True
    scene.render.threads_mode = "FIXED"
    scene.render.threads = cfg["render"]["threads"]
    scene.render.resolution_x = cfg["render"]["width"]
    scene.render.resolution_y = cfg["render"]["height"]
    scene.render.resolution_percentage = 100
    scene.render.image_settings.file_format = "PNG"
    scene.camera = overview
    # Packed textures make the .blend usable after copying it to a local machine.
    bpy.ops.file.pack_all()
    bpy.ops.wm.save_as_mainfile(filepath=str(folder / "scene.blend"))
    for name, view in [("overview", overview), ("top", top)]:
        scene.camera = view
        scene.render.filepath = str(folder / f"{name}.png")
        bpy.ops.render.render(write_still=True)
    write_json(
        folder / "render_result.json", {"placed": len(placed), "omitted": omitted}
    )


if __name__ == "__main__":
    build(Path(sys.argv[1]).resolve())
