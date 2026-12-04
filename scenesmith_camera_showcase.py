"""Batch-generate SceneSmith camera showcase videos from multiple .blend files.

Each scene gets a dedicated video subfolder.
For an input path like:
  .../scene_000/combined_house/house.blend
outputs are written to:
  .../scene_000/video/house_showcase.mp4
  .../scene_000/video/house_showcase_camera.blend
Preview PNGs (when enabled) are also saved in scene_000/video/.

Run:
  blender --background --python scenesmith_camera_showcase_batch.py

Set RENDER_PREVIEW_ONLY = True to render three preview PNGs per scene.
"""

# 运行指令  blender --background --python scenesmith_camera_showcase.py
# ========================= CONFIGURATION =========================

SCENE_BLEND_FILES = [
    "/home/lifan/diffusion-mnist-main/scenesmith/outputs/2026-11-21/22-03-08/scene_000/combined_house/house.blend",
    # Add more scenes here:
    # "/home/lifan/diffusion-mnist-main/scenesmith/outputs/2026-11-21/22-03-08/scene_001/combined_house/house.blend",
]

# Default close-up target. Use the exact Blender object name, e.g. "world.026".
FOCUS_OBJECT_NAME = "world.026"
FOCUS_OBJECT_NAME = "world.013"
FOCUS_OBJECT_NAME = "world.029"

# Optional: set a different close-up target for individual scenes.
# Keys must be the same .blend paths as in SCENE_BLEND_FILES.
SCENE_FOCUS_OVERRIDES = {
    # "/home/lifan/.../scene_001/combined_house/house.blend": "world.053",
}

# False = render MP4 videos. True = render three preview PNGs per scene.
RENDER_PREVIEW_ONLY = False

VIDEO_WIDTH = 1280
VIDEO_HEIGHT = 720
VIDEO_FPS = 24

# Leave empty to use the Blender executable currently running this script.
BLENDER_EXECUTABLE = ""

# ================================================================

import argparse
import math
import subprocess
import sys

from pathlib import Path

import bpy

from mathutils import Vector


def parse_child_args():
    """Arguments used internally by each child Blender process."""
    raw = sys.argv[sys.argv.index("--") + 1 :] if "--" in sys.argv else []
    parser = argparse.ArgumentParser()
    parser.add_argument("--render-current", action="store_true")
    parser.add_argument("--output", required=True)
    parser.add_argument("--focus", default=FOCUS_OBJECT_NAME)
    parser.add_argument("--preview", action="store_true")
    parser.add_argument("--width", type=int, default=VIDEO_WIDTH)
    parser.add_argument("--height", type=int, default=VIDEO_HEIGHT)
    parser.add_argument("--fps", type=int, default=VIDEO_FPS)
    return parser.parse_args(raw)


def object_world_bounds(obj):
    if obj.type != "MESH" or obj.hide_render:
        return []
    return [obj.matrix_world @ Vector(corner) for corner in obj.bound_box]


def get_bounds(objects):
    points = [point for obj in objects for point in object_world_bounds(obj)]
    if not points:
        raise RuntimeError("No render-visible mesh objects found in this .blend file.")
    vmin = Vector(tuple(min(point[i] for point in points) for i in range(3)))
    vmax = Vector(tuple(max(point[i] for point in points) for i in range(3)))
    return vmin, vmax


def object_center(obj):
    points = object_world_bounds(obj)
    return (
        sum(points, Vector()) / len(points)
        if points
        else obj.matrix_world.translation.copy()
    )


def set_camera_pose(camera, frame, location, target):
    camera.location = Vector(location)
    direction = Vector(target) - camera.location
    rotation = direction.to_track_quat("-Z", "Y")
    previous = getattr(set_camera_pose, "previous_rotation", None)
    if previous is not None and previous.dot(rotation) < 0:
        rotation.negate()
    camera.rotation_quaternion = rotation
    set_camera_pose.previous_rotation = rotation.copy()
    camera.keyframe_insert(data_path="location", frame=frame)
    camera.keyframe_insert(data_path="rotation_quaternion", frame=frame)


def smoothstep(t):
    t = min(1.0, max(0.0, t))
    return t * t * (3.0 - 2.0 * t)


def lerp(a, b, t):
    return Vector(a).lerp(Vector(b), t)


