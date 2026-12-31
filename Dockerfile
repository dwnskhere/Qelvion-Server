FROM ghcr.io/astral-sh/uv:python3.11-bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /qelvion
# Heroku runs containers as a non-root user: caches go to /tmp and the app folder must be writable
ENV HOME=/tmp UV_CACHE_DIR=/tmp/uv-cache UV_LINK_MODE=copy
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev
COPY . .
RUN chmod -R a+rwX /qelvion
CMD ["bash", "start.sh"]
