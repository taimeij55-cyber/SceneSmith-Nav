#!/usr/bin/env python3
"""Build a first VLN path from SceneSmith's saved layout/object state.

Uses analytic room walls/door openings and furniture bounding boxes instead of
Drake ComputeSignedDistanceToPoint(), which can fail on sharp-edged meshes.
This is a conservative 2D navigation approximation, NOT a certified 3D collision check.

Example:
  python scene_to_vln_path_nomesh.py --scene outputs/2026-11-21/17-10-15/scene_000
  python scene_to_vln_path_nomesh.py --scene .../scene_000 --start 1 2 --goal 6 4
"""
import argparse
import heapq
import json
import math

from collections import deque
from pathlib import Path

import numpy as np

from PIL import Image, ImageDraw

MOVES = [
    (dj, di, math.hypot(dj, di)) for dj in (-1, 0, 1) for di in (-1, 0, 1) if dj or di
]


def room_rectangles(layout):
    placed = layout.get("placed_rooms") or []
    if not placed:
        raise ValueError("house_layout.json has no placed_rooms")
    rects = []
    centers = {}
    for room in placed:
        x0, y0 = map(float, room["position"])
        dx, dy = float(room["width"]), float(room["depth"])
        name = room["room_id"]
        rects.append((name, x0, x0 + dx, y0, y0 + dy))
        centers[name] = np.array([x0 + dx / 2, y0 + dy / 2, 0.0])
    return rects, centers


def wall_segments(layout):
    """Split walls around traversable openings (left-edge convention in SceneSmith)."""
    segments = []
    for room in layout["placed_rooms"]:
        for wall in room.get("walls", []):
            a = np.asarray(wall["start_point"], dtype=float)
            b = np.asarray(wall["end_point"], dtype=float)
            length = float(np.linalg.norm(b - a))
            if length < 1e-8:
                continue
            unit = (b - a) / length
            open_ranges = []
            for opening in wall.get("openings", []):
                kind = str(opening.get("opening_type", "")).lower()
                if kind not in ("door", "open"):
                    continue
                if kind == "door" and (
                    float(opening.get("sill_height", 0.0)) > 0.15
                    or float(opening.get("height", 2.0)) < 1.65
                ):
                    continue
                # Important: SceneSmith defines position_along_wall as LEFT EDGE.
                left = max(0.0, float(opening["position_along_wall"]))
                right = min(length, left + float(opening["width"]))
                if right > left:
                    open_ranges.append((left, right))
            if not open_ranges:
                segments.append((a, b))
                continue
            open_ranges.sort()
            merged = []
            for x0, x1 in open_ranges:
                if merged and x0 <= merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(merged[-1][1], x1))
                else:
                    merged.append((x0, x1))
            cursor = 0.0
            for x0, x1 in merged:
                if x0 > cursor + 1e-6:
                    segments.append((a + unit * cursor, a + unit * x0))
                cursor = max(cursor, x1)
            if cursor < length - 1e-6:
                segments.append((a + unit * cursor, b))
    return segments


