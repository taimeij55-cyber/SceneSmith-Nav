"""Optional DeepSeek routing for language/vision calls, separate from image generation.

The provider is selected in main.py and inherited by spawned scene workers.
Credentials come from environment variables or the ignored local credential file,
never from saved Hydra configurations.
"""

import os

from agents import OpenAIResponsesModel
from openai import AsyncOpenAI

from scenesmith.utils.local_credentials import load_deepseek_credentials


def using_deepseek() -> bool:
    return os.environ.get("SCENESMITH_LLM_PROVIDER", "openai") == "deepseek"


def llm_client_kwargs() -> dict[str, str]:
    if not using_deepseek():
        return {}
    load_deepseek_credentials()
    key = os.environ.get("DEEPSEEK_API_KEY")
    if not key:
        raise ValueError(
            "DeepSeek requires DEEPSEEK_API_KEY; save it once with "
            ".venv/bin/python scripts/save_deepseek_key.py."
        )
    return {
        "api_key": key,
        "base_url": os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
    }


def agent_model(model: str) -> str | OpenAIResponsesModel:
    if not using_deepseek():
        return model
    load_deepseek_credentials()
    return OpenAIResponsesModel(
        model=os.environ.get("DEEPSEEK_MODEL", model),
        openai_client=AsyncOpenAI(**llm_client_kwargs()),
    )
