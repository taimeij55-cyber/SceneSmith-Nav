"""Native wall/manipuland hooks and priority placement of surface landmarks."""

import json

from copy import deepcopy

import numpy as np

from shapely.geometry import MultiPoint

from .stage2_constraints import (
    Stage2Constraints,
    bbox_projection,
    violates_corridor_keepout,
    violates_landmark_proximity,
)


class FinalNavigationConstraints(Stage2Constraints):
    def __init__(self, plan, house_layout, scene, manifest):
        super().__init__(plan, house_layout, scene)
        self.manifest = manifest
        self.locked = {
            oid: deepcopy(data)
            for oid, data in scene.to_state_dict()["objects"].items()
            if data["metadata"].get("nav_locked")
            or data["metadata"].get("combo_locked")
        }

    def check_object(self, obj, pose=None, bbox=None):
        from scenesmith.agent_utils.room import ObjectType

        if obj.object_type == ObjectType.FURNITURE:
            return super().check_object(obj, pose, bbox)
        if obj.object_type in {ObjectType.WALL, ObjectType.FLOOR}:
            return
        bounds = (obj.bbox_min, obj.bbox_max) if bbox is None else bbox
        world = self.world_pose(obj, pose)
        if violates_corridor_keepout(bounds, world, self.plan):
            raise ValueError("Navigation corridor rejects object: " + obj.name)
        footprint = bbox_projection(bounds, world)
        if (
            not obj.metadata.get("nav_locked")
            and str(obj.object_id) not in self.locked
            and violates_landmark_proximity(
                obj, footprint, self.scene.room_id, self.plan
            )
        ):
            raise ValueError(
                f"Navigation landmark proximity (blacklist) rejects background asset '{obj.name}' within 1.50m of a locked landmark"
            )

    def check_restore(self, state):
        # HSM legitimately enriches support_surfaces on locked furniture. Placement,
        # identity, geometry, dimensions and lock metadata must remain unchanged.
        for oid, snapshot in self.locked.items():
            restored = state["objects"].get(oid)
            if restored is None:
                raise ValueError(
                    "Checkpoint removes a locked navigation object: " + oid
                )
            # Drake's matrix/quaternion round trip introduces floating-point
            # noise. q and -q also describe exactly the same rotation.
            before = snapshot["transform"]
            after = restored["transform"]
            same_position = np.allclose(
                before["translation"], after["translation"], rtol=0, atol=1e-9
            )
            q_before = np.asarray(before["rotation_wxyz"])
            q_after = np.asarray(after["rotation_wxyz"])
            same_rotation = any(
                np.allclose(q_before, sign * q_after, rtol=0, atol=1e-10)
                for sign in (1, -1)
            )
            if not (same_position and same_rotation):
                raise ValueError(
                    "Checkpoint changes a locked navigation object: " + oid
                )
            for key in (
                "bbox_min",
                "bbox_max",
                "scale_factor",
                "geometry_path",
                "sdf_path",
                "immutable",
                "metadata",
            ):
                if restored[key] != snapshot[key]:
                    raise ValueError(
                        "Checkpoint changes a locked navigation object: " + oid
                    )


def prepare_navigation(scene, plan, house_layout, manifest):
    scene.nav_constraints = FinalNavigationConstraints(
        plan, house_layout, scene, manifest
    )
    # The saved Stage 2 prompt may use the old world-coordinate format. Replace
    # that constraint block instead of stacking inconsistent coordinate systems.
    from .stage2_constraints import build_stage2_nav_prompt_block

    scene.text_description = scene.text_description.split(
        "\nNavigation constraints", 1
    )[0]
    scene.text_description += "\n" + build_stage2_nav_prompt_block(
        plan,
        scene.room_id,
        manifest.model_dump(),
        room_polygon=scene.nav_constraints.room,
        room_origin=scene.nav_constraints.origin,
    )
    kits = sorted(
        {
            obj.metadata["combo_instance_id"]
            for obj in scene.objects.values()
            if obj.metadata.get("combo_populated")
        }
    )
    if kits:
        scene.text_description += (
            "\nCached kits are already fully furnished and locked: "
            + ", ".join(kits)
            + ". Do not move, delete, rescale, duplicate, or add small objects to their members."
        )


