"""Independent Stage 0 -> native Layout Agent -> deterministic XY anchoring.

Run from the SceneSmith checkout with its .venv Python. Native Stage 2--5
agents/services are never constructed. Wall/floor materials use the native
AmbientCG retrieval service enabled by config_hssd_navigation.
"""

import argparse
import asyncio
import json
import logging
import os
import time

from collections import Counter
from pathlib import Path

from .corridor_anchor import (
    _integrate,
    anchor_blueprint_to_layout,
    extract_layout_2d,
    normalize_room_type,
    render_corridor_preview,
)
from .schema import NavBlueprint

PROJECT = Path(__file__).resolve().parents[2]


def build_layout_prompt(blueprint):
    """Constrain architecture to the blueprint while leaving room design native."""
    inventory = [
        {"id": room.id, "room_type": room.room_type} for room in blueprint.rooms
    ]
    return (
        blueprint.layout_prompt_en
        + f"\nRequired room inventory (exactly {len(inventory)} rooms): "
        + json.dumps(inventory, ensure_ascii=False)
        + "\nGenerate exactly these rooms, one per listed entry, with the listed room types. "
        "Do not add, omit, merge or split rooms. Repeated room types represent distinct rooms. "
        "Do not expand this into a complete apartment with additional rooms. "
        "Keep the requested connectivity; design each room's dimensions and furnishing description naturally."
    )


def validate_room_inventory(blueprint, layout):
    # Preserve the entrance-hall synonym accepted by the existing anchor mapper.
    def kind(value):
        name = normalize_room_type(value)
        return "hallway" if name == "entryway" else name

    expected = Counter(kind(room.room_type) for room in blueprint.rooms)
    actual = Counter(kind(room.room_type) for room in layout.rooms)
    if expected != actual:
        raise ValueError(
            "Room inventory mismatch: "
            f"expected exactly {len(blueprint.rooms)} rooms {dict(expected)}, "
            f"generated {len(layout.rooms)} rooms {dict(actual)}; "
            f"missing={dict(expected - actual)}, extra={dict(actual - expected)}. "
            "Generate only the required room inventory"
        )


def generate_layout(blueprint: NavBlueprint, prompt: str, output_dir: Path) -> Path:
    # bpy must precede Drake imports, matching main.py's native initialization.
    import bpy  # noqa: F401

    from hydra import compose, initialize_config_dir
    from omegaconf import OmegaConf

    from scenesmith.agent_utils.materials_retrieval_server import (
        MaterialsRetrievalServer,
    )
    from scenesmith.floor_plan_agents.stateful_floor_plan_agent import (
        StatefulFloorPlanAgent,
    )
    from scenesmith.utils.local_credentials import load_deepseek_credentials
    from scenesmith.utils.logging import ConsoleLogger, FileLoggingContext
    from scenesmith.utils.omegaconf import register_resolvers

    load_deepseek_credentials()
    os.environ["SCENESMITH_LLM_PROVIDER"] = "deepseek"
    if not OmegaConf.has_resolver("not"):
        register_resolvers()
    with initialize_config_dir(
        version_base=None, config_dir=str(PROJECT / "configurations")
    ):
        cfg = compose(config_name="config_hssd_navigation")
    cfg.floor_plan_agent.mode = "room" if len(blueprint.rooms) == 1 else "house"
    minimum = blueprint.robot_profile.min_door_width
    cfg.floor_plan_agent.doors.width_range = [minimum, max(1.9, minimum)]
    cfg.floor_plan_agent.doors.default_width = minimum
    output_dir.mkdir(parents=True, exist_ok=True)
    OmegaConf.save(
        cfg.floor_plan_agent, output_dir / "floor_plan_config.yaml", resolve=True
    )
    (output_dir / "layout_prompt.txt").write_text(prompt, encoding="utf-8")
    materials_server = None
    if cfg.floor_plan_agent.materials.use_retrieval_server:
        server_cfg = cfg.experiment.materials_retrieval_server
        materials_server = MaterialsRetrievalServer(
            host=server_cfg.host,
            port=0,
            preload_retriever=True,
            materials_config=server_cfg,
        )
        materials_server.start()
        materials_server.wait_until_ready(timeout_s=60.0)
        OmegaConf.update(
            cfg.floor_plan_agent,
            "materials.retrieval_host",
            materials_server.host,
            force_add=True,
        )
        OmegaConf.update(
            cfg.floor_plan_agent,
            "materials.retrieval_port",
            materials_server.port,
            force_add=True,
        )
        OmegaConf.save(
            cfg.floor_plan_agent, output_dir / "floor_plan_config.yaml", resolve=True
        )
    try:
        with FileLoggingContext(
            log_file_path=output_dir / "stage1.log", suppress_stdout=False
        ):
            agent = StatefulFloorPlanAgent(
                cfg=cfg.floor_plan_agent, logger=ConsoleLogger(output_dir=output_dir)
            )
            try:
                layout = asyncio.run(
                    agent.generate_house_layout(
                        prompt=prompt, output_dir=output_dir / "floor_plans"
                    )
                )
                path = output_dir / "house_layout.json"
                path.write_text(
                    json.dumps(layout.to_dict(scene_dir=output_dir), indent=2),
                    encoding="utf-8",
                )
                return path
            finally:
                agent.cleanup()
    finally:
        if materials_server is not None and materials_server.is_running():
            materials_server.stop()


