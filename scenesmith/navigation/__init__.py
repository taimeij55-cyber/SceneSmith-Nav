"""Independent Stage 0 navigation planning, without scene generation imports."""

from .schema import NavBlueprint, PlannerPlan, RobotProfile

__all__ = ["NavigationPlanner", "NavBlueprint", "PlannerPlan", "RobotProfile"]


def __getattr__(name):
    # Keep python -m scenesmith.navigation.planner free of runpy double-import warnings.
    if name == "NavigationPlanner":
        from .planner import NavigationPlanner

        return NavigationPlanner
    raise AttributeError(name)
