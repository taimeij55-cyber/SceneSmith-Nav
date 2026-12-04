"""Real SDK validation/retry plus recovery of existing furniture snapshots."""

import json

from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from agents import Agent, ModelSettings, OpenAIResponsesModel, RunConfig
from agents.exceptions import ModelBehaviorError
from openai import AsyncOpenAI

from scenesmith.agent_utils.base_stateful_agent import BaseStatefulAgent
from scenesmith.experiments.indoor_scene_generation import (
    _copy_checkpoint_for_stage,
    _export_scene_blend_file,
)
from scenesmith.furniture_agents.stateful_furniture_agent import StatefulFurnitureAgent


@dataclass
class Review:
    critique: str
    grade: int


@pytest.mark.asyncio
@pytest.mark.parametrize("recover", [True, False])
@pytest.mark.parametrize(
    "invalid",
    [
        '{"response":{"critique":"clear","grade":9}',
        '{"response":{"critique":"clear"}}',
    ],
)
async def test_invalid_json_is_retried_and_never_accepted(recover, invalid):
    requests = []

    def handle(request):
        requests.append(json.loads(request.content))
        # Same failure as the live run: missing the outer closing brace.
        output = invalid
        if recover and len(requests) == 2:
            output = '{"response":{"critique":"clear","grade":9}}'
        return httpx.Response(
            200,
            json={
                "id": "resp_test",
                "object": "response",
                "created_at": 1,
                "model": "test",
                "status": "completed",
                "output": [
                    {
                        "id": "msg_test",
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [
                            {"type": "output_text", "text": output, "annotations": []}
                        ],
                    }
                ],
                "parallel_tool_calls": False,
                "tool_choice": "auto",
                "tools": [],
            },
        )

    async with AsyncOpenAI(
        api_key="fake-test-key",
        base_url="https://test.invalid",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
    ) as client:
        critic = Agent(
            name="critic",
            output_type=Review,
            model=OpenAIResponsesModel(model="test", openai_client=client),
            model_settings=ModelSettings(),
        )
        stub = SimpleNamespace(
            critic=critic,
            critic_session=None,
            cfg=SimpleNamespace(
                agents=SimpleNamespace(critic_agent=SimpleNamespace(max_turns=3))
            ),
            _create_run_config=lambda: RunConfig(tracing_disabled=True),
        )
        if recover:
            result = await BaseStatefulAgent._run_critic_with_retries(stub, "Review")
            assert result.final_output == Review("clear", 9)
            assert len(requests) == 2
        else:
            with pytest.raises(ModelBehaviorError):
                await BaseStatefulAgent._run_critic_with_retries(stub, "Review")
            assert len(requests) == 3
        assert "response wrapper" in str(requests[1]["input"])


@pytest.mark.asyncio
async def test_unrelated_failure_is_not_retried(monkeypatch):
    runner = AsyncMock(side_effect=RuntimeError("render failed"))
    monkeypatch.setattr("scenesmith.agent_utils.base_stateful_agent.Runner.run", runner)
    stub = SimpleNamespace(
        critic=None,
        critic_session=None,
        cfg=SimpleNamespace(
            agents=SimpleNamespace(critic_agent=SimpleNamespace(max_turns=3))
        ),
        _create_run_config=lambda: RunConfig(tracing_disabled=True),
    )
    with pytest.raises(RuntimeError, match="render failed"):
        await BaseStatefulAgent._run_critic_with_retries(stub, "Review")
    assert runner.await_count == 1


@pytest.mark.parametrize("pending", [True, False])
def test_resume_copies_assets_and_rebases_saved_layout(tmp_path, pending):
    source, target = tmp_path / "old", tmp_path / "new"
    for name in ("room_geometry", "floor_plans"):
        (source / name).mkdir(parents=True)
    (source / "house_layout.json").write_text("{}")
    room = source / "room_dining_room"
    assets = room / "generated_assets" / "furniture"
    assets.mkdir(parents=True)
    (assets / "chair.glb").write_bytes(b"test-mesh")
    states = [room / "scene_renders/furniture" / f"renders_{n:03d}" for n in (3, 10)]
    if pending:
        states.append(room / "scene_states/furniture_pending_review")
    for n, state in enumerate(states):
        state.mkdir(parents=True)
        (state / "scene_state.json").write_text(
            json.dumps(
                {
                    "marker": n,
                    "geometry_path": str(assets / "chair.glb"),
                }
            )
        )
    _copy_checkpoint_for_stage(source, target, "furniture", furniture_review_only=True)
    recovered = (
        target
        / "room_dining_room/scene_states/furniture_pending_review/scene_state.json"
    )
    data = json.loads(recovered.read_text())
    assert data["marker"] == len(states) - 1
    assert data["geometry_path"].startswith(str(target))
    assert (target / "room_dining_room/generated_assets/furniture/chair.glb").exists()
    assert states[-1].exists()


