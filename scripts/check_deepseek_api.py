"""Small paid API checks for DeepSeek text, vision, and an Agents SDK tool round trip.

Run after exporting DEEPSEEK_API_KEY. Does not generate scenes or 3D assets.
"""

import asyncio
import base64
import io
import json
import os

from agents import Agent, ModelSettings, RunConfig, Runner, function_tool
from openai.types.shared import Reasoning
from PIL import Image
from pydantic import BaseModel

from scenesmith.agent_utils.vlm_service import VLMService
from scenesmith.utils.llm_provider import agent_model


class ToolResult(BaseModel):
    value: int


async def check_tools(model: str) -> None:
    calls = []

    @function_tool
    def double_number(value: int) -> int:
        """Return twice the supplied integer."""
        calls.append(value)
        return value * 2

    agent = Agent(
        name="DeepSeek compatibility check",
        instructions="Call double_number with value 7, then return its result.",
        model=agent_model(model),
        tools=[double_number],
        output_type=ToolResult,
        model_settings=ModelSettings(reasoning=Reasoning(effort="low")),
    )
    result = await Runner.run(
        agent,
        "Run the check.",
        max_turns=3,
        run_config=RunConfig(tracing_disabled=True),
    )
    if calls != [7] or result.final_output.value != 14:
        raise RuntimeError("Tool round trip / structured output check failed")
    print("[OK] Agent tool round trip and structured output")


def main() -> None:
    os.environ["SCENESMITH_LLM_PROVIDER"] = "deepseek"
    model = os.environ.get("DEEPSEEK_MODEL", "deepseek-flash")
    service = VLMService()
    print("Running small API requests (billed by the configured provider).", flush=True)
    try:
        text = service.create_completion(
            model,
            [{"role": "user", "content": 'Return JSON with "ok": true.'}],
            "low",
            "low",
            {"type": "json_object"},
        )
        if json.loads(text).get("ok") is not True:
            raise RuntimeError("Text/JSON check failed")
        print("[OK] Text and JSON output", flush=True)

        buffer = io.BytesIO()
        Image.new("RGB", (64, 64), (255, 0, 0)).save(buffer, format="PNG")
        url = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()
        text = service.create_completion(
            model,
            [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": 'Return JSON with "color" set to the image color in one lowercase English word.',
                        },
                        {"type": "image_url", "image_url": {"url": url}},
                    ],
                }
            ],
            "low",
            "low",
            {"type": "json_object"},
        )
        if json.loads(text).get("color") != "red":
            raise RuntimeError("Vision check failed")
        print("[OK] Image input", flush=True)
        asyncio.run(check_tools(model))
    finally:
        service.client.close()
    print("API checks passed; full scene generation remains to be validated.")


if __name__ == "__main__":
    main()