def preplace_surface_landmarks(agent, scene, plan, manifest):
    from omegaconf import OmegaConf

    from scenesmith.agent_utils.asset_manager import AssetGenerationRequest
    from scenesmith.agent_utils.room import (
        ObjectType,
        extract_and_propagate_support_surfaces,
    )
    from scenesmith.agent_utils.support_surface_extraction import (
        SupportSurfaceExtractionConfig,
    )
    from scenesmith.manipuland_agents.tools.manipuland_tools import ManipulandTools

    context = scene.nav_constraints
    for record in manifest.placed_landmarks:
        if record.room_id != scene.room_id or record.placement_level != "surface":
            continue
        anchor = next(lm for lm in plan.landmark_anchors if lm.id == record.landmark_id)
        support = scene.get_object(record.support_object_id)
        surfaces = extract_and_propagate_support_surfaces(
            scene,
            support,
            SupportSurfaceExtractionConfig.from_config(
                agent.cfg.support_surface_extraction
            ),
        )
        surface = max(surfaces, key=lambda s: (s.transform.translation()[2], s.area))
        # Use the native surface hull, not the furniture AABB, for the placement point.
        center = np.array(
            MultiPoint(surface.mesh.vertices[:, :2]).convex_hull.centroid.coords[0]
        )
        dimensions = agent.asset_manager.vlm_service.create_completion(
            model=agent.asset_manager.cfg.openai.model,
            messages=[
                {
                    "role": "system",
                    "content": 'Return JSON {"dimensions":[width,depth,height]} in meters. Estimate realistic dimensions for the requested small object fitting on the supplied support surface. Do not change the requested object.',
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "asset_query": anchor.asset_query,
                            "support_bounds": [
                                surface.bounding_box_min.tolist(),
                                surface.bounding_box_max.tolist(),
                            ],
                        }
                    ),
                },
            ],
            reasoning_effort="low",
            verbosity="low",
            response_format={"type": "json_object"},
        )
        result = agent.asset_manager.generate_assets(
            AssetGenerationRequest(
                object_descriptions=[anchor.asset_query],
                short_names=[anchor.asset_query],
                object_type=ObjectType.MANIPULAND,
                desired_dimensions=[json.loads(dimensions)["dimensions"]],
            )
        )  # Deliberately exempt priority landmark retrieval from the blacklist.
        asset = result.successful_assets[0]
        asset.metadata.update(
            nav_locked=True, nav_kind="landmark", nav_landmark_id=anchor.id
        )
        tools = ManipulandTools(
            scene,
            agent.asset_manager,
            agent.cfg,
            support.object_id,
            {str(surface.surface_id): surface},
        )
        tools.active_noise_profile = OmegaConf.create(
            {"position_xy_std_meters": 0.0, "rotation_yaw_std_degrees": 0.0}
        )
        support_yaw = np.degrees(
            np.arctan2(
                surface.transform.rotation().matrix()[1, 0],
                surface.transform.rotation().matrix()[0, 0],
            )
        )
        placed = json.loads(
            tools._place_manipuland_on_surface_impl(
                asset_id=str(asset.object_id),
                surface_id=str(surface.surface_id),
                position_x=float(center[0]),
                position_z=float(center[1]),
                rotation_degrees=anchor.yaw_deg - support_yaw,
            )
        )
        if not placed["success"]:
            raise RuntimeError(placed["message"])
        obj = scene.get_object(placed["object_id"])
        obj.immutable = True
        context.locked[str(obj.object_id)] = deepcopy(
            scene.to_state_dict()["objects"][str(obj.object_id)]
        )
        record.object_id = str(obj.object_id)
        world = context.world_pose(obj)
        record.position_xy = tuple(world[:2, 3])
        record.yaw_deg = float(np.degrees(np.arctan2(world[1, 0], world[0, 0])))
        manifest.locked_object_ids.append(record.object_id)
    ids = [
        str(obj.object_id)
        for obj in scene.objects.values()
        if obj.metadata.get("nav_locked")
    ]
    blacklist = ", ".join(plan.distractor_blacklist)
    proximity_note = (
        f"; avoid placing [{blacklist}] within 1.50m of same-room locked landmarks"
        if blacklist
        else "; avoid duplicating landmark-type items within 1.50m of same-room locked landmarks"
    )
    scene.text_description += (
        "\nLocked navigation landmarks (never move/delete/rescale/duplicate): "
        + ", ".join(ids)
        + proximity_note
    )
