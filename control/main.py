"""The control plane: admin UI, dashboard, prompt registry and eval reports."""

from common.service import create_app

app = create_app("control")
