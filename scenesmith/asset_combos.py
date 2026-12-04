"""Prompt-driven, reusable asset trees with isolated parallel batch workers.

This is an offline kit authoring workflow, not a navigation pipeline replacement.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import threading
import time

from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from pathlib import Path
from typing import Annotated, Literal

import numpy as np

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from scipy.spatial.transform import Rotation
from shapely import affinity
from shapely.geometry import MultiPoint

PROJECT = Path(__file__).resolve().parents[1]
Size = tuple[
    Annotated[float, Field(gt=0)],
    Annotated[float, Field(gt=0)],
    Annotated[float, Field(gt=0)],
]
Name = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]*$")]
EnglishQuery = Annotated[str, Field(min_length=1, pattern=r"^[ -~]*[A-Za-z][ -~]*$")]


class MemberSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    id: Name
    asset_query: EnglishQuery
    category: Literal["furniture", "manipuland"]
    dimensions_m: Size
    count: int = Field(default=1, ge=1, le=64)
    parent: Name | None = None
    relation: Literal["floor", "on_surface"] = "on_surface"
    notes: str = ""


class ComboRecipe(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    title: str
    style: str
    root_id: Name
    members: list[MemberSpec] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_tree(self):
        by_id = {m.id: m for m in self.members}
        if len(by_id) != len(self.members):
            raise ValueError("Member IDs must be unique")
        if self.root_id not in by_id:
            raise ValueError("root_id must reference a member")
        root = by_id[self.root_id]
        if root.parent is not None or root.count != 1 or root.relation != "floor":
            raise ValueError("Root must be one floor-supported object without a parent")
        for member in self.members:
            if member.id == self.root_id:
                continue
            if member.parent not in by_id:
                raise ValueError(f"Unknown parent of {member.id}: {member.parent}")
            seen = {member.id}
            current = member
            while current.parent is not None:
                if current.parent in seen:
                    raise ValueError("Asset tree contains a cycle")
                seen.add(current.parent)
                current = by_id[current.parent]
            if current.id != self.root_id:
                raise ValueError("Every member must descend from the root")
        instances = self.instances()
        if len(instances) > 128:
            raise ValueError("One kit supports at most 128 instances")
        return self

    def instances(self):
        groups = {}
        pending = list(self.members)
        result = []
        while pending:
            ready = next(m for m in pending if m.parent is None or m.parent in groups)
            parents = groups[ready.parent] if ready.parent else [None]
            group = []
            for parent in parents:
                for _ in range(ready.count):
                    instance = {
                        "id": f"{ready.id}_{len(group):03d}",
                        "spec_id": ready.id,
                        "parent_id": parent,
                        "relation": ready.relation,
                    }
                    group.append(instance["id"])
                    result.append(instance)
                    if len(result) > 128:
                        raise ValueError("One kit supports at most 128 instances")
            groups[ready.id] = group
            pending.remove(ready)
        return result


class Placement(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    id: str
    surface_index: int = Field(default=0, ge=0)
    xy: tuple[float, float]
    yaw_deg: float


class PlacementPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    placements: list[Placement]


class QueryTranslations(BaseModel):
    model_config = ConfigDict(extra="forbid")
    queries: list[EnglishQuery]


class IndexedPlacement(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    instance_index: int = Field(ge=0, strict=True)
    surface_index: int = Field(default=0, ge=0)
    xy: tuple[float, float]
    yaw_deg: float


class IndexedPlacementPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    placements: list[IndexedPlacement]


class LanguageModel:
    def __init__(self, model, log_path=None):
        from openai import OpenAI

        from scenesmith.utils.local_credentials import load_deepseek_credentials

        load_deepseek_credentials()
        self.model = model
        self.client = OpenAI(
            api_key=os.environ["DEEPSEEK_API_KEY"],
            base_url=os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
            timeout=180,
            max_retries=0,
        )
        self.calls = 0
        self.log_path = log_path
        self.log_lock = threading.Lock()

    def json(self, system, user):
        self.calls += 1
        reply = self.client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            response_format={"type": "json_object"},
        )
        content = reply.choices[0].message.content
        if self.log_path:
            with self.log_lock, self.log_path.open("a") as log:
                log.write(
                    json.dumps(
                        {"system": system, "user": user, "response": content},
                        ensure_ascii=False,
                    )
                    + "\n"
                )
        return json.loads(content)

    def create_completion(self, *, messages, **kwargs):
        return json.dumps(self.json(messages[0]["content"], messages[1]["content"]))


def plan_recipe(prompt, model):
    system = (
        """Design ONE reusable 3D furniture/object kit from a Chinese or English prompt.
Return only JSON matching this schema: """
        + json.dumps(ComboRecipe.model_json_schema())
        + """
