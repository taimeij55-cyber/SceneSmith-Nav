#!/usr/bin/env python3
"""Render SceneSmith VLN trajectory as aligned RGB + metric Depth frames using Drake/VTK.

Example (from SceneSmith project root):
  python render_vln_rgbd.py --scene outputs/2026-11-21/17-10-15/scene_000 --max-frames 3
  python render_vln_rgbd.py --scene outputs/2026-11-21/17-10-15/scene_000

Requires the SceneSmith .venv and a scene folder with combined_house*/house.dmd.yaml.
Does not require Blender, 3D asset generation, or the problematic mesh distance query.
"""

import argparse
import json
import math

from pathlib import Path

import numpy as np

from PIL import Image


def camera_to_world(pose: dict) -> np.ndarray:
    """Camera optical frame: +X right, +Y down, +Z forward; world +Z up.

    Trajectory yaw=0 faces world +X; positive yaw rotates toward world +Y.
    Zero camera pitch (horizontal view), zero camera roll.
    """
    yaw = float(pose["yaw_rad"])
    forward = np.array([math.cos(yaw), math.sin(yaw), 0.0])
    right = np.array([math.sin(yaw), -math.cos(yaw), 0.0])
    down = np.array([0.0, 0.0, -1.0])
    matrix = np.eye(4)
    matrix[:3, :3] = np.column_stack((right, down, forward))
    matrix[:3, 3] = [float(pose["x"]), float(pose["y"]), float(pose["z"])]
    return matrix


def find_directive(scene_root: Path) -> Path:
    # Prefer fully completed scene, then progressively earlier checkpoints.
    names = [
        "combined_house",
        "combined_house_after_ceiling",
        "combined_house_after_wall_objects",
        "combined_house_after_furniture",
    ]
    for name in names:
        candidate = scene_root / name / "house_furniture_welded.dmd.yaml"
        if candidate.is_file():
            return candidate
        candidate = scene_root / name / "house.dmd.yaml"
        if candidate.is_file():
            return candidate
    # Accommodate additional house snapshots that share SceneSmith's naming style.
    found = sorted(scene_root.glob("combined_house*/house*.dmd.yaml"))
    if found:
        return found[0]
    raise FileNotFoundError(f"No combined_house*/house*.dmd.yaml in {scene_root}")


