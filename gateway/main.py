"""The data plane: every LLM call goes through this service."""

from common.service import create_app

app = create_app("gateway")