@pytest.mark.asyncio
async def test_review_failure_keeps_layout_and_does_not_finalize():
    agent = StatefulFurnitureAgent.__new__(StatefulFurnitureAgent)
    agent.logger = MagicMock()
    agent._create_critic_tools = MagicMock(return_value=[])
    agent._create_critic_agent = MagicMock()
    agent._request_critique_impl = AsyncMock(side_effect=ModelBehaviorError("bad JSON"))
    agent._finalize_scene_and_scores = AsyncMock()
    scene = MagicMock()
    with pytest.raises(ModelBehaviorError):
        await agent.review_saved_scene(scene)
    agent.logger.log_scene.assert_called_once_with(
        scene=scene, name="furniture_pending_review"
    )
    agent._finalize_scene_and_scores.assert_not_awaited()


def test_blend_export_failure_propagates(tmp_path, monkeypatch):
    def fail(**kwargs):
        raise RuntimeError("export failed")

    monkeypatch.setattr("scenesmith.agent_utils.rendering.save_scene_as_blend", fail)
    with pytest.raises(RuntimeError, match="export failed"):
        _export_scene_blend_file(MagicMock(), tmp_path, {})


def test_resume_reuses_completed_rooms_but_allows_unfinished_room(tmp_path):
    source, target = tmp_path / "old", tmp_path / "new"
    for name in ("room_geometry", "floor_plans"):
        (source / name).mkdir(parents=True)
    (source / "house_layout.json").write_text("{}")
    for room_id in ("living", "bedroom", "study"):
        room = source / f"room_{room_id}"
        assets = room / "generated_assets/furniture"
        assets.mkdir(parents=True)
        (assets / "model.glb").write_bytes(b"mesh")
        if room_id != "study":
            state = room / "scene_states/scene_after_furniture"
            state.mkdir(parents=True)
            (state / "scene_state.json").write_text(
                json.dumps(
                    {
                        "geometry_path": str(assets / "model.glb"),
                        "room": room_id,
                    }
                )
            )
            (state / "scene.blend").write_bytes(b"blend")
    _copy_checkpoint_for_stage(source, target, "furniture", reuse_completed_rooms=True)
    for room_id in ("living", "bedroom"):
        state = target / f"room_{room_id}/scene_states/scene_after_furniture"
        data = json.loads((state / "scene_state.json").read_text())
        assert data["geometry_path"].startswith(str(target))
        assert (state / "scene.blend").is_file()
    assert not (target / "room_study/scene_states/scene_after_furniture").exists()
    assert (target / "room_study/generated_assets/furniture/model.glb").is_file()


def test_completed_room_loads_without_starting_agent(tmp_path, monkeypatch):
    import importlib

    module = importlib.import_module("scenesmith.experiments.indoor_scene_generation")
    room_dir = tmp_path / "room_bedroom"
    state = room_dir / "scene_states/scene_after_furniture/scene_state.json"
    state.parent.mkdir(parents=True)
    state.write_text('{"saved": true}')
    scene = MagicMock()
    monkeypatch.setattr(module, "RoomScene", MagicMock(return_value=scene))
    build = MagicMock(side_effect=AssertionError("Must not rebuild a completed room"))
    monkeypatch.setattr(module.BaseExperiment, "build_furniture_agent", build)
    result = module._generate_room(
        "bedroom",
        "existing bedroom",
        SimpleNamespace(walls=[]),
        room_dir,
        MagicMock(),
        {"experiment": {"projection": {}, "pipeline": {"reuse_completed_rooms": True}}},
        start_stage="furniture",
        stop_stage="furniture",
    )
    assert result is scene
    scene.restore_from_state_dict.assert_called_once_with({"saved": True})
    build.assert_not_called()
