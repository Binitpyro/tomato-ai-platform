"""Runs eval jobs from the queue and stores their scores."""

from common.service import create_app

app = create_app("eval_runner")
