"""Score identity follows schema fields, independently of LLM display labels."""

from dataclasses import fields

import pytest

from scenesmith.agent_utils.scoring import (
    CategoryScore,
    CeilingCritiqueWithScores,
    FloorPlanCritiqueWithScores,
    FurnitureCritiqueWithScores,
    ManipulandCritiqueWithScores,
    WallCritiqueWithScores,
    compute_score_deltas,
    format_score_deltas_for_planner,
    scores_to_dict,
)


@pytest.mark.parametrize(
    "score_type",
    [
        FloorPlanCritiqueWithScores,
        FurnitureCritiqueWithScores,
        ManipulandCritiqueWithScores,
        WallCritiqueWithScores,
        CeilingCritiqueWithScores,
    ],
)
def test_category_fields_survive_changed_display_names(score_type):
    names = [field.name for field in fields(score_type) if field.name != "critique"]
    previous = score_type(
        critique="before", **{name: CategoryScore(name, 7, "before") for name in names}
    )
    current = score_type(
        critique="after",
        **{
            name: CategoryScore(name.replace("_", " ").title(), 8, "after")
            for name in names
        },
    )
    # Also allow translated/duplicate display labels; fields still identify scores.
    getattr(current, names[-1]).name = "真实感"
    assert compute_score_deltas(current, previous) == dict.fromkeys(names, 1)
    assert "7→8 (+1)" in format_score_deltas_for_planner(current, previous)
    assert "**Total: +" in format_score_deltas_for_planner(current, previous, "compact")
    saved = scores_to_dict(current)
    assert set(saved) == set(names) | {"summary"}
    assert saved[names[0]]["grade"] == 8
