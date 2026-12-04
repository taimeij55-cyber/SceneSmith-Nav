"""Cached asset trees placed through native Stage 2 checks at designer poses."""

import json
import random
import shutil

from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path

import numpy as np

from shapely.ops import unary_union

from scenesmith.asset_combos import pose_matrix

from .kit_library import transform_kit
from .stage2_constraints import (
    _words,
    bbox_projection,
    violates_corridor_keepout,
    violates_landmark_proximity,
)

DEFAULT_BUNDLE_DIR = (
    Path(__file__).resolve().parents[2] / "data/asset_combos/full_library_360_v1"
)


def restore_bundle_checkpoint(context, state):
    """Restore only previously validated whole groups during native critique reset."""
    groups = defaultdict(dict)
    for oid, record in state["objects"].items():
        if record["metadata"].get("combo_locked"):
            groups[record["metadata"]["combo_instance_id"]][oid] = record
    for instance, records in groups.items():
        expected = getattr(context, "bundle_history", {}).get(instance)
        if expected is None or records.keys() != expected.keys():
            raise ValueError("Checkpoint changes a locked cached bundle: " + instance)
        for oid, record in records.items():
            old = expected[oid]
            unchanged = all(
                record[k] == v
                for k, v in old.items()
                if k not in {"transform", "support_surfaces"}
            )
            before, after = old["transform"], record["transform"]
            q1, q2 = np.asarray(before["rotation_wxyz"]), np.asarray(
                after["rotation_wxyz"]
            )
            same_pose = np.allclose(
                before["translation"], after["translation"], rtol=0, atol=1e-9
            ) and any(
                np.allclose(q1, sign * q2, rtol=0, atol=1e-10) for sign in (1, -1)
            )
            if not (unchanged and same_pose):
                raise ValueError("Checkpoint changes a locked cached bundle: " + oid)
    previous = {
        oid
        for oid, record in context.locked.items()
        if record["metadata"].get("combo_locked")
        and not record["metadata"].get("nav_locked")
    }
    for oid in previous:
        context.locked.pop(oid)
    restored = {
        oid: deepcopy(record)
        for records in groups.values()
        for oid, record in records.items()
    }
    context.locked.update(restored)
    context.manifest.locked_object_ids[:] = list(
        dict.fromkeys(
            [oid for oid in context.manifest.locked_object_ids if oid not in previous]
            + list(restored)
        )
    )


def load_bundles(directory=DEFAULT_BUNDLE_DIR):
    """Read existing manifest/scene_state/assets, including nested batch folders."""
    directory = Path(directory).resolve()
    bundles = []
    for path in sorted(directory.rglob("manifest.json")):
        manifest = json.loads(path.read_text())
        state = json.loads((path.parent / "scene_state.json").read_text())
        objects = state["objects"]
        relations = manifest["relations"]
        floor_ids = [r["id"] for r in relations if r["relation"] == "floor"]
        area = unary_union(
            [
                bbox_projection(
                    (objects[oid]["bbox_min"], objects[oid]["bbox_max"]),
                    pose_matrix(objects[oid]["transform"]),
                )
                for oid in floor_ids
            ]
        ).area
        bundles.append(
            dict(
                bundle_id=(
                    str(path.parent.relative_to(directory))
                    if path.parent != directory
                    else directory.name
                ),
                directory=path.parent,
                manifest=manifest,
                root_name=objects[manifest["root_object_id"]]["name"],
                category=manifest.get("category", path.parent.name.rsplit("_", 1)[0]),
                room_types=manifest.get("room_types", ["*"]),
                footprint_area=float(manifest.get("footprint_area", area)),
                floor_ids=floor_ids,
            )
        )
    return bundles