def create_camera_animation(focus_name):
    scene = bpy.context.scene
    vmin, vmax = get_bounds(bpy.data.objects)
    center = (vmin + vmax) / 2.0
    size = vmax - vmin
    xy_size = max(size.x, size.y, 2.0)
    zmax, zmin = vmax.z, vmin.z

    candidates = [
        obj
        for obj in bpy.data.objects
        if obj.type == "MESH" and focus_name.lower() in obj.name.lower()
    ]
    focus_obj = (
        max(candidates, key=lambda obj: obj.dimensions.length) if candidates else None
    )

    if focus_obj:
        focus = object_center(focus_obj)
        print(f"[SceneSmith] Detail focus object: {focus_obj.name}")
    else:
        focus = Vector((center.x, center.y, zmin + max(0.85, min(1.4, size.z * 0.5))))
        print(
            f"[SceneSmith] No object matching '{focus_name}'; using scene center for close-up."
        )

    old_camera = bpy.data.objects.get("SceneSmith_Showcase_Camera")
    if old_camera and old_camera.type == "CAMERA":
        camera = old_camera
        if camera.animation_data:
            camera.animation_data_clear()
    else:
        camera_data = bpy.data.cameras.new("SceneSmith_Showcase_Camera_Data")
        camera = bpy.data.objects.new("SceneSmith_Showcase_Camera", camera_data)
        scene.collection.objects.link(camera)

    scene.camera = camera
    camera.rotation_mode = "QUATERNION"
    set_camera_pose.previous_rotation = None
    camera.data.type = "PERSP"
    camera.data.lens = 26
    camera.data.clip_start = 0.03
    camera.data.clip_end = max(1000, xy_size * 10)

    orbit_radius = xy_size * 0.90
    orbit_z = zmax + xy_size * 0.50
    center_target = Vector((center.x, center.y, zmin + size.z * 0.30))

    last_orbit_position = None

    # Shot 1: elevated 360-degree orbit.
    for frame in range(1, 145):
        angle = math.radians(30) + 2.0 * math.pi * (frame - 1) / 143.0
        position = center + Vector(
            (orbit_radius * math.cos(angle), orbit_radius * math.sin(angle), 0)
        )
        position.z = orbit_z
        set_camera_pose(camera, frame, position, center_target)
        if frame == 144:
            last_orbit_position = position.copy()

    # Shot 2: transition to top-down view.
    overhead_position = Vector((center.x, center.y, zmax + xy_size * 1.16))
    overhead_target = Vector((center.x, center.y, zmin + 0.1))
    for frame in range(145, 193):
        t = smoothstep((frame - 144) / 48.0)
        set_camera_pose(
            camera,
            frame,
            lerp(last_orbit_position, overhead_position, t),
            lerp(center_target, overhead_target, t),
        )

    # Shot 3: move toward the selected object / scene detail.
    focus_height = max(zmin + 0.5, focus.z)
    close_start = Vector(
        (focus.x + xy_size * 0.34, focus.y - xy_size * 0.27, focus_height + 1.3)
    )
    close_end = close_start + Vector((-xy_size * 0.07, xy_size * 0.08, 0.05))
    for frame in range(193, 289):
        if frame <= 240:
            t = smoothstep((frame - 192) / 48.0)
            position = lerp(overhead_position, close_start, t)
            target = lerp(overhead_target, focus, t)
        else:
            t = smoothstep((frame - 240) / 48.0)
            position = lerp(close_start, close_end, t)
            target = focus
        set_camera_pose(camera, frame, position, target)

    # Linear interpolation avoids unwanted Bezier overshoot.
    if camera.animation_data and camera.animation_data.action:
        try:
            for curve in camera.animation_data.action.fcurves:
                for key in curve.keyframe_points:
                    key.interpolation = "LINEAR"
        except AttributeError:
            pass

    scene.frame_start = 1
    scene.frame_end = 288
    return scene


def render_current_blend(args):
    scene = create_camera_animation(args.focus)
    scene.render.fps = args.fps
    scene.render.resolution_x = args.width
    scene.render.resolution_y = args.height
    scene.render.resolution_percentage = 100
    scene.render.film_transparent = False

    output = Path(args.output).expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    editable_blend = output.with_name(output.stem + "_camera.blend")

    bpy.ops.wm.save_as_mainfile(filepath=str(editable_blend))
    print(f"[SceneSmith] Saved editable camera animation: {editable_blend}")

    if args.preview:
        scene.render.image_settings.file_format = "PNG"
        for label, frame in (("orbit", 72), ("top", 192), ("detail", 265)):
            scene.frame_set(frame)
            preview_path = output.with_name(output.stem + f"_preview_{label}.png")
            scene.render.filepath = str(preview_path)
            bpy.ops.render.render(write_still=True)
            print(f"[SceneSmith] Saved preview: {preview_path}")
    else:
        scene.frame_set(1)
        scene.render.image_settings.file_format = "FFMPEG"
        scene.render.ffmpeg.format = "MPEG4"
        scene.render.ffmpeg.codec = "H264"
        scene.render.ffmpeg.constant_rate_factor = "MEDIUM"
        scene.render.filepath = str(output)
        bpy.ops.render.render(animation=True)
        print(f"[SceneSmith] Saved video: {output}")