def _room_size_hints(blueprint: NavBlueprint) -> str:
    """Estimate compact per-room clear dimensions from integrated path spans."""
    import math

    mapping = {r.id: r.id for r in blueprint.rooms}
    integrated = _integrate(
        blueprint, mapping, [s.length_m for s in blueprint.segments]
    )
    pad = blueprint.robot_profile.safe_distance + 0.15
    points_by_room: dict[str, list[tuple[float, float]]] = {
        r.id: [] for r in blueprint.rooms
    }
    for seg in integrated:
        pts = points_by_room.setdefault(seg.room_id, [])
        pts.append(seg.start_xy)
        pts.append(seg.end_xy)
    for lm in blueprint.landmarks:
        seg = integrated[lm.anchor_seg_id]
        rad = math.radians(seg.yaw_deg)
        n = (math.cos(rad), math.sin(rad))
        if lm.relation == "ahead_of_end":
            reserve = lm.dist_m + 0.45
            points_by_room[lm.room_id].append(
                (seg.end_xy[0] + n[0] * reserve, seg.end_xy[1] + n[1] * reserve)
            )
        else:
            side = 1.0 if lm.relation == "left_of_seg" else -1.0
            t = (-n[1] * side, n[0] * side)
            mid = (
                (seg.start_xy[0] + seg.end_xy[0]) / 2,
                (seg.start_xy[1] + seg.end_xy[1]) / 2,
            )
            reserve = lm.dist_m + 0.35
            points_by_room[lm.room_id].append(
                (mid[0] + t[0] * reserve, mid[1] + t[1] * reserve)
            )
    parts = []
    for room in blueprint.rooms:
        pts = points_by_room.get(room.id) or [(0.0, 0.0)]
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        span_x = (max(xs) - min(xs)) + 2 * pad
        span_y = (max(ys) - min(ys)) + 2 * pad
        longer = max(3.5, round(max(span_x, span_y), 1))
        shorter = max(3.0, round(min(span_x, span_y), 1))
        parts.append(f"{room.id} ({room.room_type}): ~{longer:.1f}m x {shorter:.1f}m")
    return " Minimum clear room extents (either orientation): " + "; ".join(parts) + "."


def run(blueprint: NavBlueprint, out_dir: Path):
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "blueprint.json").write_text(
        blueprint.model_dump_json(indent=2), encoding="utf-8"
    )
    base_prompt = build_layout_prompt(blueprint)
    prompt = base_prompt
    timings = []
    for attempt in range(2):
        start = time.monotonic()
        layout_path = generate_layout(
            blueprint, prompt, out_dir / f"layout_attempt_{attempt + 1}"
        )
        generated = time.monotonic()
        try:
            layout = extract_layout_2d(layout_path)
            validate_room_inventory(blueprint, layout)
            plan = anchor_blueprint_to_layout(blueprint, layout)
        except ValueError as exc:
            timings.append(
                {
                    "attempt": attempt + 1,
                    "layout_seconds": generated - start,
                    "anchor_seconds": time.monotonic() - generated,
                    "error": str(exc),
                }
            )
            (out_dir / "run_summary.json").write_text(json.dumps(timings, indent=2))
            if attempt == 1:
                raise
            # A concrete per-room architectural size request, without placing furniture.
            size_hint = _room_size_hints(blueprint)
            prompt = (
                base_prompt
                + "\nLayout correction: "
                + str(exc)
                + (
                    ". Keep the exact required room inventory."
                    if str(exc).startswith("Room inventory mismatch:")
                    else ". Provide larger clear rooms and correctly connected wide doorless openings."
                    + size_hint
                )
            )
            logging.warning("Retrying Layout once: %s", exc)
            continue
        render_corridor_preview(layout, plan, out_dir / "corridor_preview.png")
        (out_dir / "anchored_plan.json").write_text(
            plan.model_dump_json(indent=2), encoding="utf-8"
        )
        timings.append(
            {
                "attempt": attempt + 1,
                "layout_seconds": generated - start,
                "anchor_and_preview_seconds": time.monotonic() - generated,
                "layout_path": str(layout_path),
                "rooms": plan.room_id_map,
                "segments": len(plan.anchored_segments),
                "landmarks": len(plan.landmark_anchors),
                "path_length_m": sum(
                    s.effective_length_m for s in plan.anchored_segments
                ),
            }
        )
        (out_dir / "run_summary.json").write_text(json.dumps(timings, indent=2))
        print(json.dumps(timings[-1], indent=2))
        print(
            f"Saved {out_dir / 'anchored_plan.json'}\nSaved {out_dir / 'corridor_preview.png'}"
        )
        return plan


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--blueprint", type=Path)
    group.add_argument("--prompt")
    parser.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args()
    # Resolve user paths before changing cwd for native relative material paths.
    blueprint_path = args.blueprint.resolve() if args.blueprint else None
    out_dir = args.out_dir.resolve()
    os.chdir(PROJECT)
    os.environ.setdefault("MPLCONFIGDIR", str(PROJECT / "outputs/.matplotlib"))
    for key in ("NO_PROXY", "no_proxy"):
        os.environ[key] = os.environ.get(key, "") + ",127.0.0.1,localhost"
    if os.environ.get("SCENESMITH_PROXY_URL"):
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            os.environ[key] = os.environ["SCENESMITH_PROXY_URL"]
    logging.basicConfig(level=logging.INFO)
    if blueprint_path:
        blueprint = NavBlueprint.model_validate_json(blueprint_path.read_text())
    else:
        from .planner import NavigationPlanner

        blueprint = NavigationPlanner().plan(args.prompt)
    run(blueprint, out_dir)


if __name__ == "__main__":
    main()