Keep the user's exact requested quantities and requested contents. Choose practical moderate
quantities when omitted. No walls, rooms, camera or lighting. Use concise English asset_query
including style and requested colors. Dimensions are plausible XYZ in meters (Z is up), not
instructions to distort models. IDs are English identifiers. The root is the primary object,
count=1, parent=null, relation=floor. Every other group names a parent group. count means
instances PER PARENT instance: 4 chairs under one table, 1 cushion per chair gives 4 cushions.
on_surface means genuinely supported by a parent horizontal surface (books on shelf, dishes
on table, keyboard on desk). floor means sits on ground, positioned relative to its parent,
not on top of it (chairs around a table). Use separate groups for visually different items.
Avoid unsolicited extra objects. Keep total instances <=128. This backend retrieves existing
prepared models, so do not require custom geometry or unsupported hanging/articulated poses.
Notes should express intended relative position, shelf distribution and relationships.
"""
    )
    raw = model.json(system, prompt)
    # The lexical asset index is English. Translate only query text, without
    # regenerating the tree, dimensions, quantities or placement instructions.
    members = [m for m in raw["members"] if not m["asset_query"].isascii()]
    if members:
        translated = QueryTranslations.model_validate(
            model.json(
                "Translate these 3D asset search queries into concise English. Return JSON "
                '{"queries":["English query", ...]} in exactly the input order and count. '
                "Use ASCII English text. Preserve object type, material, color, shape and pose. "
                "Do not substitute objects or add requirements. Size is stored separately.",
                json.dumps([m["asset_query"] for m in members], ensure_ascii=False),
            )
        )
        for member, query in zip(members, translated.queries, strict=True):
            member["asset_query"] = query
    return ComboRecipe.model_validate(raw)


def pose_matrix(p):
    m = np.eye(4)
    m[:3, :3] = Rotation.from_quat(p["rotation_wxyz"], scalar_first=True).as_matrix()
    m[:3, 3] = p["translation"]
    return m


def pose_dict(m):
    return {
        "translation": m[:3, 3].tolist(),
        "rotation_wxyz": Rotation.from_matrix(m[:3, :3])
        .as_quat(scalar_first=True)
        .tolist(),
    }


def bounds(obj, transform=None):
    lo, hi = np.asarray(obj["bbox_min"]), np.asarray(obj["bbox_max"])
    corners = np.array(
        [
            [x, y, z, 1]
            for x in [lo[0], hi[0]]
            for y in [lo[1], hi[1]]
            for z in [lo[2], hi[2]]
        ]
    )
    points = (
        corners @ (pose_matrix(obj["transform"]) if transform is None else transform).T
    )[:, :3]
    return (
        MultiPoint(points[:, :2]).convex_hull,
        float(points[:, 2].min()),
        float(points[:, 2].max()),
    )


def transformed_surfaces(template, transform):
    surfaces = deepcopy(template["support_surfaces"])
    for s in surfaces:
        s["transform"] = pose_dict(transform @ pose_matrix(s["transform"]))
    return surfaces


def support_polygon(surface):
    return MultiPoint(np.asarray(surface["mesh"]["vertices"])[:, :2]).convex_hull


def supported_ancestors(instance, by_instance):
    result = set()
    current = instance
    while current["parent_id"] is not None and current["relation"] == "on_surface":
        result.add(current["parent_id"])
        current = by_instance[current["parent_id"]]
    return result


def collision_free(obj, transform, placed, allowed_supports, tolerance=0.003):
    poly, zlo, zhi = bounds(obj, transform)
    for oid, other in placed.items():
        if oid in allowed_supports:
            continue
        op, olo, ohi = bounds(other)
        if (
            min(zhi, ohi) - max(zlo, olo) > tolerance
            and poly.intersection(op).area > 1e-7
        ):
            return False
    return True


class PlacementFitError(ValueError):
    """Structured placement error identifying which spec/surface failed and why."""

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        spec_id: str | None = None,
        instance_id: str | None = None,
        surface_index: int | None = None,
        obj_size_m: list[float] | None = None,
        surface_size_xy: list[float] | None = None,
    ):
        super().__init__(message)
        self.reason = reason
        self.spec_id = spec_id
        self.instance_id = instance_id
        self.surface_index = surface_index
        self.obj_size_m = obj_size_m
        self.surface_size_xy = surface_size_xy


def _load_parent_mesh(parent):
    geometry_path = parent.get("geometry_path")
    if not geometry_path or not Path(geometry_path).is_file():
        return None
    from scenesmith.agent_utils.support_surface_extraction import _load_and_prepare_mesh

    mesh = _load_and_prepare_mesh(Path(geometry_path))
    scale = parent.get("scale_factor")
    if scale is not None:
        mesh.apply_scale(float(scale))
    return mesh


def _footprint_has_clearance(
    parent_mesh, surface_to_parent, moved_poly, surface_z, height
):
    """Check vertical clearance over the actual placed footprint against parent geometry."""
    x0, y0, x1, y1 = moved_poly.bounds
    cx, cy = moved_poly.centroid.coords[0]
    candidates = [(cx, cy)]
    for x in np.linspace(x0, x1, 3):
        for y in np.linspace(y0, y1, 3):
            if moved_poly.buffer(1e-6).covers(MultiPoint([(x, y)])):
                candidates.append((float(x), float(y)))
    origins_local = np.array(
        [[x, y, surface_z + 0.005] for x, y in candidates], dtype=float
    )
    origins_hom = np.column_stack([origins_local, np.ones(len(origins_local))])
    ray_origins = (surface_to_parent @ origins_hom.T).T[:, :3]
    up_dir = surface_to_parent[:3, :3] @ np.array([0.0, 0.0, 1.0])
    ray_directions = np.tile(up_dir, (len(ray_origins), 1))
    locations, index_ray, _ = parent_mesh.ray.intersects_location(
        ray_origins=ray_origins,
        ray_directions=ray_directions,
        multiple_hits=False,
    )
    if len(locations) == 0:
        return True
    distances = np.linalg.norm(locations - ray_origins[index_ray], axis=1) + 0.005
    return float(distances.min()) >= height - 0.005


def fit_on_surface(
    template,
    surface,
    preferred,
    yaw_deg,
    placed,
    allowed_supports,
    *,
    parent_mesh=None,
    surface_to_parent=None,
    instance_id: str | None = None,
    spec_id: str | None = None,
    surface_index: int | None = None,
):
    """Use a real HSM surface hull; search only valid, non-overlapping placements."""
    polygon = support_polygon(surface)
    x0, y0, x1, y1 = polygon.bounds
    surface_size_xy = [round(float(x1 - x0), 3), round(float(y1 - y0), 3)]
    desired = np.array(
        [
            (x0 + x1) / 2 + preferred[0] * (x1 - x0) / 2,
            (y0 + y1) / 2 + preferred[1] * (y1 - y0) / 2,
        ]
    )
    points = [desired] + [
        np.array([x, y])
        for x in np.linspace(x0, x1, 25)
        for y in np.linspace(y0, y1, 25)
    ]
    points.sort(key=lambda p: float(np.linalg.norm(p - desired)))
    # Try requested yaw first, then orthogonal axis-aligned fallbacks closest to it.
    yaw_candidates = [float(yaw_deg)]
    for fallback_yaw in sorted(
        (0.0, 90.0, 180.0, 270.0),
        key=lambda a: abs(((a - yaw_deg + 180.0) % 360.0) - 180.0),
    ):
        if all(
            abs(((fallback_yaw - existing + 180.0) % 360.0) - 180.0) > 1e-3
            for existing in yaw_candidates
        ):
            yaw_candidates.append(fallback_yaw)
    # HSM frame is on the support surface; clearances describe room above it.
    obj_size_m = [
        round(float(template["bbox_max"][k] - template["bbox_min"][k]), 3)
        for k in range(3)
    ]
    height = template["bbox_max"][2] - template["bbox_min"][2]
    surface_clearance = surface["bounding_box_max"][2] - surface["bounding_box_min"][2]
    label = instance_id or spec_id or "object"
    surf_label = (
        f"surface_index={surface_index}"
        if surface_index is not None
        else "selected surface"
    )
    needs_mesh_clearance = height > surface_clearance + 0.01
    if needs_mesh_clearance and (parent_mesh is None or surface_to_parent is None):
        raise PlacementFitError(
            f"{label} (height={height:.3f}m) is taller than the selected surface clearance ({surface_clearance:.3f}m)",
            reason="too_tall",
            spec_id=spec_id,
            instance_id=instance_id,
            surface_index=surface_index,
            obj_size_m=obj_size_m,
            surface_size_xy=surface_size_xy,
        )
    frame = pose_matrix(surface["transform"])
    surface_z = float(np.percentile(np.asarray(surface["mesh"]["vertices"])[:, 2], 98))
    saw_in_bounds = False
    saw_clearance_ok = False
    for candidate_yaw in yaw_candidates:
        relative = np.eye(4)
        relative[:3, :3] = Rotation.from_euler(
            "z", candidate_yaw, degrees=True
        ).as_matrix()
        local_poly, _, _ = bounds(template, relative)
        center = np.array(local_poly.centroid.coords[0])
        for point in points:
            shift = point - center
            moved = affinity.translate(local_poly, xoff=shift[0], yoff=shift[1])
            if not polygon.buffer(1e-5).covers(moved):
                continue
            saw_in_bounds = True
            if needs_mesh_clearance and not _footprint_has_clearance(
                parent_mesh, surface_to_parent, moved, surface_z, height
            ):
                continue
            saw_clearance_ok = True
            # HSM deliberately lifts its frame for physics spawning. Authoring a
            # static kit must contact the actual mesh plane, not that spawn height.
            relative[:3, 3] = [
                shift[0],
                shift[1],
                surface_z - template["bbox_min"][2] + 0.001,
            ]
            world = frame @ relative
            if collision_free(template, world, placed, allowed_supports):
                return world, shift.tolist()
    if needs_mesh_clearance and saw_in_bounds and not saw_clearance_ok:
        raise PlacementFitError(
            f"{label} (height={height:.3f}m) is taller than the selected surface clearance ({surface_clearance:.3f}m)",
            reason="too_tall",
            spec_id=spec_id,
            instance_id=instance_id,
            surface_index=surface_index,
            obj_size_m=obj_size_m,
            surface_size_xy=surface_size_xy,
        )
    if not saw_in_bounds:
        raise PlacementFitError(
            f"No non-overlapping placement fits the selected real support surface: {label} (size_m={obj_size_m}) does not fit inside {surf_label} bounds (size_xy={surface_size_xy}); choose a wider/deeper surface (check size_xy/area_m2) or rotate yaw_deg",
            reason="footprint_does_not_fit",
            spec_id=spec_id,
            instance_id=instance_id,
            surface_index=surface_index,
            obj_size_m=obj_size_m,
            surface_size_xy=surface_size_xy,
        )
    raise PlacementFitError(
        f"No non-overlapping placement fits the selected real support surface: {label} (size_m={obj_size_m}) collides with siblings on {surf_label} (size_xy={surface_size_xy}); spread siblings to distinct non-overlapping positions or other shelves/surfaces",
        reason="no_free_space",
        spec_id=spec_id,
        instance_id=instance_id,
        surface_index=surface_index,
        obj_size_m=obj_size_m,
        surface_size_xy=surface_size_xy,
    )


def fit_on_floor(template, parent_transform, preferred, yaw_deg, placed):
    desired = parent_transform @ np.array([preferred[0], preferred[1], 0, 1])
    transform = np.eye(4)
    transform[:3, :3] = (
        parent_transform[:3, :3]
        @ Rotation.from_euler("z", yaw_deg, degrees=True).as_matrix()
    )
    center = (np.array(template["bbox_min"][:2]) + template["bbox_max"][:2]) / 2
    offsets = [(0, 0)] + [
        (x, y) for x in np.linspace(-0.5, 0.5, 21) for y in np.linspace(-0.5, 0.5, 21)
    ]
    offsets.sort(key=lambda p: p[0] ** 2 + p[1] ** 2)
    for dx, dy in offsets:
        transform[:3, 3] = [desired[0] + dx, desired[1] + dy, -template["bbox_min"][2]]
        transform[:2, 3] -= transform[:2, :2] @ center
        if collision_free(template, transform, placed, set()):
            return transform.copy()
    raise ValueError(
        "No collision-free floor placement within 0.50m of the requested point"
    )


def placement_context(recipe, templates):
    geometry = []
    for spec in recipe.members:
        t = templates[spec.id]
        surfaces = []
        for i, s in enumerate(t["support_surfaces"]):
            poly = support_polygon(s)
            x0, y0, x1, y1 = poly.bounds
            surfaces.append(
                {
                    "index": i,
                    "frame_xyz": s["transform"]["translation"],
                    "local_xy_bounds": [x0, y0, x1, y1],
                    "size_xy": [round(float(x1 - x0), 3), round(float(y1 - y0), 3)],
                    "area_m2": round(float(poly.area), 3),
                    "clearance_m": s["bounding_box_max"][2] - s["bounding_box_min"][2],
                }
            )
        geometry.append(
            {
                "id": spec.id,
                "query": spec.asset_query,
                "bbox_min": t["bbox_min"],
                "bbox_max": t["bbox_max"],
                "surfaces": surfaces,
                "notes": spec.notes,
            }
        )
    instances = recipe.instances()
    return {
        "recipe": recipe.model_dump(),
        "root_instance": next(i for i in instances if i["parent_id"] is None),
        "placement_instances": [
            {"instance_index": index, **instance}
            for index, instance in enumerate(
                i for i in instances if i["parent_id"] is not None
            )
        ],
        "actual_geometry": geometry,
    }


def plan_placements(recipe, templates, model):
    system = (
        """Plan relative placements for the given reusable kit using ACTUAL geometry.