def render_frames(args, scene_root: Path, traj_file: Path, out: Path) -> None:
    # SceneSmith's virtual-display helper handles headless GLX/VTK on Linux.
    from scenesmith.agent_utils.rendering import setup_virtual_display_if_needed

    setup_virtual_display_if_needed()

    from pydrake.geometry import (
        ClippingRange,
        ColorRenderCamera,
        DepthRange,
        DepthRenderCamera,
        MakeRenderEngineVtk,
        RenderCameraCore,
        RenderEngineVtkParams,
    )
    from pydrake.math import RigidTransform, RotationMatrix
    from pydrake.systems.sensors import CameraInfo

    from scenesmith.agent_utils.drake_utils import create_plant_from_dmd

    payload = json.loads(traj_file.read_text(encoding="utf-8"))
    poses = payload.get("waypoints", [])
    if not poses:
        raise ValueError(f"No waypoints in {traj_file}")
    selected = poses[:: args.stride]
    if args.max_frames > 0:
        selected = selected[: args.max_frames]

    directive = find_directive(scene_root)
    print(f"Scene directive: {directive}", flush=True)
    print(
        f"Trajectory: {traj_file} ({len(poses)} poses, rendering {len(selected)})",
        flush=True,
    )
    builder, plant, scene_graph = create_plant_from_dmd(directive, scene_dir=scene_root)

    # Register a renderer once. Reuse the same static SceneGraph for every pose.
    renderer_name = "vln_vtk"
    scene_graph.AddRenderer(
        renderer_name,
        MakeRenderEngineVtk(RenderEngineVtkParams(backend="GLX")),
    )
    diagram = builder.Build()
    root_context = diagram.CreateDefaultContext()
    sg_context = scene_graph.GetMyContextFromRoot(root_context)
    query = scene_graph.get_query_output_port().Eval(sg_context)
    world_frame_id = scene_graph.world_frame_id()

    intrinsics = CameraInfo(args.width, args.image_height, math.radians(args.fov_y))
    core = RenderCameraCore(
        renderer_name,
        intrinsics,
        ClippingRange(0.01, args.far),
        RigidTransform(),
    )
    color_cam = ColorRenderCamera(core, show_window=False)
    depth_cam = DepthRenderCamera(core, DepthRange(args.near, args.far))

    rgb_dir = out / "rgb"
    depth_dir = out / "depth"
    preview_dir = out / "depth_preview"
    for folder in (rgb_dir, depth_dir, preview_dir):
        folder.mkdir(parents=True, exist_ok=True)

    exported = []
    for counter, pose in enumerate(selected, start=1):
        pose_idx = int(pose.get("step", counter - 1))
        stem = f"{pose_idx:04d}"
        X_WC = camera_to_world(pose)
        X = RigidTransform(RotationMatrix(X_WC[:3, :3]), X_WC[:3, 3])

        # These render queries do NOT invoke ComputeSignedDistanceToPoint.
        rgba = np.asarray(
            query.RenderColorImage(color_cam, world_frame_id, X).data
        ).copy()
        depth = np.asarray(
            query.RenderDepthImage(depth_cam, world_frame_id, X).data
        ).copy()
        if depth.ndim == 3 and depth.shape[-1] == 1:
            depth = depth[..., 0]
        depth = depth.astype(np.float32, copy=False)  # meters along optical +Z
        valid = np.isfinite(depth) & (depth >= args.near) & (depth <= args.far)

        Image.fromarray(rgba[..., :3], mode="RGB").save(rgb_dir / f"{stem}.png")
        # Preserve raw values in the depth .npy (including inf / NaN for invalid readings).
        np.save(depth_dir / f"{stem}.npy", depth)
        # 8-bit grayscale image is only for visual inspection, NOT for training.
        gray = np.zeros_like(depth, dtype=np.uint8)
        gray[valid] = np.clip(
            255.0 * (args.far - depth[valid]) / (args.far - args.near), 0, 255
        ).astype(np.uint8)
        Image.fromarray(gray).save(preview_dir / f"{stem}.png")

        exported.append(
            {
                "index": pose_idx,
                "rgb": f"rgb/{stem}.png",
                "depth_meters": f"depth/{stem}.npy",
                "depth_preview": f"depth_preview/{stem}.png",
                "xyz_world_m": [float(v) for v in X_WC[:3, 3]],
                "yaw_rad": float(pose["yaw_rad"]),
                "X_WC_optical": X_WC.tolist(),
                "valid_depth_fraction": round(float(valid.mean()), 4),
            }
        )
        print(
            f"[{counter}/{len(selected)}] frame {stem}, valid depth: {valid.mean():.1%}",
            flush=True,
        )

    metadata = {
        "scene_source": str(scene_root),
        "scene_directive": str(directive),
        "trajectory": str(traj_file),
        "frame_count": len(exported),
        "camera_frame": "+X right, +Y down, +Z forward",
        "world_frame": "SceneSmith/Drake global coordinate system, +Z up",
        "depth_convention": "Camera optical +Z depth in meters; not Euclidean range. Invalid values may be inf/NaN.",
        "intrinsics": {
            "width": args.width,
            "height": args.image_height,
            "fov_y_deg": args.fov_y,
            "K": intrinsics.intrinsic_matrix().tolist(),
            "depth_near_m": args.near,
            "depth_far_m": args.far,
        },
        "frames": exported,
    }
    (out / "rgbd_manifest.json").write_text(
        json.dumps(metadata, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"RGB, Depth and manifest saved to: {out}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Render SceneSmith VLN trajectory with Drake VTK RGB+Depth"
    )
    parser.add_argument(
        "--scene", required=True, type=Path, help="Path to scene_000 folder"
    )
    parser.add_argument(
        "--trajectory",
        type=Path,
        help="Path to trajectory.json; default scene/vln/trajectory_000/trajectory.json",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="Output directory; defaults to trajectory.json parent",
    )
    parser.add_argument("--width", type=int, default=640)
    parser.add_argument("--image-height", type=int, default=480)
    parser.add_argument(
        "--fov-y", type=float, default=75.0, help="Vertical FoV in degrees"
    )
    parser.add_argument(
        "--near", type=float, default=0.1, help="Min valid depth (meters)"
    )
    parser.add_argument(
        "--far", type=float, default=20.0, help="Max valid depth (meters)"
    )
    parser.add_argument(
        "--stride", type=int, default=1, help="Render one pose every N waypoints"
    )
    parser.add_argument(
        "--max-frames", type=int, default=0, help="0 = all poses; e.g. 3 to smoke-test"
    )
    args = parser.parse_args()
    if args.width < 1 or args.image_height < 1 or args.stride < 1:
        parser.error("width, image-height and stride must be positive")
    if not (0 < args.fov_y < 180) or not (0 < args.near < args.far):
        parser.error("Require 0 < fov-y < 180, and 0 < near < far")
    scene_root = args.scene.expanduser().resolve()
    traj_file = (
        (args.trajectory or scene_root / "vln/trajectory_000/trajectory.json")
        .expanduser()
        .resolve()
    )
    out = (args.output or traj_file.parent).expanduser().resolve()
    if not scene_root.is_dir():
        parser.error(f"Scene does not exist: {scene_root}")
    if not traj_file.is_file():
        parser.error(f"Trajectory does not exist: {traj_file}")
    render_frames(args, scene_root, traj_file, out)


if __name__ == "__main__":
    main()
