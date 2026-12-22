"""The LLM providers. One is switched on by giving it a key and an address."""

from collections.abc import Iterable

from common.config import Settings
from common.pricing import ModelInfo
from gateway.providers.gemini import GeminiAdapter
from gateway.providers.groq import GroqAdapter
from gateway.providers.openai_wire import OpenAIAdapter

# To add a provider: one row here, and `<name>_api_key` and `<name>_base_url` in common/config.py.
PROVIDERS: dict[str, type[OpenAIAdapter]] = {
    "groq": GroqAdapter,
    "gemini": GeminiAdapter,
    "nvidia": OpenAIAdapter,
    "openrouter": OpenAIAdapter,
    "cloudflare": OpenAIAdapter,
    "local": OpenAIAdapter,  # a model server on this computer, such as Ollama
}


def create_adapters(settings: Settings, models: Iterable[ModelInfo]) -> dict[str, OpenAIAdapter]:
    """One adapter, with its own connection pool, for every provider that is on."""
    models = list(models)
    adapters = {}
    for name, adapter in PROVIDERS.items():
        # A setting that does not exist counts as empty, and so switches the provider off.
        secret = getattr(settings, f"{name}_api_key", None)
        key = secret.get_secret_value().strip() if secret else ""
        base_url = getattr(settings, f"{name}_base_url", "").strip()
        if key and base_url:
            served = [model.provider_model for model in models if model.provider == name]
            adapters[name] = adapter(name, base_url, key, served)
    return adapters
