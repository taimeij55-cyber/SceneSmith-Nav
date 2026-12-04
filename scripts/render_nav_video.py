"""Render a first-person video from a finished house.blend and anchored_plan.json.

Run with the checkout's .venv Python (bpy included); the source blend is unchanged.
"""

import argparse
import json
import math

from pathlib import Path

import bpy

from mathutils import Vector


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--final-dir", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path)
    parser.add_argument("--camera-height", type=float, default=0.50)
    parser.add_argument("--speed", type=float, default=0.40)
    parser.add_argument("--turn-speed", type=float, default=45.0)
    parser.add_argument("--fps", type=int, default=20)
    parser.add_argument("--width", type=int, default=960)
    parser.add_argument("--height", type=int, default=540)
    parser.add_argument("--preview-only", action="store_true")
    args = parser.parse_args()
    root = args.final_dir.resolve()
    out = (args.out_dir or root / "navigation_video").resolve()
    out.mkdir(parents=True, exist_ok=True)
    plan = json.loads((root / "anchored_plan.json").read_text())
    state = json.loads((root / "scene_state.json").read_text())
    bpy.ops.wm.open_mainfile(filepath=str(root / "combined_house/house.blend"))
    scene = bpy.context.scene
    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    scene.cycles.samples = 8
    scene.cycles.use_denoising = True
    scene.render.threads_mode = "FIXED"
    scene.render.threads = 16
    scene.render.resolution_x = args.width
    scene.render.resolution_y = args.height
    scene.render.resolution_percentage = 100
    scene.render.fps = args.fps
    scene.render.image_settings.color_mode = "RGB"
    scene.view_settings.view_transform = "AgX"
    # Diffuse fill lighting for enclosed rooms; keep all existing geometry intact.
    for room in state["layout"]["placed_rooms"]:
        x, y = room["position"]
        light = bpy.data.lights.new("NavigationFill_" + room["room_id"], "AREA")
        light.energy = 450
        light.shape = "DISK"
        light.size = min(room["width"], room["depth"]) * 0.7
        obj = bpy.data.objects.new(light.name, light)
        scene.collection.objects.link(obj)
        obj.location = (
            x + room["width"] / 2,
            y + room["depth"] / 2,
            state["layout"]["wall_height"] - 0.15,
        )
    cam_data = bpy.data.cameras.new("RobotCamera")
    camera = bpy.data.objects.new("RobotCamera", cam_data)
    scene.collection.objects.link(camera)
    scene.camera = camera
    cam_data.lens_unit = "FOV"
    cam_data.angle = math.radians(90)
    cam_data.clip_start = 0.03
    cam_data.clip_end = 100
    camera.rotation_mode = "QUATERNION"
    poses = []
    x, y, yaw = plan["start_pose"]
    poses.extend([(x, y, yaw)] * args.fps)
    for seg in plan["anchored_segments"]:
        length = seg["effective_length_m"]
        if length > 0:
            n = max(1, math.ceil(length / args.speed * args.fps))
            sx, sy = seg["start_xy"]
            ex, ey = seg["end_xy"]
            poses.extend(
                (sx + (ex - sx) * i / n, sy + (ey - sy) * i / n, seg["yaw_deg"])
                for i in range(1, n + 1)
            )
            x, y, yaw = ex, ey, seg["yaw_deg"]
        else:
            delta = (seg["yaw_deg"] - yaw + 180) % 360 - 180
            if seg["action"] == "turn_around":
                delta = 180
            n = max(1, math.ceil(abs(delta) / args.turn_speed * args.fps))
            # Smooth start/stop for stationary turns; no corner cutting.
            poses.extend(
                (x, y, yaw + delta * (3 * (i / n) ** 2 - 2 * (i / n) ** 3))
                for i in range(1, n + 1)
            )
            yaw += delta
    poses.extend([poses[-1]] * (2 * args.fps))
    trajectory = []
    for frame, (x, y, yaw) in enumerate(poses, 1):
        camera.location = (x, y, args.camera_height)
        camera.rotation_quaternion = Vector(
            (math.cos(math.radians(yaw)), math.sin(math.radians(yaw)), 0)
        ).to_track_quat("-Z", "Y")
        camera.keyframe_insert(data_path="location", frame=frame)
        camera.keyframe_insert(data_path="rotation_quaternion", frame=frame)
        trajectory.append(
            {"frame": frame, "position_xyz": [x, y, args.camera_height], "yaw_deg": yaw}
        )
    scene.frame_start, scene.frame_end = 1, len(poses)
    for label, frame in [("start", 1), ("turn", len(poses) // 2), ("end", len(poses))]:
        scene.frame_set(frame)
        scene.render.image_settings.file_format = "PNG"
        scene.render.filepath = str(out / f"preview_{label}.png")
        bpy.ops.render.render(write_still=True)
    metadata = {
        "instruction": plan["instruction"],
        "camera_height_m": args.camera_height,
        "speed_m_s": args.speed,
        "turn_speed_deg_s": args.turn_speed,
        "fps": args.fps,
        "frames": len(poses),
        "duration_s": len(poses) / args.fps,
        "resolution": [args.width, args.height],
        "trajectory": trajectory,
    }
    (out / "camera_trajectory.json").write_text(json.dumps(metadata, indent=2))
    scene.render.image_settings.file_format = "FFMPEG"
    scene.render.ffmpeg.format = "MPEG4"
    scene.render.ffmpeg.codec = "H264"
    scene.render.ffmpeg.constant_rate_factor = "MEDIUM"
    scene.render.filepath = str(out / "robot_navigation.mp4")
    if not args.preview_only:
        bpy.ops.render.render(animation=True)
    print(
        json.dumps({k: v for k, v in metadata.items() if k != "trajectory"}), flush=True
    )


if __name__ == "__main__":
    main()
