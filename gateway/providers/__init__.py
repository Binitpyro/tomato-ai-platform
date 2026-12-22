"""The LLM providers. One is switched on by giving it a key."""

from collections.abc import Iterable

from common.config import Settings
from common.pricing import ModelInfo
from gateway.providers.gemini import GeminiAdapter
from gateway.providers.groq import GroqAdapter
from gateway.providers.openai_wire import OpenAIAdapter

PROVIDERS: dict[str, type[OpenAIAdapter]] = {
    "groq": GroqAdapter,
    "gemini": GeminiAdapter,
    "nvidia": OpenAIAdapter,
    "openrouter": OpenAIAdapter,
}


def create_adapters(settings: Settings, models: Iterable[ModelInfo]) -> dict[str, OpenAIAdapter]:
    """One adapter, with its own connection pool, for every provider that has a key."""
    models = list(models)
    adapters = {}
    for name, adapter in PROVIDERS.items():
        key = getattr(settings, f"{name}_api_key").get_secret_value().strip()
        if key:
            served = [model.provider_model for model in models if model.provider == name]
            adapters[name] = adapter(name, getattr(settings, f"{name}_base_url"), key, served)
    return adapters
