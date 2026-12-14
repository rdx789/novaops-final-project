# One Dockerfile, four images: `--target mcp | api | worker | gateway`. compose.yaml builds all four.
# The three application images are built from the same base and the same commit; the gateway is LiteLLM's proxy
# with our one-alias config, and it is the only image that is ever given AWS model credentials.
#
# Requirements are split per image (docker/requirements-*.txt), so the API image does not ship faiss or the corpus
# and the MCP image does not ship an LLM framework. The cost is three files to keep in step: a dependency added to
# the wrong one fails when the container starts, not at `pip install`.

FROM python:3.14-slim AS base
# PYTHONUNBUFFERED: without it logs reach `docker logs` in 8 kB chunks, or are lost if the process is killed.
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
# Non-root with a fixed uid, so ownership of a mounted volume is predictable.
RUN useradd --create-home --uid 10001 appuser
WORKDIR /app
# The commit the image was built from, readable with `docker inspect` (see the build command in the README).
ARG GIT_SHA=dev
LABEL org.opencontainers.image.revision=$GIT_SHA


# --- MCP server: documents, records, retrieval (holds the corpus and embedding access) -----------------------------
FROM base AS mcp
COPY docker/requirements-mcp.txt ./requirements.txt
RUN pip install -r requirements.txt
COPY data/ ./data/
COPY server/ ./server/
# The vector index is built on first start (it needs the embedding model) and kept on a volume. The directory is
# created and owned here so a fresh named volume inherits appuser as its owner.
RUN mkdir -p data/.rag-cache && chown -R appuser:appuser data/.rag-cache
USER appuser
# 0.0.0.0: a server bound to 127.0.0.1 inside a container is unreachable from another container.
ENV MCP_HOST=0.0.0.0 MCP_PORT=9876
EXPOSE 9876
# 900 s: the first start embeds the whole corpus (3 to 9 minutes in testing, depending on throttling); later starts read
# the index from the volume and are ready in seconds.
HEALTHCHECK --interval=15s --timeout=4s --start-period=900s --retries=5 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9876/health', timeout=3)"
CMD ["python", "server/server.py"]


# --- API: the agent behind HTTP. No corpus, no model credentials --------------------------------------------------
FROM base AS api
COPY docker/requirements-api.txt ./requirements.txt
RUN pip install -r requirements.txt
COPY agent/ ./agent/
COPY api/ ./api/
RUN mkdir -p /data/agent && chown appuser:appuser /data/agent
USER appuser
ENV NOVAOPS_CHECKPOINTS=/data/agent/checkpoints.sqlite
EXPOSE 8000
# Liveness only: is the process answering? Readiness (/ready) is checked by compose, because a failed liveness check
# restarts the container and restarting this one cannot fix a dependency's outage.
HEALTHCHECK --interval=15s --timeout=4s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"
CMD ["uvicorn", "api.app:app", "--host", "0.0.0.0", "--port", "8000"]


# --- Renewal worker: a separate entry point from the API (event plane, not request plane) ------------------------
FROM base AS worker
COPY docker/requirements-worker.txt ./requirements.txt
RUN pip install -r requirements.txt
COPY forced_tool.py ./
COPY vendor/ ./vendor/
COPY renewal/ ./renewal/
COPY worker/ ./worker/
COPY data/ ./data/
RUN mkdir -p /data/renewal && chown appuser:appuser /data/renewal
USER appuser
ENV RENEWAL_DATA_DIR=/data/renewal
# A worker listens on nothing, so health is the age of its heartbeat file.
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD ["python", "-m", "worker.renewal_worker", "--healthcheck"]
CMD ["python", "-m", "worker.renewal_worker"]


# --- Gateway: the only container with AWS model credentials -------------------------------------------------------
# Not built on `base`: it needs none of our code. Version pinned to the one Lesson 14 verified.
FROM python:3.12-slim AS gateway
ARG GIT_SHA=dev
LABEL org.opencontainers.image.revision=$GIT_SHA
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
RUN pip install "litellm[proxy]==1.100.0" && useradd --create-home --uid 10001 gateway
WORKDIR /app
COPY --chown=gateway:gateway docker/gateway-config.yaml /app/config.yaml
USER gateway
EXPOSE 4000
HEALTHCHECK --interval=15s --timeout=4s --start-period=60s --retries=5 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:4000/health/liveliness', timeout=3)"
CMD ["litellm", "--config", "/app/config.yaml", "--host", "0.0.0.0", "--port", "4000"]
