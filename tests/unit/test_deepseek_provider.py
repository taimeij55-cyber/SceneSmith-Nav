"""Offline HTTP-contract checks for the optional DeepSeek provider."""

import json

from pathlib import Path

import httpx
import pytest

from agents import Agent, RunConfig, Runner, function_tool
from hydra import compose, initialize_config_dir
from openai import AsyncOpenAI, OpenAI
from pydantic import BaseModel

from scenesmith.agent_utils.image_generation import OpenAIImageGenerator
from scenesmith.agent_utils.vlm_service import VLMService
from scenesmith.utils import llm_provider


def response_payload(output):
    return {
        "id": "resp_test",
        "object": "response",
        "created_at": 1,
        "model": "deepseek-flash",
        "status": "completed",
        "output": output,
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
    }


def message(text):
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


@pytest.fixture
def provider(monkeypatch, tmp_path):
    # Tests must never read the user's real local credentials.
    monkeypatch.setattr(
        "scenesmith.utils.local_credentials.CREDENTIAL_FILE", tmp_path / "absent.json"
    )
    monkeypatch.setenv("SCENESMITH_LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "deepseek-test-key")
    monkeypatch.delenv("DEEPSEEK_BASE_URL", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "openai-image-test-key")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)


def test_vlm_endpoint_json_and_image_credentials(provider, monkeypatch):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json=response_payload([message('{"ok":true}')]))

    monkeypatch.setattr(
        "scenesmith.agent_utils.vlm_service.OpenAI",
        lambda **kwargs: OpenAI(
            **kwargs, http_client=httpx.Client(transport=httpx.MockTransport(handle))
        ),
    )
    vlm = VLMService(service_tier="priority")
    try:
        output = vlm.create_completion(
            "deepseek-flash",
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Describe this in JSON."},
                        {
                            "type": "image_url",
                            "image_url": {"url": "data:image/png;base64,test"},
                        },
                    ],
                }
            ],
            "low",
            "medium",
            {"type": "json_object"},
        )
        assert json.loads(output) == {"ok": True}
        request = requests[0]
        assert request.url.host == "api.deepseek.com"
        assert request.url.path == "/responses"
        assert request.headers["authorization"] == "Bearer deepseek-test-key"
        body = json.loads(request.content)
        assert "service_tier" not in body
        assert body["text"] == {"format": {"type": "json_object"}}
        assert body["input"][0]["content"][1]["type"] == "input_image"
        # The same process keeps the original endpoint/key for image generation.
        images = OpenAIImageGenerator()
        try:
            assert images.client.base_url.host == "api.openai.com"
            assert images.client.api_key == "openai-image-test-key"
        finally:
            images.client.close()
    finally:
        vlm.client.close()


@pytest.mark.asyncio
async def test_agent_round_trip_preserves_reasoning_and_tool_results(
    provider, monkeypatch
):
    requests = []

    def handle(request):
        body = json.loads(request.content)
        requests.append(body)
        assert request.url.host == "api.deepseek.com"
        assert request.headers["authorization"] == "Bearer deepseek-test-key"
        if len(requests) == 1:
            output = [
                {
                    "id": "rs_test",
                    "type": "reasoning",
                    "summary": [],
                    "content": [
                        {"type": "reasoning_text", "text": "Call the requested tool."}
                    ],
                },
                {
                    "id": "fc_test",
                    "type": "function_call",
                    "call_id": "call_test",
                    "name": "double_number",
                    "arguments": '{"value":7}',
                    "status": "completed",
                },
            ]
        else:
            output = [message('{"value":14}')]
        return httpx.Response(200, json=response_payload(output))

    client = AsyncOpenAI(
        **llm_provider.llm_client_kwargs(),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
    )
    monkeypatch.setattr(llm_provider, "AsyncOpenAI", lambda **kwargs: client)

    @function_tool
    def double_number(value: int) -> int:
        """Double an integer."""
        return value * 2

    class Result(BaseModel):
        value: int

    agent = Agent(
        name="test",
        model=llm_provider.agent_model("deepseek-flash"),
        tools=[double_number],
        output_type=Result,
    )
    try:
        result = await Runner.run(
            agent, "Double 7", max_turns=3, run_config=RunConfig(tracing_disabled=True)
        )
        assert result.final_output.value == 14
        assert len(requests) == 2
        items = requests[1]["input"]
        assert any(
            i.get("type") == "function_call_output" and i["output"] == "14"
            for i in items
        )
        assert any(i.get("type") == "reasoning" and i.get("content") for i in items)
        assert requests[0]["text"]["format"]["type"] == "json_schema"
    finally:
        await client.close()


