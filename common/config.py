"""Settings for every service, read once from environment variables.

Each field is read from the environment variable with the same name in capitals,
for example `tomato_eval_hooks` comes from TOMATO_EVAL_HOOKS.
"""

import os
from collections.abc import Mapping
from datetime import timedelta, timezone
from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel, SecretStr

REPO_ROOT = Path(__file__).resolve().parent.parent

# Month budgets and "yesterday" follow Indian time everywhere. India has no daylight saving,
# so a fixed offset is exact and needs no timezone database on Windows or in slim images.
IST = timezone(timedelta(hours=5, minutes=30), "IST")


class Settings(BaseModel):
    # Stores. The defaults match docker-compose.yml, so local tests need no .env.
    database_url: str = "postgresql://tomato:tomato@localhost:5432/tomato"
    readonly_database_url: str = ""
    readonly_db_password: SecretStr = SecretStr("")
    redis_url: str = "redis://localhost:6379/0"

    # Providers. No key means the provider is off. Tests point the base URLs at the mock server.
    groq_api_key: SecretStr = SecretStr("")
    groq_base_url: str = "https://api.groq.com/openai/v1"
    gemini_api_key: SecretStr = SecretStr("")
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    nvidia_api_key: SecretStr = SecretStr("")
    nvidia_base_url: str = "https://integrate.api.nvidia.com/v1"
    openrouter_api_key: SecretStr = SecretStr("")
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    # The account id is part of Cloudflare's address, so there is no default that works.
    cloudflare_api_key: SecretStr = SecretStr("")
    cloudflare_base_url: str = ""
    # A model server on this computer. It needs no real key: any value switches it on.
    local_api_key: SecretStr = SecretStr("")
    local_base_url: str = "http://host.docker.internal:11434/v1"  # Ollama, seen from a container
    model_catalog_path: Path = REPO_ROOT / "common" / "models.toml"
    fx_inr_per_usd: float = 90.0
    # Off means that the router ignores rpm_limit and rpd_limit: for paid keys and for the mock.
    free_tier_limits: bool = True

    # Test hooks and the limits that keep the public hook from draining our quota.
    tomato_eval_hooks: bool = False
    hook_team_budget_inr: float = 50.0
    hook_team_rpm: int = 60
    daily_spend_cap_inr: float = 500.0

    # Logins. An empty secret means "refuse everyone", never "let everyone in".
    admin_user: str = "admin"
    admin_password: SecretStr = SecretStr("")
    mcp_token: SecretStr = SecretStr("")
    # For looking only: the user "viewer" on the admin pages, and a second token for MCP.
    viewer_password: SecretStr = SecretStr("")

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "Settings":
        # Blank counts as unset, because Compose passes an empty line in .env as "".
        values = {name: env.get(name.upper(), "") for name in cls.model_fields}
        return cls(**{name: value for name, value in values.items() if value})


@lru_cache
def get_settings() -> Settings:
    """The settings of this process. Cached, so the environment is read only once."""
    return Settings.from_env()
