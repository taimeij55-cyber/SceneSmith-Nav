"""Natural-language navigation instructions -> validated Stage 0 blueprints."""

import argparse
import json
import math
import os
import re
import time

from pathlib import Path

from openai import OpenAI
from pydantic import ValidationError

from scenesmith.utils.local_credentials import load_deepseek_credentials

from .schema import (
    NavBlueprint,
    ObstacleLevel,
    PlannerPlan,
    RobotProfile,
    _blocker_conflict_ids,
    _validate_path_intersections,
)

SAMPLE_INSTRUCTIONS = (
    "直走，右转，在花盆前面停",
    "从玄关直走穿过门进入客厅，左转直走，在落地灯前面停下",
    "沿着走廊直走经过书架，右转穿过门进入卧室，再左转停在床头柜旁边",
    "直走，180度掉头走回一段后右转，在椅子前面停",
)


def _extract_json(content):
    content = content.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*([\s\S]*?)\s*```", content, re.IGNORECASE)
    return json.loads(fenced.group(1) if fenced else content)


class NavigationPlanner:
    def __init__(
        self,
        robot_profile=None,
        model=None,
        max_retries=2,
        *,
        client=None,
        obstacle_level: ObstacleLevel = "none",
    ):
        self.robot_profile = robot_profile or RobotProfile()
        load_deepseek_credentials()
        self.model = model or os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")
        if max_retries < 0:
            raise ValueError("max_retries must be nonnegative")
        if obstacle_level not in {"none", "low", "high"}:
            raise ValueError(f"Unsupported obstacle_level: {obstacle_level}")
        self.max_retries = max_retries
        self.obstacle_level: ObstacleLevel = obstacle_level
        if client is None:
            key = os.environ.get("DEEPSEEK_API_KEY")
            if not key:
                raise ValueError(
                    "DeepSeek credentials missing; run scripts/save_deepseek_key.py first"
                )
            client = OpenAI(
                api_key=key,
                base_url=os.environ.get(
                    "DEEPSEEK_BASE_URL", "https://api.deepseek.com"
                ),
                timeout=120.0,
                max_retries=0,  # This module's retry budget applies to invalid plans only.
            )
        self.client = client

    def _obstacle_prompt_block(self) -> str:
        if self.obstacle_level == "none":
            return (
                "Path obstacle complexity: NONE. Leave detour_obstacles as []. "
                "Do NOT set segment detour_id. Plan direct, unobstructed straight segments."
            )
        if self.obstacle_level == "low":
            return (
                "Path obstacle complexity: LOW (1 mid-route furniture detour). "
                "Keep the exact rooms and final destination implied by the user instruction, and keep the "
                "overall layout compact for a normal residential home. "
                "Set one main straight segment to length_m in 2.6-3.2m (keep other segments compact, e.g. 1.0-2.0m) "
                "and add EXACTLY 1 entry in detour_obstacles on that straight segment using pattern='jog' "
                "(or 'chicane' if length_m >= 3.5m; if the segment is strictly between two doorways, "
                "you MUST use pattern='chicane' with length_m >= 3.5m). Set side='left' or 'right' "
                "and provide a realistic floor-standing furniture asset_hint (e.g. 'ottoman', "
                "'coffee table', 'side table', 'bench', or 'potted plant') NOT in distractor_blacklist. "
                "Python will expand the detour turns automatically, so keep segments as clean base lines "
                "and leave segment detour_id null. Still set end_blocking='wall_or_furniture_ahead' on straight "
                "segments before base turns (when non-conflicting). In layout_prompt_en, describe an ordinary, "
                "comfortably sized room with enough width for a natural furniture detour (not oversized)."
            )
        return (
            "Path obstacle complexity: HIGH (3-4 route and corner obstacles). "
            "Keep the exact rooms and final destination implied by the user instruction, and keep total room "
            "dimensions realistic for an ordinary residential home (avoid unnecessary extra straight length). "
            "Spread 3-4 entries in detour_obstacles across different rooms/segments (prefer at most 1 detour "
            "per straight segment when multiple straight segments exist): use 2-3 straight-segment detours "
            "(keep 'jog' segments compact around 2.6-3.2m, or 'chicane' around 3.5-3.8m; "
            "alternate side='left' and 'right' for slalom maneuvering; any detour strictly between two "
            "doorways MUST use 'chicane') plus 1-2 zero-extra-length inner-corner obstacles (pattern='corner' anchored to "
            "turn_left or turn_right segments in spacious rooms; when adding a corner obstacle, place any "
            "detour on the preceding straight on the opposite side of the turn so the inner corner stays roomy). Provide varied room-appropriate "
            "floor-standing asset_hint values NOT in distractor_blacklist. Python will expand detour turns "
            "automatically, so keep segments as clean base lines and leave segment detour_id null. "
            "Still set end_blocking='wall_or_furniture_ahead' on straight segments before base turns (when non-conflicting). "
            "In layout_prompt_en, describe ordinary residential rooms comfortably wide enough for circulation around furniture (not warehouse-sized)."
        )

    def _system_prompt(self):
        profile = self.robot_profile
        return f"""You are Stage 0 Navigation Planner for SceneSmith indoor scene construction.
Accept Chinese or English navigation instructions. Return exactly one JSON object matching
PlannerPlan below. Do not output instruction, obstacle_level, or robot_profile: Python injects them.
Use English standard room_type names (e.g. hallway, living room, bedroom), styles,
asset_query, support_asset_query, distractor_blacklist and layout_prompt_en.
For room styles and layout_prompt_en, follow any style requested by the user; if the user
does not specify a style, use ordinary lived-in residential styling (e.g. 'contemporary
residential' or 'warm lived-in home') and describe a normal, natural, lived-in home.
Do NOT default to 'minimalist', 'sparse', 'no clutter', 'empty', or 'open clear floor area'.
Use Chinese name_zh. Asset queries are concise searchable phrases such as 'floor lamp',
'bookcase', 'potted plant', 'bedside table', 'coffee table'.

Plan a pure 3D scene blueprint, with no camera, rendering, distractor objects, trajectory
sampling, world coordinates, or unused downstream prompt templates. The blacklist only
contains ONLY visually confusable synonyms of target landmarks at the SAME placement level.
Do not blacklist different levels or clearly different broad categories. For a floor lamp,
use 'standing lamp' or 'floor lamp', not 'ceiling lamp', 'wall lamp' or 'sofa'. For a chair,
do not blacklist sofas or every seating category. Python will add all landmark asset_query
strings to the final blacklist; the model should supply narrowly related TARGET synonyms.
Do NOT include synonyms for waypoint_cue landmarks. For example, when 'bookcase' is only
a waypoint and 'bedside table' is the target, output only bedside-table synonyms such as
'nightstand' and 'night table'; do not output 'bookshelf' or 'shelf unit'. Python will
add the exact 'bookcase' query separately, without adding its synonyms.
Use sensible inferred lengths if the instruction omits distances, preserving its actions,
landmarks and room transitions. Room IDs, transition IDs and landmark IDs must be unique.
Segments are ordered, seg_id starts at 0; begin in rooms[0]. Never begin/end with a doorway.
A cross_doorway segment's room_id is the DESTINATION room. Previous room and destination
must match either direction of the referenced transition. Otherwise room_id cannot change.
Straight segments have length >=0.8m and zero turn; cross_doorway segments should have
length >= {max(0.6, 2 * profile.safe_distance + 0.2):g}m (schema minimum 0.6m, so adjacent
segments clear doorway walls) and zero turn. Turns have zero length: left +45..+135, right -135..-45 degrees.
Prefer turn_around (+180 or -180 degrees) for U-turns. At most TWO consecutive turn segments;
normalize their combined angle to [-180,180]; its absolute value must be >=45 degrees.
Normally mark the straight preceding a turn (or preceding a consecutive pair of turns)
end_blocking='wall_or_furniture_ahead', but the following exceptions take priority:
- The segment immediately BEFORE cross_doorway MUST have end_blocking='none'.
- On a 180-degree retrace, if a straight ends before passing the original start, its
  end_blocking MUST be 'none': a wall there would block the outbound route. More generally,
  probe 0.45..1.00m forward from a proposed blocker; it must not intersect or come within
  0.25m of ANY other translation in the plan, including outbound or future path segments.
- A target to the left or right (e.g. stopping BESIDE a bedside table) MUST use
  relation='left_of_seg'/'right_of_seg' and end_blocking='none' or a non-conflicting
  'wall_or_furniture_ahead', NEVER 'landmark_ahead'.
- Use 'landmark_ahead' only with a landmark anchored to that segment with relation='ahead_of_end'.
  The final straight stopping IN FRONT OF a target should use 'landmark_ahead'.
If a turn follows cross_doorway, include a straight segment in the destination room
before turning, so any blocker is in that room and not across the doorway.
All landmarks anchor only to straight segments in the SAME room. Include at least one target.
Large standalone furniture/landmarks use placement_level='floor'. Explicit tabletop small
objects use 'surface' and require a normal-height load-bearing support_asset_query such as
'coffee table' or 'side cabinet', never the top of a tall bookcase.
Landmark distances must be 0.4..2.0m. A target may be left/right of a segment when stopping beside it.
Cross-room instructions MUST produce multiple rooms. layout_prompt_en serves ONLY Stage 1
ROOM ARCHITECTURE: describe a normal, natural, lived-in residential layout with room types,
overall style (matching user style or ordinary residential style without minimalist/sparse/empty
bias), approximate spatial shapes (such as an L-shaped hallway or a comfortable living room),
room connectivity order and wide OPEN DOORWAYS WITHOUT DOOR LEAVES, width >= {profile.min_door_width:g}m.
Set transition.width_m accordingly. Do NOT invent absolute north/south/east/west directions.
Do NOT place, restrict, or specify concrete furniture lists, decor inventories, landmarks,
supports or blockers in layout_prompt_en; their placements will be injected by later stages,
and Stage 1 will autonomously author each room's furnishing description. Keep navigation
asset details in the structured fields only.
Robot center safety half-width is {profile.safe_distance:g}m, collision radius {profile.agent_radius:g}m;
body height {profile.robot_height:g}m, obstacle slice z_min={profile.z_min:g}m. These are fixed
parameters, not fields to repeat in your JSON. Do not plan non-collinear path crossings or
T-shaped self-touches between non-adjacent translations. Collinear U-turn retracing is allowed.
{self._obstacle_prompt_block()}

The ONLY output JSON schema is PlannerPlan:
{json.dumps(PlannerPlan.model_json_schema(), ensure_ascii=False)}"""

    def plan(self, instruction: str) -> NavBlueprint:
        if not instruction.strip():
            raise ValueError("instruction must not be blank")
        messages = [
            {"role": "system", "content": self._system_prompt()},
            {"role": "user", "content": instruction},
        ]
        for attempt in range(self.max_retries + 1):
            response = self.client.chat.completions.create(
                model=self.model,
                messages=messages,
                response_format={"type": "json_object"},
            )
            content = response.choices[0].message.content or ""
            try:
                plan = PlannerPlan.model_validate(_extract_json(content))
                self._fill_missing_turn_blockers(plan)
                self._validate_navigation_cues(plan)
                plan = self._expand_detour_obstacles(plan, self.obstacle_level)
                self._validate_navigation_cues(plan)
                return NavBlueprint.model_validate(
                    {
                        **plan.model_dump(),
                        "instruction": instruction,
                        "robot_profile": self.robot_profile.model_dump(),
                        "obstacle_level": self.obstacle_level,
                    }
                )
            except (ValidationError, ValueError) as error:
                if attempt == self.max_retries:
                    raise
                if isinstance(error, ValidationError):
                    details = error.json(include_url=False, include_input=False)
                else:
                    details = str(error)
                messages.extend(
                    [
                        {"role": "assistant", "content": content},
                        {
                            "role": "user",
                            "content": (
                                "Your plan failed validation. Correct these specific errors and return "
                                f"the complete PlannerPlan JSON only:\n{details}"
                            ),
                        },
                    ]
                )
        raise AssertionError("Unreachable retry loop")

    @staticmethod
    def _expand_detour_obstacles(
        plan: PlannerPlan, obstacle_level: ObstacleLevel
    ) -> PlannerPlan:
        """Deterministically expand straight-segment detour slots into valid subsegments."""
        detours = list(plan.detour_obstacles)
        if obstacle_level == "none":
            if detours:
                raise ValueError(
                    "obstacle_level='none' requires detour_obstacles to be empty"
                )
            return plan
        straight_detours = [d for d in detours if d.pattern in {"jog", "chicane"}]
        if obstacle_level == "low":
            if len(detours) != 1 or len(straight_detours) != 1:
                raise ValueError(
                    "obstacle_level='low' requires exactly 1 detour_obstacle with pattern 'jog' or 'chicane'"
                )
        elif obstacle_level == "high":
            if not (3 <= len(detours) <= 4) or len(straight_detours) < 2:
                raise ValueError(
                    "obstacle_level='high' requires 3 to 4 detour_obstacles with at least 2 on straight segments ('jog' or 'chicane')"
                )

        door_indices = [
            i for i, s in enumerate(plan.segments) if s.action == "cross_doorway"
        ]
        by_seg: dict[int, list] = {}
        for d in detours:
            by_seg.setdefault(d.anchor_seg_id, []).append(d)

        jog_diag = 1.40
        jog_advance = jog_diag * math.sqrt(0.5)
        jog_min = 2.60
        chicane_diag = 1.10
        chicane_bypass = 0.80
        chicane_advance = 2 * chicane_diag * 0.5 + chicane_bypass  # 1.90m at 60 deg
        chicane_min = 3.50

        for seg_id, items in by_seg.items():
            seg = plan.segments[seg_id]
            if seg.action in {"turn_left", "turn_right"}:
                if len(items) > 1:
                    raise ValueError(
                        f"Turn segment {seg_id} can host at most 1 corner obstacle"
                    )
                if (
                    seg_id == 0
                    or seg_id + 1 >= len(plan.segments)
                    or plan.segments[seg_id - 1].action != "straight"
                    or plan.segments[seg_id + 1].action != "straight"
                    or plan.segments[seg_id - 1].room_id != seg.room_id
                    or plan.segments[seg_id + 1].room_id != seg.room_id
                ):
                    raise ValueError(
                        f"Corner obstacle on turn segment {seg_id} requires adjacent straight segments in the same room"
                    )
                continue
            if len(items) > 2:
                raise ValueError(
                    f"Straight segment {seg_id} can host at most 2 detour obstacles"
                )
            min_needed = sum(
                jog_min if d.pattern == "jog" else chicane_min for d in items
            )
            if seg.length_m + 1e-9 < min_needed:
                raise ValueError(
                    f"Straight segment {seg_id} has length_m={seg.length_m:g}m, "
                    f"but its detour_obstacles require at least {min_needed:g}m"
                )
            between_doors = (
                len(door_indices) >= 2 and door_indices[0] < seg_id < door_indices[-1]
            )
            if between_doors and any(d.pattern == "jog" for d in items):
                raise ValueError(
                    f"Straight segment {seg_id} lies between two doorways and cannot use 'jog'; "
                    "use pattern='chicane' with length_m >= 3.5m instead"
                )

        new_segments: list[dict] = []
        seg_span_map: dict[int, tuple[int, int]] = {}
        detour_anchor_map: dict[str, int] = {}

        for old_seg in plan.segments:
            items = [
                d
                for d in by_seg.get(old_seg.seg_id, [])
                if d.pattern in {"jog", "chicane"}
            ]
            if not items:
                new_id = len(new_segments)
                seg_dict = old_seg.model_dump()
                seg_dict["seg_id"] = new_id
                new_segments.append(seg_dict)
                seg_span_map[old_seg.seg_id] = (new_id, new_id)
                for d in by_seg.get(old_seg.seg_id, []):
                    detour_anchor_map[d.id] = new_id
                continue

            mins = [jog_min if d.pattern == "jog" else chicane_min for d in items]
            total_min = sum(mins)
            chunks = []
            used = 0.0
            for idx, m in enumerate(mins):
                if idx == len(mins) - 1:
                    chunks.append(round(old_seg.length_m - used, 6))
                else:
                    chunk = round(old_seg.length_m * m / total_min, 3)
                    chunk = max(m, min(chunk, old_seg.length_m - sum(mins[idx + 1 :])))
                    chunks.append(chunk)
                    used += chunk

            first_new_id = len(new_segments)
            for idx, (detour, chunk_len) in enumerate(zip(items, chunks)):
                is_last_chunk = idx == len(items) - 1
                end_block = old_seg.end_blocking if is_last_chunk else "none"
                sign = 1.0 if detour.side == "left" else -1.0
                if detour.pattern == "jog":
                    rem = chunk_len - jog_advance
                    l1 = round(max(0.80, rem / 2), 4)
                    l3 = round(rem - l1, 4)
                    if l3 < 0.80:
                        l1 = 0.80
                        l3 = round(rem - l1, 4)
                    ang = 45.0 * sign
                    t_out = "turn_left" if ang > 0 else "turn_right"
                    t_in = "turn_right" if ang > 0 else "turn_left"
                    anchor_id = len(new_segments)
                    detour_anchor_map[detour.id] = anchor_id
                    pieces = [
                        dict(
                            action="straight",
                            length_m=l1,
                            turn_angle_deg=0.0,
                            end_blocking="none",
                            detour_id=None,
                        ),
                        dict(
                            action=t_out,
                            length_m=0.0,
                            turn_angle_deg=ang,
                            end_blocking="none",
                            detour_id=detour.id,
                        ),
                        dict(
                            action="straight",
                            length_m=jog_diag,
                            turn_angle_deg=0.0,
                            end_blocking="none",
                            detour_id=detour.id,
                        ),
                        dict(
                            action=t_in,
                            length_m=0.0,
                            turn_angle_deg=-ang,
                            end_blocking="none",
                            detour_id=detour.id,
                        ),
                        dict(
                            action="straight",
                            length_m=l3,
                            turn_angle_deg=0.0,
                            end_blocking=end_block,
                            detour_id=None,
                        ),
                    ]
                else:
                    rem = chunk_len - chicane_advance
                    l1 = round(max(0.80, rem / 2), 4)
                    l3 = round(rem - l1, 4)
                    if l3 < 0.80:
                        l1 = 0.80
                        l3 = round(rem - l1, 4)
                    ang = 60.0 * sign
                    t_out = "turn_left" if ang > 0 else "turn_right"
                    t_in = "turn_right" if ang > 0 else "turn_left"
                    anchor_id = len(new_segments)
                    detour_anchor_map[detour.id] = anchor_id
                    pieces = [
                        dict(
                            action="straight",
                            length_m=l1,
                            turn_angle_deg=0.0,
                            end_blocking="none",
                            detour_id=None,
                        ),
                        dict(
                            action=t_out,
                            length_m=0.0,
                            turn_angle_deg=ang,
                            end_blocking="none",
                            detour_id=detour.id,
                        ),
                        dict(
                            action="straight",
                            length_m=chicane_diag,
                            turn_angle_deg=0.0,
                            end_blocking="none",
                            detour_id=detour.id,
                        ),
                        dict(
                            action=t_in,
                            length_m=0.0,
                            turn_angle_deg=-ang,
                            end_blocking="none",
                            detour_id=detour.id,
                        ),
                        dict(
                            action="straight",
                            length_m=chicane_bypass,
                            turn_angle_deg=0.0,
                            end_blocking="none",
                            detour_id=detour.id,
                        ),
                        dict(
                            action=t_in,
                            length_m=0.0,
                            turn_angle_deg=-ang,
                            end_blocking="none",
                            detour_id=detour.id,
                        ),
                        dict(
                            action="straight",
                            length_m=chicane_diag,
                            turn_angle_deg=0.0,
                            end_blocking="none",
                            detour_id=detour.id,
                        ),
                        dict(
                            action=t_out,
                            length_m=0.0,
                            turn_angle_deg=ang,
                            end_blocking="none",
                            detour_id=detour.id,
                        ),
                        dict(
                            action="straight",
                            length_m=l3,
                            turn_angle_deg=0.0,
                            end_blocking=end_block,
                            detour_id=None,
                        ),
                    ]
                for p in pieces:
                    new_segments.append(
                        {
                            "seg_id": len(new_segments),
                            "room_id": old_seg.room_id,
                            "transition_id": None,
                            **p,
                        }
                    )
            seg_span_map[old_seg.seg_id] = (first_new_id, len(new_segments) - 1)

        new_landmarks = []
        for lm in plan.landmarks:
            d = lm.model_dump()
            first_id, last_id = seg_span_map[lm.anchor_seg_id]
            if lm.relation == "ahead_of_end" or lm.role == "target":
                d["anchor_seg_id"] = last_id
            else:
                d["anchor_seg_id"] = first_id
            new_landmarks.append(d)

        new_detours = []
        for dt in plan.detour_obstacles:
            d = dt.model_dump()
            d["anchor_seg_id"] = detour_anchor_map[dt.id]
            new_detours.append(d)

        return PlannerPlan.model_validate(
            {
                **plan.model_dump(),
                "segments": new_segments,
                "landmarks": new_landmarks,
                "detour_obstacles": new_detours,
            }
        )

    @staticmethod
    def _fill_missing_turn_blockers(plan: PlannerPlan) -> None:
        """Auto-fill deterministic wall_or_furniture_ahead before non-conflicting base turns."""
        translations, poses = _validate_path_intersections(plan.segments)
        conflicts = _blocker_conflict_ids(translations, poses)
        for index, segment in enumerate(plan.segments):
            if segment.action not in {"turn_left", "turn_right", "turn_around"}:
                continue
            previous = index - 1
            while previous >= 0 and plan.segments[previous].action in {
                "turn_left",
                "turn_right",
                "turn_around",
            }:
                previous -= 1
            if previous < 0 or plan.segments[previous].action != "straight":
                continue
            if (
                segment.detour_id is not None
                or plan.segments[previous].detour_id is not None
                or previous in conflicts
            ):
                continue
            if plan.segments[previous].end_blocking == "none":
                plan.segments[previous].end_blocking = "wall_or_furniture_ahead"

    @staticmethod
    def _validate_navigation_cues(plan):
        translations, poses = _validate_path_intersections(plan.segments)
        conflicts = _blocker_conflict_ids(translations, poses)
        for index, segment in enumerate(plan.segments):
            if segment.action in {"turn_left", "turn_right", "turn_around"}:
                previous = index - 1
                while previous >= 0 and plan.segments[previous].action in {
                    "turn_left",
                    "turn_right",
                    "turn_around",
                }:
                    previous -= 1
                if previous < 0 or plan.segments[previous].action != "straight":
                    raise ValueError(
                        f"Turn segment {index} needs a preceding straight segment; "
                        "after cross_doorway insert a straight in the destination room before turning"
                    )
                if (
                    segment.detour_id is not None
                    or plan.segments[previous].detour_id is not None
                ):
                    continue
                if previous in conflicts:
                    # The schema rejects a wall blocker here; do not re-require it.
                    continue
                if plan.segments[previous].end_blocking != "wall_or_furniture_ahead":
                    raise ValueError(
                        f"Before turn segment {index}, straight segment {previous} "
                        "must set end_blocking=wall_or_furniture_ahead"
                    )
        final_straight = next(
            s for s in reversed(plan.segments) if s.action == "straight"
        )
        side_target = any(
            item.role == "target"
            and item.anchor_seg_id == final_straight.seg_id
            and item.relation in {"left_of_seg", "right_of_seg"}
            for item in plan.landmarks
        )
        if not side_target and final_straight.end_blocking != "landmark_ahead":
            raise ValueError("The final straight must set end_blocking=landmark_ahead")

    def plan_and_save(self, instruction: str, output_path: str | Path) -> NavBlueprint:
        blueprint = self.plan(instruction)
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(blueprint.model_dump_json(indent=2) + "\n", encoding="utf-8")
        return blueprint


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prompt")
    parser.add_argument(
        "--out", type=Path, default=Path("outputs/nav_blueprints/blueprint.json")
    )
    parser.add_argument("--robot-height", type=float, default=0.60)
    parser.add_argument("--safe-distance", type=float, default=0.35)
    parser.add_argument("--min-door-width", type=float, default=0.90)
    parser.add_argument(
        "--obstacle-level", choices=("none", "low", "high"), default="none"
    )
    parser.add_argument("--model")
    parser.add_argument("--run-samples", action="store_true")
    args = parser.parse_args(argv)
    if args.run_samples and args.prompt is not None:
        parser.error("--run-samples and --prompt are mutually exclusive")
    if not args.run_samples and not args.prompt:
        parser.error("provide --prompt or --run-samples")
    planner = NavigationPlanner(
        robot_profile=RobotProfile(
            robot_height=args.robot_height,
            safe_distance=args.safe_distance,
            min_door_width=args.min_door_width,
        ),
        model=args.model,
        obstacle_level=args.obstacle_level,
    )
    instructions = SAMPLE_INSTRUCTIONS if args.run_samples else [args.prompt]
    summaries = []
    for index, instruction in enumerate(instructions, 1):
        path = (
            Path(f"outputs/nav_blueprints/sample_{index:02d}.json")
            if args.run_samples
            else args.out
        )
        start = time.perf_counter()
        blueprint = planner.plan_and_save(instruction, path)
        summary = {
            "path": str(path),
            "instruction": instruction,
            "model": planner.model,
            "elapsed_seconds": round(time.perf_counter() - start, 3),
            "rooms": [r.room_type for r in blueprint.rooms],
            "transitions": len(blueprint.transitions),
            "actions": [s.action for s in blueprint.segments],
            "landmarks": [l.asset_query for l in blueprint.landmarks],
        }
        summaries.append(summary)
        print(json.dumps(summary, ensure_ascii=False), flush=True)
        if args.run_samples:
            Path("outputs/nav_blueprints/run_summary.json").write_text(
                json.dumps(summaries, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )


if __name__ == "__main__":
    main()