Return JSON matching """
        + json.dumps(IndexedPlacementPlan.model_json_schema())
        + """
Return one placement for each entry in placement_instances exactly once.
Reference it ONLY by its integer instance_index. Do not output id, spec_id or parent_id.
Python maps these fixed indices to the original instance IDs; never rewrite their names.
All lengths are meters, Z is up.
For on_surface, choose an existing surface_index belonging to its parent asset. Surfaces
are ordered highest first. Always inspect size_xy, area_m2, and clearance_m before picking a
surface_index: match the object's XY dimensions against size_xy (never place cushions/wide items
on thin top rims or narrow backrest strips with tiny depth/area_m2; pick the wide main seat or
shelf surface). xy are NORMALIZED [-1,1] in that surface's local XY bounds: (0,0)=center,
x=-1=left edge, y=-1=front edge. Stay well inside edges. Sibling instances sharing the same
parent_id cannot stack or overlap in XY on one surface: spread them to distinct non-overlapping
positions and across multiple shelves, avoiding top of the bookcase when real inner shelves are
available.
For floor, xy are METERS relative to parent's coordinate frame; choose positions outside
its actual bounding box. Front is -Y, right is +X. yaw_deg is relative to the parent/surface
frame, Z-axis rotation. Orient seats toward their table. Keep exact quantities. Place
related items together while avoiding overlap; allow realistic space between place settings.
No extra instances. Use notes and original prompt intent rather than category-specific rules.
"""
    )
    data = placement_context(recipe, templates)
    required = data["placement_instances"]
    context = json.dumps(data, ensure_ascii=False)
    for attempt in range(3):
        raw = model.json(system, context)
        try:
            indexed = IndexedPlacementPlan.model_validate(raw)
            actual = [p.instance_index for p in indexed.placements]
            if sorted(actual) != list(range(len(required))):
                raise ValueError(
                    f"Return each instance_index exactly once: expected={list(range(len(required)))}, actual={actual}"
                )
            layout = PlacementPlan(
                placements=[
                    Placement(
                        id=required[p.instance_index]["id"],
                        **p.model_dump(exclude={"instance_index"}),
                    )
                    for p in indexed.placements
                ]
            )
            instances = recipe.instances()
            by_instance = {i["id"]: i for i in instances}
            for p in layout.placements:
                instance = by_instance[p.id]
                if instance["relation"] == "on_surface":
                    if any(abs(x) > 1 for x in p.xy):
                        raise ValueError("Surface xy must be normalized within [-1,1]")
                    parent_spec = by_instance[instance["parent_id"]]["spec_id"]
                    parent_surfaces = templates[parent_spec]["support_surfaces"]
                    if p.surface_index >= len(parent_surfaces):
                        raise ValueError(
                            f"surface_index {p.surface_index} out of range for {parent_spec} (count={len(parent_surfaces)})"
                        )
            place_tree(recipe, templates, layout)
            return layout
        except (ValueError, ValidationError) as error:
            if attempt == 2:
                raise
            context += (
                "\nCorrect this invalid layout: "
                + json.dumps(raw)
                + "\nValidation error: "
                + str(error)
            )
    raise AssertionError("Unreachable layout retry")


def place_tree(recipe, templates, layout):
    instructions = {p.id: p for p in layout.placements}
    instances = recipe.instances()
    by_instance = {i["id"]: i for i in instances}
    placed = {}
    relations = []
    parent_meshes = {}
    for instance in instances:
        template = templates[instance["spec_id"]]
        obj = deepcopy(template)
        parent_id = instance["parent_id"]
        surface_id = None
        position_2d = None
        if parent_id is None:
            transform = np.eye(4)
            transform[2, 3] = -obj["bbox_min"][2]
        else:
            p = instructions[instance["id"]]
            parent = placed[parent_id]
            if instance["relation"] == "floor":
                transform = fit_on_floor(
                    obj, pose_matrix(parent["transform"]), p.xy, p.yaw_deg, placed
                )
            else:
                surface = parent["support_surfaces"][p.surface_index]
                height = obj["bbox_max"][2] - obj["bbox_min"][2]
                surface_clearance = (
                    surface["bounding_box_max"][2] - surface["bounding_box_min"][2]
                )
                parent_mesh = None
                surface_to_parent = None
                if height > surface_clearance + 0.01:
                    parent_spec = by_instance[parent_id]["spec_id"]
                    if parent_spec not in parent_meshes:
                        parent_meshes[parent_spec] = _load_parent_mesh(parent)
                    parent_mesh = parent_meshes[parent_spec]
                    if parent_mesh is not None:
                        surface_to_parent = np.linalg.inv(
                            pose_matrix(parent["transform"])
                        ) @ pose_matrix(surface["transform"])
                transform, position_2d = fit_on_surface(
                    obj,
                    surface,
                    p.xy,
                    p.yaw_deg,
                    placed,
                    supported_ancestors(instance, by_instance),
                    parent_mesh=parent_mesh,
                    surface_to_parent=surface_to_parent,
                    instance_id=instance["id"],
                    spec_id=instance["spec_id"],
                    surface_index=p.surface_index,
                )
                surface_id = surface["surface_id"]
        obj["object_id"] = instance["id"]
        obj["transform"] = pose_dict(transform)
        obj["support_surfaces"] = transformed_surfaces(template, transform)
        for s in obj["support_surfaces"]:
            s["surface_id"] = instance["id"] + "__" + s["surface_id"]
        if surface_id is not None:
            actual_rel_rot = (
                np.linalg.inv(pose_matrix(surface["transform"])) @ transform
            )[:3, :3]
            actual_yaw = float(np.arctan2(actual_rel_rot[1, 0], actual_rel_rot[0, 0]))
            obj["placement_info"] = {
                "parent_surface_id": surface_id,
                "position_2d": position_2d,
                "rotation_2d": actual_yaw,
                "placement_method": "prompt_combo",
            }
        obj["metadata"]["combo_spec_id"] = instance["spec_id"]
        obj["metadata"]["combo_parent_id"] = parent_id
        placed[instance["id"]] = obj
        relations.append({**instance, "support_surface_id": surface_id})
    return placed, relations


def _create_sam3d_library():
    import bpy  # noqa: F401 -- initialize before Drake, including in spawned workers.

    from scenesmith.agent_utils.sam3d_objects import Sam3DObjects

    library = Sam3DObjects(
        {
            "cache_dir": "data/scenesmith_sam3d",
            "resize": True,
            "llm_rerank": True,
            "top_k": 16,
        }
    )
    library.rows  # Preload metadata before concurrent read-only selection.
    return library


def _template_from_row(library, spec, row, directory):
    sdf, visual, lower, upper, scale = library.copy_to(
        row, directory, spec.dimensions_m
    )
    return {
        "object_id": spec.id,
        "object_type": spec.category,
        "name": spec.asset_query,
        "description": spec.asset_query,
        "transform": {"translation": [0, 0, 0], "rotation_wxyz": [1, 0, 0, 0]},
        "geometry_path": str(visual),
        "sdf_path": str(sdf),
        "image_path": None,
        "support_surfaces": [],
        "placement_info": None,
        "metadata": {
            "asset_source": "sam3d_objects",
            "object_uid": row["object_uid"],
        },
        "bbox_min": lower.tolist(),
        "bbox_max": upper.tolist(),
        "immutable": False,
        "scale_factor": scale,
    }


def _extract_missing_surfaces(recipe, templates, out):
    from scenesmith.agent_utils.room import (
        RoomScene,
        SceneObject,
        extract_and_propagate_support_surfaces,
    )
    from scenesmith.agent_utils.support_surface_extraction import (
        SupportSurfaceExtractionConfig,
    )

    needed = [
        spec_id
        for spec_id in dict.fromkeys(
            m.parent for m in recipe.members if m.relation == "on_surface"
        )
        if not templates[spec_id]["support_surfaces"]
    ]
    if not needed:
        return
    scene = RoomScene(room_geometry=None, scene_dir=out)
    config = SupportSurfaceExtractionConfig(min_inscribed_radius_m=0.015)
    for spec_id in needed:
        obj = SceneObject.from_dict(templates[spec_id])
        scene.objects[obj.object_id] = obj
        extract_and_propagate_support_surfaces(scene, obj, config)
        surfaces = obj.to_dict()["support_surfaces"]
        surfaces.sort(
            key=lambda s: (-s["transform"]["translation"][2], -support_polygon(s).area)
        )
        if not surfaces:
            raise ValueError(
                f"No real support surface found on {spec_id}; revise the query/asset"
            )
        templates[spec_id]["support_surfaces"] = surfaces


def retrieve_templates(recipe, out, model, asset_workers, fixed_templates=None):
    fixed_templates = fixed_templates or {}
    library = _create_sam3d_library()

    def select(spec):
        return spec.id, library.select(
            spec.asset_query, spec.category, spec.dimensions_m, model, model.model
        )

    requested = [spec for spec in recipe.members if spec.id not in fixed_templates]
    with ThreadPoolExecutor(max_workers=asset_workers) as pool:
        rows = dict(pool.map(select, requested))
    templates = deepcopy(fixed_templates)
    for spec in recipe.members:
        if spec.id in fixed_templates:
            continue
        templates[spec.id] = _template_from_row(
            library, spec, rows[spec.id], out / "assets" / spec.id
        )
    _extract_missing_surfaces(recipe, templates, out)
    return templates


class AssetRevision(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    asset_query: EnglishQuery
    dimensions_m: Size


def _revise_failed_spec(spec, parent_template, error_msg, model, *, reason=None):
    surfaces = [
        {
            "size_xy": [
                round(float(x1 - x0), 3),
                round(float(y1 - y0), 3),
            ],
            "clearance_m": round(
                float(s["bounding_box_max"][2] - s["bounding_box_min"][2]), 3
            ),
        }
        for s in parent_template.get("support_surfaces", [])
        for x0, y0, x1, y1 in [support_polygon(s).bounds]
    ]
    best_surface = max(
        surfaces, key=lambda s: min(s["size_xy"][0], s["size_xy"][1]), default=None
    )
    recommended_max_xy = (
        [
            round(max(0.03, best_surface["size_xy"][0] * 0.78), 3),
            round(max(0.03, best_surface["size_xy"][1] * 0.78), 3),
        ]
        if best_surface is not None
        else None
    )
    revised = AssetRevision.model_validate(
        model.json(
            "An already-retrieved small-object asset failed geometric placement on its parent surface. "
            "Return JSON matching "
            + json.dumps(AssetRevision.model_json_schema())
            + " with a more compact desired size that comfortably fits inside recommended_max_xy (leaving margin for edges/rotation) "
            "and a clean ASCII English asset_query (keeping the same object type) so a better-fitting asset is retrieved.",
            json.dumps(
                {
                    "failed_member": spec.model_dump(),
                    "error": error_msg,
                    "parent_surfaces": surfaces,
                    "recommended_max_xy": recommended_max_xy,
                },
                ensure_ascii=False,
            ),
        )
    )
    dims = list(revised.dimensions_m)
    if best_surface is not None:
        max_w, max_d = sorted(best_surface["size_xy"], reverse=True)
        w, d = dims[0], dims[1]
        if max(w, d) > max_w * 0.85 or min(w, d) > max_d * 0.85:
            scale = min(
                (max_w * 0.80) / max(w, d, 1e-6),
                (max_d * 0.80) / max(min(w, d), 1e-6),
            )
            dims = [
                round(max(0.02, dims[0] * scale), 4),
                round(max(0.02, dims[1] * scale), 4),
                round(max(0.005, dims[2] * scale), 4),
            ]
        if reason == "too_tall" and best_surface["clearance_m"] > 0.02:
            dims[2] = min(dims[2], round(best_surface["clearance_m"] * 0.9, 4))
    return revised.asset_query, tuple(dims)


def plan_and_place_with_recovery(
    recipe,
    templates,
    out,
    model,
    *,
    fixed_ids=None,
    max_asset_retries=2,
    plan_fn=None,
    place_fn=None,
    library=None,
):
    """Plan and place tree, re-retrieving a small-object asset if placement proves impossible."""
    fixed_ids = set(fixed_ids or ())
    plan_fn = plan_fn or plan_placements
    place_fn = place_fn or place_tree
    excluded_uids: dict[str, list[str]] = {}
    retry_counts: dict[str, int] = {}
    by_spec = {m.id: m for m in recipe.members}

    while True:
        try:
            layout = plan_fn(recipe, templates, model)
            placed, relations = place_fn(recipe, templates, layout)
            return layout, placed, relations
        except PlacementFitError as error:
            spec_id = error.spec_id
            if (
                not spec_id
                or spec_id in fixed_ids
                or spec_id not in by_spec
                or retry_counts.get(spec_id, 0) >= max_asset_retries
            ):
                raise
            spec = by_spec[spec_id]
            if spec.category != "manipuland":
                raise
            attempt = retry_counts.get(spec_id, 0) + 1
            retry_counts[spec_id] = attempt
            prev_uid = templates[spec_id].get("metadata", {}).get("object_uid")
            if prev_uid:
                excluded_uids.setdefault(spec_id, []).append(prev_uid)
            if library is None:
                library = _create_sam3d_library()
            parent_template = templates[spec.parent]
            new_query, new_dims = _revise_failed_spec(
                spec, parent_template, str(error), model, reason=error.reason
            )
            excluded = excluded_uids.get(spec_id, [])
            try:
                row = library.select(
                    new_query,
                    spec.category,
                    new_dims,
                    model,
                    model.model,
                    exclude_uids=excluded,
                )
            except Exception:
                # Fall back to original query with revised dimensions if new query yields no hits.
                row = library.select(
                    spec.asset_query,
                    spec.category,
                    new_dims,
                    model,
                    model.model,
                    exclude_uids=excluded,
                )
            spec.asset_query = new_query
            spec.dimensions_m = new_dims
            templates[spec_id] = _template_from_row(
                library, spec, row, out / "assets" / f"{spec_id}_retry_{attempt}"
            )
            _extract_missing_surfaces(recipe, templates, out)


def write_kit(out, prompt, recipe, placed, relations):
    from scenesmith.agent_utils.room import RoomScene

    # Store asset references relative to the kit; no source scene dependency.
    for obj in placed.values():
        for key in ["geometry_path", "sdf_path", "image_path"]:
            if obj[key]:
                obj[key] = str(Path(obj[key]).relative_to(out))
    state = {"room_geometry": None, "objects": placed, "text_description": prompt}
    (out / "scene_state.json").write_text(
        json.dumps(state, ensure_ascii=False, indent=2)
    )
    from scripts.build_small_combos import absolute_paths

    scene = RoomScene(room_geometry=None, scene_dir=out)
    scene.restore_from_state_dict(absolute_paths(state, out))
    (out / "combo.dmd.yaml").write_text(
        scene.to_drake_directive(exclude_room_geometry=True, base_dir=out)
    )
    (out / "package.xml").write_text(
        '<package format="2"><name>scene</name><version>1.0.0</version><description>Prompt asset kit</description><maintainer email="noreply@example.com">SceneSmith</maintainer><license>MIT</license></package>'
    )
    manifest = {
        "schema_version": 2,
        "title": recipe.title,
        "prompt": prompt,
        "style": recipe.style,
        "root_object_id": next(r["id"] for r in relations if r["parent_id"] is None),
        "coordinate_system": "root-local meters, Z-up",
        "status": "needs_visual_review",
        "member_ids": list(placed),
        "relations": relations,
    }
    (out / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2)
    )
    report = {
        "instance_count": len(placed),
        "group_counts": {
            m.id: sum(o["metadata"]["combo_spec_id"] == m.id for o in placed.values())
            for m in recipe.members
        },
        "support_containment_checked": True,
        "sibling_bbox_collision_checked": True,
        "full_physics_validation_performed": False,
        "visual_quality_review_required": True,
    }
    (out / "validation.json").write_text(json.dumps(report, indent=2))
    return manifest


def run_worker(spec):
    out = Path(spec["out_dir"]).resolve()
    out.mkdir(parents=True, exist_ok=False)
    os.chdir(PROJECT)
    os.environ.setdefault("MPLCONFIGDIR", str(PROJECT / "outputs/.matplotlib"))
    for key in ["NO_PROXY", "no_proxy"]:
        os.environ[key] = os.environ.get(key, "") + ",127.0.0.1,localhost"
    if not spec["allow_download"]:
        os.environ["HF_HUB_OFFLINE"] = "1"
    model = LanguageModel(spec["model"], out / "model_calls.jsonl")
    timings = {}
    start = time.monotonic()
    prompt = spec["prompt"]
    (out / "prompt.txt").write_text(prompt)
    recipe = plan_recipe(prompt, model)
    (out / "recipe.json").write_text(recipe.model_dump_json(indent=2))
    timings["recipe_seconds"] = time.monotonic() - start
    if spec["plan_only"]:
        return {"out_dir": str(out), "status": "planned", "model_calls": model.calls}
    start = time.monotonic()
    templates = retrieve_templates(recipe, out, model, spec["asset_workers"])
    (out / "asset_templates.json").write_text(
        json.dumps(templates, ensure_ascii=False, indent=2)
    )
    timings["retrieval_and_surfaces_seconds"] = time.monotonic() - start
    start = time.monotonic()
    layout, placed, relations = plan_and_place_with_recovery(
        recipe, templates, out, model, fixed_ids={recipe.root_id}
    )
    (out / "asset_templates.json").write_text(
        json.dumps(templates, ensure_ascii=False, indent=2)
    )
    (out / "placement_plan.json").write_text(layout.model_dump_json(indent=2))
    manifest = write_kit(out, prompt, recipe, placed, relations)
    timings["placement_seconds"] = time.monotonic() - start
    if not spec["no_render"]:
        start = time.monotonic()
        subprocess.run(
            [
                sys.executable,
                str(PROJECT / "scripts/build_small_combos.py"),
                "--render-only",
                "--out-dir",
                str(out),
                "--port-base",
                str(spec["port_base"]),
                "--render-threads",
                str(spec["render_threads"]),
            ],
            check=True,
        )
        timings["export_and_preview_seconds"] = time.monotonic() - start
    timings["model_calls"] = model.calls
    (out / "timings.json").write_text(json.dumps(timings, indent=2))
    return {
        "out_dir": str(out),
        "status": manifest["status"],
        "objects": len(placed),
        "model_calls": model.calls,
    }


def load_requests(path):
    if path.suffix.lower() == ".json":
        items = json.loads(path.read_text())
    elif path.suffix.lower() == ".jsonl":
        items = [
            json.loads(line) for line in path.read_text().splitlines() if line.strip()
        ]
    else:
        items = [line.strip() for line in path.read_text().splitlines() if line.strip()]
    result = []
    for i, item in enumerate(items, 1):
        if isinstance(item, str):
            item = {"id": f"combo_{i:03d}", "prompt": item}
        name = item.get("id", f"combo_{i:03d}")
        if not name or Path(name).name != name or name in {".", ".."}:
            raise ValueError("Batch IDs must be single directory names")
        if not isinstance(item["prompt"], str) or not item["prompt"].strip():
            raise ValueError("Prompts cannot be empty")
        result.append({"id": name, "prompt": item["prompt"]})
    if len({r["id"] for r in result}) != len(result):
        raise ValueError("Batch IDs must be unique")
    if not result:
        raise ValueError("Prompt file is empty")
    return result


def run_batch(requests, out, options):
    out.mkdir(parents=True, exist_ok=True)
    spec_dir = out / "_jobs"
    spec_dir.mkdir(exist_ok=True)
    for request in requests:
        if (out / request["id"]).exists():
            raise FileExistsError(out / request["id"])

    def launch(index, request):
        spec = {
            **options,
            "prompt": request["prompt"],
            "out_dir": str((out / request["id"]).resolve()),
            "port_base": options["port_base"] + index * 4,
        }
        path = spec_dir / (request["id"] + ".json")
        path.write_text(json.dumps(spec, ensure_ascii=False, indent=2))
        log = out / (request["id"] + ".log")
        with log.open("w") as stream:
            child = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "scenesmith.asset_combos",
                    "--worker-spec",
                    str(path.resolve()),
                ],
                cwd=PROJECT,
                stdout=stream,
                stderr=subprocess.STDOUT,
            )
        return {
            "id": request["id"],
            "out_dir": spec["out_dir"],
            "status": "completed" if child.returncode == 0 else "failed",
            "returncode": child.returncode,
            "log": str(log),
        }

    results = []
    with ThreadPoolExecutor(max_workers=options["jobs"]) as executor:
        futures = [executor.submit(launch, i, r) for i, r in enumerate(requests)]
        for future in as_completed(futures):
            result = future.result()
            results.append(result)
            (out / "batch_summary.json").write_text(
                json.dumps(results, ensure_ascii=False, indent=2)
            )
            print(json.dumps(result, ensure_ascii=False), flush=True)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--prompt")
    source.add_argument("--prompt-file", type=Path)
    source.add_argument("--prompts-file", type=Path)
    source.add_argument("--worker-spec", type=Path)
    parser.add_argument("--out-dir", type=Path)
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--asset-workers", type=int, default=4)
    parser.add_argument(
        "--model", default=os.environ.get("DEEPSEEK_MODEL", "deepseek-flash")
    )
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument("--no-render", action="store_true")
    parser.add_argument(
        "--allow-download",
        action="store_true",
        help="Allow missing prepared asset shards to download (default: cached assets only)",
    )
    parser.add_argument("--port-base", type=int, default=22000)
    parser.add_argument("--render-threads", type=int, default=8)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    if args.worker_spec:
        print(
            json.dumps(
                run_worker(json.loads(args.worker_spec.read_text())), ensure_ascii=False
            )
        )
        return
    if args.out_dir is None:
        parser.error("--out-dir is required")
    if min(args.jobs, args.asset_workers, args.render_threads) < 1:
        parser.error("Worker/thread counts must be positive")
    if args.prompts_file:
        requests = load_requests(args.prompts_file)
    else:
        requests = [
            {
                "id": "combo_001",
                "prompt": (
                    args.prompt_file.read_text() if args.prompt_file else args.prompt
                ),
            }
        ]
    if args.port_base < 1024 or args.port_base + 4 * len(requests) > 65535:
        parser.error("Render port range is outside 1024..65535")
    options = {
        k: getattr(args, k)
        for k in [
            "jobs",
            "asset_workers",
            "model",
            "plan_only",
            "no_render",
            "allow_download",
            "port_base",
            "render_threads",
        ]
    }
    results = run_batch(requests, args.out_dir.resolve(), options)
    if any(r["returncode"] for r in results):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
