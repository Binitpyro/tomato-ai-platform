"""Moves trace events from the Redis stream into Postgres."""

from common.service import create_app

app = create_app("trace_worker")
