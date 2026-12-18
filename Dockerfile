# NewsEngine engine + local API (ARCH 18) [D-09, O-29].
#
# Build (multi-arch: python:3.12-slim ships amd64 and arm64, so Apple silicon builds natively):
#   docker compose build                      # or: docker build -t newsengine:local .
#   docker buildx build --platform linux/amd64,linux/arm64 -t newsengine:local .
#   docker build --build-arg ML=1 -t newsengine:ml .   # + MiniLM embedder, model baked in
# Run: docker compose up -d   (publishes 127.0.0.1:8787 on the host only, see compose file)
#
# No secrets in the image: keys come from .env at run time (compose env_file), and
# .dockerignore keeps .env, state/ and recordings out of the build context.

FROM python:3.12-slim

ARG ML=0

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HF_HOME=/app/.cache/huggingface

WORKDIR /app

# non-root user that owns only the writable folders
RUN groupadd --system --gid 10001 newsengine \
 && useradd --system --uid 10001 --gid newsengine --home-dir /app --no-create-home \
    --shell /usr/sbin/nologin newsengine

COPY pyproject.toml README.md ./
COPY src ./src
# DL3013: this installs the project itself; its dependency ranges live in pyproject.toml
# hadolint ignore=DL3013
RUN pip install ".[yahoo]" \
 && if [ "$ML" = "1" ]; then \
      pip install ".[ml]" \
      && python -c "from sentence_transformers import SentenceTransformer as S; S('sentence-transformers/all-MiniLM-L6-v2')"; \
    fi

# default config (D-09); compose mounts ./config.toml over it read-only
COPY config.toml ./config.toml
RUN mkdir -p /app/state /app/data/recordings /app/.cache \
 && chown -R newsengine:newsengine /app/state /app/data /app/.cache

USER 10001:10001

# O-29: listen on all interfaces INSIDE the container only. The API has no auth, so
# compose publishes the port on the host's 127.0.0.1 and nowhere else. The CLI refuses a
# non-loopback bind unless --unsafe-bind is passed (O-05): that explicit flag is below.
ENV NE_API__HOST=0.0.0.0

EXPOSE 8787
VOLUME ["/app/state", "/app/data"]

# liveness only: 200 while the heartbeat and supervisor run; provider trouble stays 200
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
  CMD ["python", "-c", "import sys, urllib.request; from newsengine.config import load_settings; sys.exit(0 if urllib.request.urlopen(f'http://127.0.0.1:{load_settings().api.port}/healthz', timeout=4).status == 200 else 1)"]

CMD ["python", "-m", "newsengine", "serve", "--unsafe-bind"]
