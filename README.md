# Tomato AI platform

An internal AI platform: an OpenAI-compatible gateway with routing, fallbacks, budgets, guardrails,
a semantic cache, a prompt registry, evals and tracing, plus a refund agent that runs on it.

Work in progress: [PROGRESS.md](PROGRESS.md) shows what is built and tested so far.

## Run it locally

```sh
cp .env.example .env          # then fill in the provider keys
docker compose up --build     # http://localhost
```

## Run the tests

```sh
uv sync --all-groups
uv run pytest tests/unit      # needs nothing running
uv run pytest                 # needs `docker compose up`
```

- [CONTRACTS.md](CONTRACTS.md): the interfaces every service relies on
- [DECISIONS.md](DECISIONS.md): what was decided, why, and what was rejected