def summarize_available_bundles(bundles, room_type):
    grouped = defaultdict(list)
    for bundle in bundles:
        if "*" in bundle["room_types"] or room_type in bundle["room_types"]:
            grouped[bundle["category"]].append(bundle)
    return [
        dict(
            category=category,
            count=len(items),
            description=items[0]["root_name"],
            footprint_area_m2=[
                round(min(b["footprint_area"] for b in items), 2),
                round(max(b["footprint_area"] for b in items), 2),
            ],
        )
        for category, items in sorted(grouped.items())
    ]


def rank_candidates(bundles, category, room_type, style_hint, rng):
    candidates = [
        b
        for b in bundles
        if _words(b["category"]) == _words(category)
        and ("*" in b["room_types"] or room_type in b["room_types"])
    ]
    if not candidates:
        return []
    words = set(_words(style_hint or "").split())

    def score(bundle):
        text = _words(
            bundle["manifest"].get("style", "") + " " + bundle["manifest"]["prompt"]
        )
        return sum(word in text for word in words)

    best = max(map(score, candidates))
    preferred = [b for b in candidates if score(b) == best]
    # Start at a medium size among style matches; subsequent size bands shrink.
    start = sorted(round(b["footprint_area"], 1) for b in preferred)[
        len(preferred) // 2
    ]
    bands = defaultdict(list)
    for bundle in candidates:
        band = round(bundle["footprint_area"], 1)
        if band <= start:
            bands[band].append(bundle)
    result = []
    for band in sorted(bands, reverse=True):
        items = sorted(bands[band], key=lambda b: b["bundle_id"])
        rng.shuffle(items)
        items.sort(key=score, reverse=True)
        result.extend(items)
    return result