def test_preset_routes_all_five_agents_and_summaries():
    config_dir = Path(__file__).resolve().parents[2] / "configurations"
    with initialize_config_dir(config_dir=str(config_dir), version_base=None):
        cfg = compose(config_name="config_deepseek")
    assert cfg.openai.provider == "deepseek"
    for name in ("floor_plan", "furniture", "wall", "ceiling", "manipuland"):
        assert cfg[f"{name}_agent"].openai.model == "deepseek-flash"
        assert cfg[f"{name}_agent"].session_memory.summarization_model == "agent"
    assert cfg.furniture_agent.asset_manager.image_generation.backend == "openai"


def test_missing_deepseek_key_does_not_fall_back_to_openai(provider, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY")
    with pytest.raises(ValueError, match="DEEPSEEK_API_KEY"):
        llm_provider.llm_client_kwargs()


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["double_number", "required"])
async def test_forced_tool_keeps_entire_run_nonthinking(provider, monkeypatch, choice):
    bodies = []

    def handle(request):
        body = json.loads(request.content)
        bodies.append(body)
        output = (
            [
                {
                    "id": "fc_test",
                    "type": "function_call",
                    "call_id": "call_test",
                    "name": "double_number",
                    "arguments": '{"value":7}',
                    "status": "completed",
                }
            ]
            if len(bodies) == 1
            else [message("14")]
        )
        return httpx.Response(200, json=response_payload(output))

    client = AsyncOpenAI(
        **llm_provider.llm_client_kwargs(),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
    )
    monkeypatch.setattr(llm_provider, "AsyncOpenAI", lambda **kwargs: client)

    @function_tool
    def double_number(value: int) -> int:
        """Double an integer."""
        return value * 2

    from types import SimpleNamespace

    from omegaconf import OmegaConf

    from scenesmith.agent_utils.base_stateful_agent import BaseStatefulAgent

    stub = SimpleNamespace(
        cfg=OmegaConf.create(
            {
                "openai": {
                    "reasoning_effort": {"critic": "high"},
                    "verbosity": {"critic": "medium"},
                }
            }
        )
    )
    settings = BaseStatefulAgent._get_model_settings(
        stub, settings_key="critic", tool_choice=choice
    )
    agent = Agent(
        name="forced tool",
        model=llm_provider.agent_model("deepseek-flash"),
        tools=[double_number],
        model_settings=settings,
    )
    try:
        result = await Runner.run(
            agent, "Double 7", max_turns=3, run_config=RunConfig(tracing_disabled=True)
        )
        assert result.final_output == "14"
        assert bodies[0]["reasoning"]["effort"] == "none"
        assert bodies[1]["reasoning"]["effort"] == "none"
        assert settings.reasoning.effort == "none"
        normal = BaseStatefulAgent._get_model_settings(stub, settings_key="critic")
        assert normal.reasoning.effort == "high"
    finally:
        await client.close()


def test_saved_ark_model_overrides_config_model(provider, monkeypatch, tmp_path):
    from scenesmith.utils import local_credentials

    saved = tmp_path / "ark.json"
    saved.write_text(
        json.dumps(
            {
                "api_key": "test-key",
                "base_url": "https://ark.cn-beijing.volces.com/api/v3",
                "model": "deepseek-v4-1-flash-261017",
            }
        )
    )
    monkeypatch.setattr(local_credentials, "CREDENTIAL_FILE", saved)
    monkeypatch.delenv("DEEPSEEK_MODEL", raising=False)
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json=response_payload([message("ok")]))

    monkeypatch.setattr(
        "scenesmith.agent_utils.vlm_service.OpenAI",
        lambda **kwargs: OpenAI(
            **kwargs, http_client=httpx.Client(transport=httpx.MockTransport(handle))
        ),
    )
    service = VLMService()
    try:
        assert (
            service.create_completion(
                "deepseek-flash", [{"role": "user", "content": "hello"}], "low", "low"
            )
            == "ok"
        )
        assert requests[0].url.path == "/api/v3/responses"
        assert json.loads(requests[0].content)["model"] == "deepseek-v4-1-flash-261017"
        monkeypatch.setattr(
            llm_provider, "OpenAIResponsesModel", lambda **kwargs: kwargs
        )
        monkeypatch.setattr(llm_provider, "AsyncOpenAI", lambda **kwargs: kwargs)
        assert (
            llm_provider.agent_model("deepseek-flash")["model"]
            == "deepseek-v4-1-flash-261017"
        )
    finally:
        service.client.close()