def get_scene_output_dir(blend_path):
    """For .../scene_000/combined_house/house.blend, return .../scene_000."""
    blend_path = blend_path.resolve()
    if blend_path.parent.name == "combined_house":
        return blend_path.parent.parent
    # Fallback for .blend files outside the standard SceneSmith folder layout.
    return blend_path.parent


def unique_output_stem(blend_path, used_names):
    stem = blend_path.stem
    candidate = stem
    index = 2
    while (str(blend_path.parent) + "::" + candidate).lower() in used_names:
        candidate = f"{stem}_{index}"
        index += 1
    used_names.add((str(blend_path.parent) + "::" + candidate).lower())
    return candidate


def run_batch():
    script_path = Path(__file__).resolve()
    blender_exe = BLENDER_EXECUTABLE.strip() or bpy.app.binary_path
    if not blender_exe or not Path(blender_exe).exists():
        raise RuntimeError(
            "Could not locate Blender executable. Set BLENDER_EXECUTABLE near the top of this script."
        )

    blend_paths = [Path(path).expanduser() for path in SCENE_BLEND_FILES]
    if not blend_paths:
        print(
            "[SceneSmith] SCENE_BLEND_FILES is empty. Add one or more .blend paths in the configuration section."
        )
        return

    used_names = set()
    successes, failures = [], []

    print(f"[SceneSmith] Batch size: {len(blend_paths)} scene(s)")
    print(f"[SceneSmith] Blender executable: {blender_exe}")

    for index, blend_path in enumerate(blend_paths, start=1):
        print("\n" + "=" * 72)
        print(f"[SceneSmith] Scene {index}/{len(blend_paths)}: {blend_path}")

        if not blend_path.is_file():
            message = f"Input .blend file not found: {blend_path}"
            print(f"[SceneSmith] ERROR: {message}")
            failures.append((str(blend_path), message))
            continue

        scene_output_dir = get_scene_output_dir(blend_path)
        video_output_dir = scene_output_dir / "video"
        video_output_dir.mkdir(parents=True, exist_ok=True)

        stem = unique_output_stem(blend_path, used_names)
        extension = ".png" if RENDER_PREVIEW_ONLY else ".mp4"
        output_path = video_output_dir / f"{stem}_showcase{extension}"

        normalized_overrides = {
            str(Path(key).expanduser().resolve()): value
            for key, value in SCENE_FOCUS_OVERRIDES.items()
        }
        focus_name = normalized_overrides.get(
            str(blend_path.resolve()),
            FOCUS_OBJECT_NAME,
        )

        print(f"[SceneSmith] Output directory: {video_output_dir}")
        print(f"[SceneSmith] Close-up target: {focus_name}")

        command = [
            blender_exe,
            "--background",
            str(blend_path.resolve()),
            "--python",
            str(script_path),
            "--",
            "--render-current",
            "--output",
            str(output_path.resolve()),
            "--focus",
            str(focus_name),
            "--width",
            str(VIDEO_WIDTH),
            "--height",
            str(VIDEO_HEIGHT),
            "--fps",
            str(VIDEO_FPS),
        ]
        if RENDER_PREVIEW_ONLY:
            command.append("--preview")

        result = subprocess.run(command, check=False)
        if result.returncode == 0:
            successes.append(str(output_path))
            print(f"[SceneSmith] FINISHED: {output_path}")
        else:
            failures.append(
                (str(blend_path), f"Blender exited with code {result.returncode}")
            )
            print(f"[SceneSmith] FAILED: {blend_path} (exit code {result.returncode})")

    print("\n" + "=" * 72)
    print(
        f"[SceneSmith] Batch finished: {len(successes)} succeeded, {len(failures)} failed."
    )
    for item in successes:
        print(f"  OK: {item}")
    for source, reason in failures:
        print(f"  FAIL: {source} -- {reason}")


def main():
    raw_args = sys.argv[sys.argv.index("--") + 1 :] if "--" in sys.argv else []
    if "--render-current" in raw_args:
        args = parse_child_args()
        render_current_blend(args)
    else:
        run_batch()


if __name__ == "__main__":
    main()