def quat_rotation(wxyz):
    w, x, y, z = map(float, wxyz)
    norm = math.sqrt(w * w + x * x + y * y + z * z)
    if norm < 1e-10:
        raise ValueError("Invalid quaternion in saved SceneSmith object")
    w, x, y, z = w / norm, x / norm, y / norm, z / norm
    return np.array(
        [
            [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
            [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
            [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
        ]
    )


def convex_hull(points):
    """Monotonic-chain hull in 2D; needs no scipy/shapely."""
    pts = sorted(set((float(x), float(y)) for x, y in points))
    if len(pts) < 3:
        return np.asarray(pts)

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    low, high = [], []
    for p in pts:
        while len(low) >= 2 and cross(low[-2], low[-1], p) <= 0:
            low.pop()
        low.append(p)
    for p in reversed(pts):
        while len(high) >= 2 and cross(high[-2], high[-1], p) <= 0:
            high.pop()
        high.append(p)
    return np.asarray(low[:-1] + high[:-1])


def object_polygons(state, room_centers, z_low=0.15, z_high=1.75):
    polygons, missing = [], []
    for room_id, room in state.get("rooms", {}).items():
        offset = room_centers.get(room_id)
        if offset is None:
            raise ValueError(f"Room {room_id!r} in house_state.json not in layout")
        for obj in room.get("objects", {}).values():
            kind = obj.get("object_type", "")
            if kind in ("wall", "floor", "thin_covering"):
                continue
            lo, hi = obj.get("bbox_min"), obj.get("bbox_max")
            if lo is None or hi is None:
                missing.append(f"{room_id}/{obj.get('name', '?')}")
                continue
            lo = np.asarray(lo, dtype=float)
            hi = np.asarray(hi, dtype=float)
            xf = obj["transform"]
            R = quat_rotation(xf["rotation_wxyz"])
            t = np.asarray(xf["translation"], dtype=float) + offset
            corners = np.array(
                [
                    [a, b, c]
                    for a in (lo[0], hi[0])
                    for b in (lo[1], hi[1])
                    for c in (lo[2], hi[2])
                ]
            )
            world = corners @ R.T + t
            if float(world[:, 2].max()) <= z_low or float(world[:, 2].min()) >= z_high:
                continue  # rugs, floor decals, high ceiling-only elements
            hull = convex_hull(world[:, :2])
            if len(hull) >= 3:
                polygons.append((hull, obj.get("name", "?")))
    return polygons, missing


def segment_dist2(points, a, b):
    v = b - a
    denom = max(float(np.dot(v, v)), 1e-12)
    t = np.clip((points - a) @ v / denom, 0.0, 1.0)
    d = points - (a + t[:, None] * v)
    return np.einsum("ij,ij->i", d, d)


def bbox_occupied(points, hull, radius):
    # Monotonic chain returns CCW polygons.
    inside = np.ones(len(points), dtype=bool)
    near = np.zeros(len(points), dtype=bool)
    for idx, a in enumerate(hull):
        b = hull[(idx + 1) % len(hull)]
        cross = (b[0] - a[0]) * (points[:, 1] - a[1]) - (b[1] - a[1]) * (
            points[:, 0] - a[0]
        )
        inside &= cross >= -1e-9
        near |= segment_dist2(points, a, b) <= radius * radius
    return inside | near


def build_grid(rects, walls, objects, resolution, radius):
    xmin = min(r[1] for r in rects) - resolution
    xmax = max(r[2] for r in rects) + resolution
    ymin = min(r[3] for r in rects) - resolution
    ymax = max(r[4] for r in rects) + resolution
    nx = math.ceil((xmax - xmin) / resolution)
    ny = math.ceil((ymax - ymin) / resolution)
    xs = xmin + (np.arange(nx) + 0.5) * resolution
    ys = ymin + (np.arange(ny) + 0.5) * resolution
    XX, YY = np.meshgrid(xs, ys)
    pts = np.stack((XX.ravel(), YY.ravel()), axis=-1)
    allowed = np.zeros((ny, nx), dtype=bool)
    for _, x0, x1, y0, y1 in rects:
        allowed |= (XX >= x0) & (XX <= x1) & (YY >= y0) & (YY <= y1)
    blocked = ~allowed.ravel()
    # Assume wall is ~10cm thick. Dilate by agent radius; openings remain traversable.
    wall_clearance = radius + 0.05
    for a, b in walls:
        blocked |= segment_dist2(pts, a, b) <= wall_clearance**2
    for hull, name in objects:
        blocked |= bbox_occupied(pts, hull, radius)
    free = (~blocked).reshape(ny, nx)
    return free, allowed, xs, ys


def valid_neighbors(node, free):
    j, i = node
    ny, nx = free.shape
    for dj, di, length in MOVES:
        nj, ni = j + dj, i + di
        if not (0 <= nj < ny and 0 <= ni < nx and free[nj, ni]):
            continue
        if dj and di and not (free[j + dj, i] and free[j, i + di]):
            continue
        yield (nj, ni), length


def nearest_free(xy, free, xs, ys):
    ji, ii = np.where(free)
    if not len(ji):
        raise RuntimeError(
            "No free cells. Check walls, door openings and object bboxes."
        )
    d2 = (xs[ii] - xy[0]) ** 2 + (ys[ji] - xy[1]) ** 2
    k = int(np.argmin(d2))
    if d2[k] > 0.75**2:
        raise RuntimeError(f"Point {xy} is >0.75m from free space")
    return int(ji[k]), int(ii[k])


def dijkstra(start, free):
    dists, prev = {start: 0.0}, {}
    heap = [(0.0, start)]
    while heap:
        dist, node = heapq.heappop(heap)
        if dist > dists[node] + 1e-9:
            continue
        for nb, step in valid_neighbors(node, free):
            nd = dist + step
            if nd < dists.get(nb, math.inf):
                dists[nb] = nd
                prev[nb] = node
                heapq.heappush(heap, (nd, nb))
    return dists


def auto_endpoints(free):
    remaining = set(zip(*np.where(free)))
    biggest = []
    while remaining:
        seed = next(iter(remaining))
        component, queue = [], deque([seed])
        remaining.remove(seed)
        while queue:
            p = queue.popleft()
            component.append(p)
            for nb, _ in valid_neighbors(p, free):
                if nb in remaining:
                    remaining.remove(nb)
                    queue.append(nb)
        if len(component) > len(biggest):
            biggest = component
    if len(biggest) < 2:
        raise RuntimeError(
            "No connected navigable component with at least two grid cells"
        )
    d = dijkstra(biggest[0], free)
    a = max(d, key=d.get)
    d = dijkstra(a, free)
    b = max(d, key=d.get)
    return a, b


def astar(start, goal, free):
    queue = [(0.0, 0.0, start)]
    dist, parent = {start: 0.0}, {}
    while queue:
        _, g, node = heapq.heappop(queue)
        if node == goal:
            route = [node]
            while route[-1] != start:
                route.append(parent[route[-1]])
            return route[::-1]
        if g > dist[node] + 1e-9:
            continue
        for nb, length in valid_neighbors(node, free):
            new_g = g + length
            if new_g < dist.get(nb, math.inf):
                dist[nb], parent[nb] = new_g, node
                h = math.hypot(goal[0] - nb[0], goal[1] - nb[1])
                heapq.heappush(queue, (new_g + h, new_g, nb))
    raise RuntimeError("No route found. Check plotted occupancy and door openings.")


def resample_xy(points, step):
    result = [points[0]]
    for a, b in zip(points[:-1], points[1:]):
        n = max(1, math.ceil(math.dist(a, b) / step))
        for k in range(1, n + 1):
            s = k / n
            result.append((a[0] * (1 - s) + b[0] * s, a[1] * (1 - s) + b[1] * s))
    return result


def plot_grid(free, allowed, path, filename):
    ny, nx = free.shape
    im = Image.new("RGB", (nx, ny), (170, 170, 170))
    px = im.load()
    for j in range(ny):
        for i in range(nx):
            px[i, ny - j - 1] = (
                (255, 255, 255)
                if free[j, i]
                else ((36, 36, 36) if allowed[j, i] else (170, 170, 170))
            )
    if path:
        draw = ImageDraw.Draw(im)
        points = [(i, ny - j - 1) for j, i in path]
        draw.line(points, fill=(230, 50, 50), width=2)
        for (x, y), color in ((points[0], (0, 180, 0)), (points[-1], (0, 50, 230))):
            draw.ellipse((x - 2, y - 2, x + 2, y + 2), fill=color)
    im.resize((nx * 6, ny * 6), Image.Resampling.NEAREST).save(filename)


def main():
    p = argparse.ArgumentParser(
        description="VLN path without problematic Drake mesh point-distance queries"
    )
    p.add_argument("--scene", required=True, type=Path)
    p.add_argument("--start", type=float, nargs=2, metavar=("X", "Y"))
    p.add_argument("--goal", type=float, nargs=2, metavar=("X", "Y"))
    p.add_argument("--resolution", type=float, default=0.15)
    p.add_argument("--radius", type=float, default=0.23)
    p.add_argument("--height", type=float, default=1.40)
    p.add_argument("--step", type=float, default=0.20)
    p.add_argument("--output", type=Path)
    args = p.parse_args()
    if (args.start is None) != (args.goal is None):
        p.error("Set --start and --goal together, or neither")
    root = args.scene.resolve()
    layout_file = root / "house_layout.json"
    dirs = [
        "combined_house",
        "combined_house_after_ceiling",
        "combined_house_after_wall_objects",
        "combined_house_after_furniture",
    ]
    state_file = next(
        (
            root / s / "house_state.json"
            for s in dirs
            if (root / s / "house_state.json").is_file()
        ),
        None,
    )
    if not layout_file.is_file() or state_file is None:
        p.error(f"Missing {layout_file} or combined_house*/house_state.json")
    layout = json.loads(layout_file.read_text(encoding="utf-8"))
    state = json.loads(state_file.read_text(encoding="utf-8"))
    rects, centers = room_rectangles(layout)
    walls = wall_segments(layout)
    objs, missing = object_polygons(state, centers)
    print(
        f"Rooms: {[r[0] for r in rects]}; wall segments: {len(walls)}; object footprints: {len(objs)}"
    )
    print(f"Object source: {state_file}")
    if missing:
        print(f"Warning: {len(missing)} objects missing bbox, omitted: {missing[:8]}")
    free, allowed, xs, ys = build_grid(rects, walls, objs, args.resolution, args.radius)
    print(f"Grid: {free.shape}; free cells: {int(free.sum())} / {int(allowed.sum())}")
    out = args.output or root / "vln" / "trajectory_000"
    out.mkdir(parents=True, exist_ok=True)
    plot_grid(free, allowed, None, out / "occupancy.png")
    if args.start is None:
        start, goal = auto_endpoints(free)
    else:
        start = nearest_free(args.start, free, xs, ys)
        goal = nearest_free(args.goal, free, xs, ys)
    cells = astar(start, goal, free)
    plot_grid(free, allowed, cells, out / "planned_path.png")
    raw_xy = [(float(xs[i]), float(ys[j])) for j, i in cells]
    dense = resample_xy(raw_xy, args.step)
    poses = []
    for k, (x, y) in enumerate(dense):
        if k + 1 < len(dense):
            xb, yb = dense[k + 1]
            yaw = math.atan2(yb - y, xb - x)
        else:
            xa, ya = dense[k - 1] if k else (x - 1.0, y)
            yaw = math.atan2(y - ya, x - xa)
        poses.append(
            dict(
                step=k,
                x=round(x, 4),
                y=round(y, 4),
                z=args.height,
                yaw_rad=round(yaw, 5),
            )
        )
    length_m = sum(math.dist(a, b) for a, b in zip(raw_xy[:-1], raw_xy[1:]))
    payload = dict(
        scene_id=root.name,
        source_scene=str(root),
        source_state=str(state_file),
        obstacle_model="2D projected object bounding boxes + walls with door openings (approximation)",
        full_3d_collision_validated=False,
        instruction=None,
        coordinate_system="Drake global +Z up, XY horizontal, yaw from +X",
        start_xy=list(raw_xy[0]),
        goal_xy=list(raw_xy[-1]),
        path_length_m=round(length_m, 3),
        waypoints=poses,
    )
    (out / "trajectory.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"Path: {length_m:.2f} m, {len(poses)} poses")
    print(f"Outputs: {out}")
    print(
        "IMPORTANT: this is an approximate 2D path. Visually inspect planned_path.png before using it for training."
    )


if __name__ == "__main__":
    main()
