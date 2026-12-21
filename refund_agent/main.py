"""The refund agent: a reference app that reaches models only through the gateway."""

from common.service import create_app

app = create_app("refund_agent")