class BundlePlacement:
    def __init__(self, scene, cfg, bundles, seed=0):
        self.scene, self.cfg, self.bundles = scene, cfg, bundles
        self.rng = random.Random(seed)
        self._physics_baseline = Counter()
        self._reachability_baseline = (1, set())

    def _hard_physics_issues(self):
        from scenesmith.agent_utils.physics_tools import check_physics_violations

        details = check_physics_violations(self.scene, self.cfg, return_details=True)
        # Preserve native geometry checks and exact violation data. Window access
        # is an advisory category, not a hard placement failure.
        return Counter(
            (category, json.dumps(asdict(issue), sort_keys=True, default=str))
            for category, issues in details.items()
            if category != "window_violations"
            for issue in issues
        )

    def check_physics(self):
        return not (self._hard_physics_issues() - self._physics_baseline)

    def _reachability(self):
        from scenesmith.agent_utils.reachability import compute_reachability

        return compute_reachability(self.scene, self.cfg.reachability.robot_width)

    def capture_baseline(self):
        self._physics_baseline = self._hard_physics_issues()
        result = self._reachability()
        self._reachability_baseline = (
            result.num_disconnected_regions,
            set(result.blocking_furniture_ids),
        )

    def check_reachability(self):
        result = self._reachability()
        regions, blockers = self._reachability_baseline
        return result.is_fully_reachable or (
            0 < result.num_disconnected_regions <= regions
            and not (set(result.blocking_furniture_ids) - blockers)
        )

    def check_navigation(self, objects, root_id):
        constraints = self.scene.nav_constraints
        for obj in objects.values():
            world = constraints.world_pose(obj)
            bbox = (obj.bbox_min, obj.bbox_max)
            if violates_corridor_keepout(bbox, world, constraints.plan):
                return False
            footprint = bbox_projection(bbox, world)
            if not constraints.room.buffer(1e-8).covers(footprint):
                return False
            if str(obj.object_id) == root_id and violates_landmark_proximity(
                obj,
                footprint,
                self.scene.room_id,
                constraints.plan,
                exclusion_radius_m=1.5,
            ):
                return False
        return True

    def place_cached_bundle(
        self,
        category,
        x,
        y,
        yaw_deg,
        style_hint=None,
        max_attempts=5,
        scale_factor=1.0,
        bundle_id=None,
    ):
        from scenesmith.agent_utils.room import SceneObject, UniqueID

        if not np.isfinite(scale_factor) or scale_factor <= 0:
            raise ValueError("scale_factor must be finite and positive")
        scene = self.scene
        candidates = rank_candidates(
            self.bundles, category, scene.room_type, style_hint, self.rng
        )
        if bundle_id is not None:
            candidates = [
                b
                for b in self.bundles
                if b["bundle_id"] == bundle_id
                and _words(b["category"]) == _words(category)
                and ("*" in b["room_types"] or scene.room_type in b["room_types"])
            ]
        attempts = []
        if candidates[:max_attempts]:
            self.capture_baseline()
        for bundle in candidates[:max_attempts]:
            # Same room-local pose for every attempt. There is no position search.
            theta = np.radians(yaw_deg)
            transform = np.eye(4)
            transform[:2, :2] = [
                [np.cos(theta), -np.sin(theta)],
                [np.sin(theta), np.cos(theta)],
            ]
            transform[:2, 3] = [x, y]
            prefix = str(
                UniqueID.generate_unique(
                    f'{scene.room_id}__bundle__{bundle["bundle_id"].replace("/", "__")}__',
                    {
                        obj.metadata["combo_instance_id"].removesuffix("__")
                        for obj in scene.objects.values()
                        if "combo_instance_id" in obj.metadata
                    }
                    | {
                        p.name.removesuffix("__")
                        for p in (scene.scene_dir / "cached_bundles").glob("*")
                        if p.is_dir()
                    },
                )
            )
            prefix += "__"
            root_id = prefix + bundle["manifest"]["root_object_id"]
            source_objects = json.loads(
                (bundle["directory"] / "scene_state.json").read_text()
            )["objects"]
            if scale_factor != 1.0:
                # Uniformly scale the full tree around its kit-local origin,
                # including support heights and child offsets.
                for record in source_objects.values():
                    for key in ("bbox_min", "bbox_max"):
                        record[key] = (np.asarray(record[key]) * scale_factor).tolist()
                    record["scale_factor"] *= scale_factor
                    record["transform"]["translation"] = (
                        np.asarray(record["transform"]["translation"]) * scale_factor
                    ).tolist()
                    if record["placement_info"] is not None:
                        record["placement_info"]["position_2d"] = (
                            np.asarray(record["placement_info"]["position_2d"])
                            * scale_factor
                        ).tolist()
                    for surface in record["support_surfaces"]:
                        for key in ("bounding_box_min", "bounding_box_max"):
                            surface[key] = (
                                np.asarray(surface[key]) * scale_factor
                            ).tolist()
                        surface["transform"]["translation"] = (
                            np.asarray(surface["transform"]["translation"])
                            * scale_factor
                        ).tolist()
                        if surface.get("mesh") is not None:
                            surface["mesh"]["vertices"] = (
                                np.asarray(surface["mesh"]["vertices"]) * scale_factor
                            ).tolist()
            records = transform_kit(source_objects, transform, prefix)
            target = scene.scene_dir / "cached_bundles" / prefix
            baseline = dict(scene.objects)
            accepted = False
            try:
                shutil.copytree(bundle["directory"] / "assets", target / "assets")
                if scale_factor != 1.0:
                    from scenesmith.agent_utils.sdf_generator import rescale_sdf

                    # Shared mesh instances must be scaled only once. Only the
                    # copied SDF changes; the cache and other placements stay intact.
                    for sdf in {
                        r["sdf_path"] for r in records.values() if r["sdf_path"]
                    }:
                        rescale_sdf(target / sdf, scale_factor)
                objects = {}
                for oid, record in records.items():
                    record["name"] = prefix + record["name"]
                    for key in ("geometry_path", "sdf_path", "image_path"):
                        if record[key] is not None:
                            record[key] = str((target / record[key]).resolve())
                    obj = SceneObject.from_dict(record)
                    objects[oid] = obj
                # Transactional insertion: don't register permanent locks until all
                # native validators pass. A finally block also cleans loading errors.
                scene.objects.update(objects)
                failure = None
                if not self.check_navigation(objects, root_id):
                    failure = "navigation_or_room_bounds"
                elif not self.check_physics():
                    failure = "new_hard_physics_violation"
                elif not self.check_reachability():
                    failure = "new_reachability_violation"
                if failure is not None:
                    attempts.append(dict(bundle_id=bundle["bundle_id"], reason=failure))
                    continue
                skipped = []
                removed = set()
                for oid, obj in objects.items():
                    if oid != root_id and violates_landmark_proximity(
                        obj,
                        bbox_projection(
                            (obj.bbox_min, obj.bbox_max),
                            scene.nav_constraints.world_pose(obj),
                        ),
                        scene.room_id,
                        scene.nav_constraints.plan,
                        exclusion_radius_m=1.5,
                    ):
                        removed.add(oid)
                        skipped.append(dict(object_id=oid, reason="landmark_proximity"))
                # A removed support cannot leave floating descendants behind.
                children = defaultdict(list)
                for oid, obj in objects.items():
                    children[obj.metadata["combo_parent_id"]].append(oid)
                queue = list(removed)
                while queue:
                    for oid in children[queue.pop()]:
                        if oid not in removed:
                            removed.add(oid)
                            queue.append(oid)
                            skipped.append(
                                dict(object_id=oid, reason="removed_support")
                            )
                supports = {
                    obj.metadata["combo_parent_id"] for obj in objects.values()
                } | {root_id}
                for oid in removed:
                    scene.objects.pop(oid)
                kept = {oid: obj for oid, obj in objects.items() if oid not in removed}
                for oid, obj in kept.items():
                    if oid in supports:
                        obj.metadata["surface_populated"] = True
                root = kept[root_id]
                root.metadata.update(
                    cached_bundle_id=bundle["bundle_id"],
                    cached_bundle_category=category,
                    cached_bundle_scale=scale_factor,
                )
                snapshots = {
                    oid: obj.to_dict(scene_dir=scene.scene_dir)
                    for oid, obj in kept.items()
                }
                scene.nav_constraints.locked.update(snapshots)
                if not hasattr(scene.nav_constraints, "bundle_history"):
                    scene.nav_constraints.bundle_history = {}
                scene.nav_constraints.bundle_history[prefix] = deepcopy(snapshots)
                scene.nav_constraints.manifest.locked_object_ids.extend(kept)
                accepted = True
                return dict(
                    fit=True,
                    bundle_id=bundle["bundle_id"],
                    root_object_id=root_id,
                    placed_object_ids=list(kept),
                    skipped_items=skipped,
                    scale_factor=scale_factor,
                )
            finally:
                if not accepted:
                    scene.objects.clear()
                    scene.objects.update(baseline)
                    if target.exists():
                        shutil.rmtree(target)
        return dict(
            fit=False,
            reason="no_valid_placement",
            attempts=attempts,
            next_step="Choose another position/yaw, a modest uniform scale, or another bundle; retry before individual generation.",
        )

    def _editable_members(self, root_object_id):
        root = self.scene.objects[root_object_id]
        if "cached_bundle_id" not in root.metadata:
            raise ValueError("Use the root_object_id returned by place_cached_bundle")
        members = {
            oid: obj
            for oid, obj in self.scene.objects.items()
            if obj.metadata.get("combo_instance_id")
            == root.metadata["combo_instance_id"]
        }
        if any(obj.metadata.get("nav_locked") for obj in members.values()):
            raise ValueError(
                "Cannot edit a bundle containing a locked navigation object"
            )
        return root, members

    def remove_cached_bundle(self, root_object_id):
        _, members = self._editable_members(root_object_id)
        context = self.scene.nav_constraints
        for oid in members:
            self.scene.objects.pop(oid)
            context.locked.pop(str(oid), None)
        context.manifest.locked_object_ids[:] = [
            oid for oid in context.manifest.locked_object_ids if oid not in members
        ]
        # Keep copied assets: native critique checkpoints can still refer to them.
        return dict(removed_object_ids=list(members))

    def revise_cached_bundle(
        self,
        root_object_id,
        x,
        y,
        yaw_deg,
        scale_factor=None,
        bundle_id=None,
        style_hint=None,
    ):
        """Atomically replace a group at a revised pose; failed revisions restore it."""
        root, _ = self._editable_members(root_object_id)
        scene = self.scene
        context = scene.nav_constraints
        objects_before = dict(scene.objects)
        locks_before = dict(context.locked)
        ids_before = list(context.manifest.locked_object_ids)
        accepted = False
        try:
            self.remove_cached_bundle(root_object_id)
            result = self.place_cached_bundle(
                root.metadata["cached_bundle_category"],
                x,
                y,
                yaw_deg,
                style_hint=style_hint,
                max_attempts=1,
                scale_factor=(
                    root.metadata["cached_bundle_scale"]
                    if scale_factor is None
                    else scale_factor
                ),
                bundle_id=bundle_id or root.metadata["cached_bundle_id"],
            )
            accepted = result["fit"]
            return result
        finally:
            if not accepted:
                scene.objects.clear()
                scene.objects.update(objects_before)
                context.locked.clear()
                context.locked.update(locks_before)
                context.manifest.locked_object_ids[:] = ids_before

    def tools(self):
        from agents import function_tool

        @function_tool(failure_error_function=None)
        def revise_cached_bundle(
            root_object_id: str,
            x: float,
            y: float,
            yaw_deg: float,
            scale_factor: float | None = None,
            bundle_id: str | None = None,
            style_hint: str | None = None,
        ) -> str:
            """Revise an accepted group during normal room design/critique.

            XY/yaw are absolute room-local pose; scale_factor is absolute relative
            to the cache (None preserves current scale). Omit bundle_id to keep
            the variant; supply another to replace it. Failure restores the old
            group; success returns new object IDs. Navigation keys stay locked.
            """
            return json.dumps(
                self.revise_cached_bundle(
                    root_object_id, x, y, yaw_deg, scale_factor, bundle_id, style_hint
                )
            )

        @function_tool(failure_error_function=None)
        def remove_cached_bundle(root_object_id: str) -> str:
            """Remove a cached group as part of normal room redesign.

            Use this instead of removing individual locked group members.
            Navigation landmarks/blockers cannot be removed.
            """
            return json.dumps(self.remove_cached_bundle(root_object_id))

        return [self.tool(), revise_cached_bundle, remove_cached_bundle]

    def tool(self):
        from agents import function_tool

        @function_tool(failure_error_function=None)
        def place_cached_bundle(
            category: str,
            x: float,
            y: float,
            yaw_deg: float,
            style_hint: str | None = None,
            max_attempts: int = 5,
            scale_factor: float = 1.0,
            bundle_id: str | None = None,
        ) -> str:
            """Place a complete cached functional kit at room-local XY meters/yaw degrees.

            Use a category from the available-bundle summary. Native physics,
            reachability and navigation checks try up to max_attempts variants
            at this same pose. Use max_attempts=1 to decide adjustments yourself.
            On fit=false, inspect attempts and retry with another XY/yaw, modest
            scale_factor (e.g. 0.9), or a specific bundle_id from attempts.
            Scaling uniformly affects every member and support relation. Keep
            realistic furniture sizes. Use revise_cached_bundle to adjust an
            accepted group in response to critique, or remove_cached_bundle to
            remove it. Do not modify individual members independently.
            """
            return json.dumps(
                self.place_cached_bundle(
                    category,
                    x,
                    y,
                    yaw_deg,
                    style_hint,
                    max_attempts,
                    scale_factor,
                    bundle_id,
                )
            )

        return place_cached_bundle
