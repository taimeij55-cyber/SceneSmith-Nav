"""One bounded LLM planning call; coordinates are data, never executable code."""

import json
import os

from typing import Annotated

from openai import OpenAI
from pydantic import BaseModel, ConfigDict, Field
from shapely.geometry import LineString, box
from shapely.ops import unary_union

from scenesmith.utils.local_credentials import load_deepseek_credentials

Number = Annotated[float, Field(allow_inf_nan=False)]
Positive = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PathSpec(StrictModel):
    name: str
    points: list[tuple[Number, Number]] = Field(min_length=2, max_length=12)
    width: Positive = Field(ge=1, le=6)


class ObjectSpec(StrictModel):
    name: str
    asset_id: str  # Catalog ID (Poly Haven, Kenney, Quaternius) or procedural ID.
    position: tuple[Number, Number]
    yaw_degrees: Number
    height: Positive = Field(le=12)


class Plan(StrictModel):
    title: str
    size: tuple[Positive, Positive]
    paths: list[PathSpec] = Field(min_length=1, max_length=8)
    objects: list[ObjectSpec] = Field(max_length=80)
    notes: list[str]


PROCEDURAL = {
    "procedural:" + name for name in ("tree", "shrub", "hedge", "planter", "block")
}


def route_shape(plan):
    return unary_union(
        [
            LineString(path.points).buffer(path.width / 2, cap_style=2, join_style=2)
            for path in plan.paths
        ]
    )


def validate_plan(plan, catalog, settings):
    width, length = plan.size
    if max(plan.size) > settings["limits"]["max_extent_m"]:
        raise ValueError("Scene dimensions exceed configured max_extent_m")
    if len(plan.objects) > settings["limits"]["max_objects"]:
        raise ValueError("Object count exceeds configured limit")
    allowed = box(-width / 2, -length / 2, width / 2, length / 2)
    if not all(
        allowed.covers(LineString(p.points)) and LineString(p.points).length > 0.1
        for p in plan.paths
    ):
        raise ValueError(
            "Path centerlines must lie inside the site and have nonzero length"
        )
    routes = route_shape(plan).intersection(allowed)
    if routes.geom_type != "Polygon":
        raise ValueError("Paths must form one connected traversable surface")
    seen = set()
    for obj in plan.objects:
        if obj.name in seen:
            raise ValueError("Object names must be unique")
        seen.add(obj.name)
        if obj.asset_id not in catalog and obj.asset_id not in PROCEDURAL:
            raise ValueError(f"Unknown asset: {obj.asset_id}")
        if abs(obj.position[0]) > width / 2 or abs(obj.position[1]) > length / 2:
            raise ValueError(f"Object outside site: {obj.name}")
    ids = {o.asset_id for o in plan.objects if not o.asset_id.startswith("procedural:")}
    if len(ids) > settings["assets"]["max_unique_models"]:
        raise ValueError("Too many distinct downloaded models")
    return plan


def make_plan(prompt, catalog, settings, output):
    load_deepseek_credentials()
    key = os.environ.get("DEEPSEEK_API_KEY")
    if not key:
        raise ValueError(
            "No saved DeepSeek key. Run .venv/bin/python scripts/save_deepseek_key.py"
        )
    # Full model names are small metadata; the LLM selects IDs, never invents URLs.
    candidates = [
        {"id": k, "name": v.get("name", k)} for k, v in sorted(catalog.items())
    ]
    instructions = f"""You plan flat outdoor scenes. Return one JSON object matching this schema:
{json.dumps(Plan.model_json_schema())}
Units meters, Z up, +X east, +Y north; origin at site center.
Paths are connected polylines with width; keep object footprints away from paths and borders.
Use only asset IDs in the provided catalog, or these explicit procedural fallbacks: {sorted(PROCEDURAL)}.
Prefer real outdoor models. Trees may use procedural:tree to keep geometry small when allowed.
For simple towns prefer one coherent low-poly style: Kenney buildings, cars and street props,
or Quaternius buildings/props. Kenney IDs select a model from a cached official theme pack;
Quaternius IDs identify individual native Blender assets. Do not invent catalog IDs.
For gardens use small bench, pot, rock models; avoid multi-object collections, rock walls, giant trees.
Building and parked-car models are supported as static objects. Road modules are assets only;
the path system does not implement lanes, crosswalks, traffic regulations or road-network assembly.
Height is the desired total model height; preserve proportions. Example bench 0.9m, pot 0.6m.
No more than {settings['assets']['max_unique_models']} unique downloaded models and
{settings['limits']['max_objects']} instances. Site extent <= {settings['limits']['max_extent_m']}m.
This prototype supports only flat ground, paths, static models and simple procedural objects.
If requests cannot be represented (terrain, water, traffic, interiors), explain omissions in notes.
Disclose every procedural substitution in notes. No fake claims of navmesh, physics or VLN data.
Keep main routes about 2m wide; put repeated objects far enough apart to avoid intersections.
Honor counts, zones and directions in the user's prompt. Return JSON only.
"""
    with OpenAI(
        api_key=key,
        base_url=os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
        timeout=settings["llm"]["timeout_seconds"],
        max_retries=1,
    ) as client:
        response = client.responses.create(
            model=settings["llm"]["model"],
            reasoning={"effort": "low"},
            text={"format": {"type": "json_object"}},
            input=[
                {"role": "system", "content": instructions},
                {
                    "role": "user",
                    "content": json.dumps(
                        {"prompt": prompt, "catalog": candidates}, ensure_ascii=False
                    ),
                },
            ],
        )
    raw = response.output_text
    (output / "planner_response.txt").write_text(raw)
    # No critic/repair loop: retain raw output and fail clearly on an invalid plan.
    return validate_plan(Plan.model_validate_json(raw), catalog, settings)
