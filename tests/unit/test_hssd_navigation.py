"""Credential-free retrieval startup and server gating contracts."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from hydra import compose, initialize_config_dir
from omegaconf import open_dict

from scenesmith.agent_utils.asset_manager import AssetManager
from scenesmith.agent_utils.room import AgentType
from scenesmith.experiments.indoor_scene_generation import (
    IndoorSceneGenerationExperiment,
)
from scenesmith.floor_plan_agents.tools.materials_resolver import MaterialsResolver
from tests.unit.mock_utils import create_mock_logger


@pytest.fixture
def cfg():
    directory = Path(__file__).resolve().parents[2] / "configurations"
    with initialize_config_dir(config_dir=str(directory), version_base=None):
        return compose(config_name="config_hssd_navigation")


def test_navigation_requires_no_image_credentials(cfg, tmp_path, monkeypatch):
    for key in ("OPENAI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    with patch("scenesmith.agent_utils.asset_manager.create_image_generator") as images:
        manager = AssetManager(
            logger=create_mock_logger(tmp_path),
            vlm_service=MagicMock(),
            blender_server=MagicMock(),
            collision_client=MagicMock(),
            cfg=cfg.furniture_agent,
            agent_type=AgentType.FURNITURE,
        )
    images.assert_not_called()
    assert manager.image_generator is None
    assert manager.geometry_client is None
    assert manager.hssd_client is not None
    assert manager.articulated_client is None
    assert manager.materials_client is None


def test_retrieval_can_still_opt_into_texture_generation(cfg, tmp_path):
    cfg.furniture_agent.asset_manager.router.strategies.thin_covering.enabled = True
    cfg.furniture_agent.asset_manager.router.strategies.thin_covering.generator.enabled = (
        True
    )
    with patch("scenesmith.agent_utils.asset_manager.create_image_generator") as images:
        manager = AssetManager(
            logger=create_mock_logger(tmp_path),
            vlm_service=MagicMock(),
            blender_server=MagicMock(),
            collision_client=MagicMock(),
            cfg=cfg.furniture_agent,
            agent_type=AgentType.FURNITURE,
        )
    images.assert_called_once()
    assert manager.image_generator is images.return_value


@pytest.mark.parametrize(
    "consumer", [None, "floor_plan", "furniture", "wall", "ceiling", "manipuland"]
)
def test_material_server_only_starts_for_enabled_consumers(cfg, tmp_path, consumer):
    with open_dict(cfg.experiment):
        cfg.experiment.output_dir = str(tmp_path)
    # Start from all material consumers disabled so each parametrized case
    # isolates the exact consumer under test (None means no consumer enabled).
    cfg.floor_plan_agent.materials.use_retrieval_server = False
    for name in ("furniture_agent", "wall_agent", "ceiling_agent", "manipuland_agent"):
        cfg[name].asset_manager.router.strategies.thin_covering.enabled = False
    if consumer == "floor_plan":
        cfg.floor_plan_agent.materials.use_retrieval_server = True
    elif consumer:
        cfg[
            f"{consumer}_agent"
        ].asset_manager.router.strategies.thin_covering.enabled = True
    experiment = IndoorSceneGenerationExperiment(cfg)
    with patch(
        "scenesmith.experiments.indoor_scene_generation.MaterialsRetrievalServer"
    ) as server:
        experiment._start_materials_server()
        if consumer:
            server.assert_called_once()
            server.return_value.start.assert_called_once()
        else:
            server.assert_not_called()


def test_navigation_does_not_start_geometry_or_artvip(cfg, tmp_path):
    with open_dict(cfg.experiment):
        cfg.experiment.output_dir = str(tmp_path)
    experiment = IndoorSceneGenerationExperiment(cfg)
    with (
        patch(
            "scenesmith.experiments.indoor_scene_generation.GeometryGenerationServer"
        ) as geometry,
        patch(
            "scenesmith.experiments.indoor_scene_generation.ArticulatedRetrievalServer"
        ) as articulated,
    ):
        experiment._start_geometry_server()
        experiment._start_articulated_server()
    geometry.assert_not_called()
    articulated.assert_not_called()
    assert cfg.experiment.pipeline.stop_stage == "furniture"
    # General static objects still use the router's general acquisition strategy.
    assert cfg.furniture_agent.asset_manager.router.strategies.generated.enabled


def test_bundled_wall_floor_materials_are_complete():
    resolver = MaterialsResolver()
    for material in (
        resolver.get_default_wall_material(),
        resolver.get_default_floor_material(),
    ):
        assert material is not None
        assert set(material.get_all_textures()) >= {"color", "normal", "roughness"}


def test_floor_plan_designer_exposes_unique_tool_names(cfg):
    from types import SimpleNamespace

    from agents import function_tool

    from scenesmith.agent_utils.house import HouseLayout
    from scenesmith.floor_plan_agents.stateful_floor_plan_agent import (
        StatefulFloorPlanAgent,
    )

    @function_tool
    def render_ascii() -> str:
        """Render the shared floor-plan overview."""
        return "test"

    agent = StatefulFloorPlanAgent.__new__(StatefulFloorPlanAgent)
    cfg.floor_plan_agent.materials.use_retrieval_server = False
    agent.cfg = cfg.floor_plan_agent
    agent.mode = "room"
    agent.layout = HouseLayout()
    agent._get_vision_tools = lambda: SimpleNamespace(
        tools={"render_ascii": render_ascii}
    )
    tools = agent._create_designer_tools()
    names = [tool.name for tool in tools]
    assert len(names) == len(set(names))
    assert next(tool for tool in tools if tool.name == "render_ascii") is render_ascii
