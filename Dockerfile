# One file, two images: `service` for the five light services, and `gateway`, which also carries
# the embedding model. docker-compose.yml picks the image and the start command for each service.

# --- Build stages. uv, its cache and the download tools stay behind here.

FROM python:3.12-slim AS service-deps
COPY --from=ghcr.io/astral-sh/uv:0.12.7 /uv /bin/uv
# Compile now, because the running user may not write .pyc files later.
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
# Only these two files, so a code change does not install the dependencies again.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-default-groups --group agent --group mcp

FROM service-deps AS gateway-deps
RUN uv sync --locked --no-default-groups --group agent --group mcp --group gateway

FROM gateway-deps AS model
ENV FASTEMBED_CACHE_PATH=/models
# The download leaves some files readable by root only, and the gateway does not run as root.
RUN .venv/bin/python -c "from fastembed import TextEmbedding; TextEmbedding('BAAI/bge-small-en-v1.5')" \
    && chmod -R a+rX /models

# --- Images that run.

FROM python:3.12-slim AS runtime
RUN useradd --no-create-home app
WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
# Copied files still belong to root, so a hijacked service cannot rewrite its own code.
USER app

FROM runtime AS service
COPY --from=service-deps /app/.venv .venv
COPY . .

FROM runtime AS gateway
COPY --from=model /models /models
# Offline mode turns a missing model into a clear error instead of a slow download at run time.
ENV FASTEMBED_CACHE_PATH=/models HF_HUB_OFFLINE=1
COPY --from=gateway-deps /app/.venv .venv
COPY . .
