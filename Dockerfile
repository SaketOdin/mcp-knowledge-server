# syntax=docker/dockerfile:1.7
# ---- build stage: build wheels once, keep the runtime image small ----
FROM python:3.12-slim AS builder
WORKDIR /build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
COPY pyproject.toml README.md ./
COPY app ./app
COPY client ./client
# Local embedding and reranking models: --build-arg EXTRAS=otel,embeddings
ARG EXTRAS=otel
RUN pip wheel --wheel-dir /wheels ".[${EXTRAS}]"

# ---- runtime stage ----
FROM python:3.12-slim AS runtime
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1 \
    MCPKS_DATA_DIR=/srv/data MCPKS_HOST=0.0.0.0 MCPKS_PORT=8000 MCPKS_LOG_JSON=true \
    FASTEMBED_CACHE_PATH=/tmp/models HF_HOME=/tmp/huggingface
RUN useradd --create-home --uid 10001 app
WORKDIR /srv
COPY --from=builder /wheels /wheels
RUN pip install /wheels/* && rm -rf /wheels
COPY data/kb ./data/kb
# Bake the sample analytics databases at build time so the container filesystem can be read-only.
RUN python -m app.sql.seed --dir /srv/data/sql && chown -R root:root /srv/data && chmod -R a+rX /srv/data \
    && mkdir /srv/cache && chown -R app /srv/data/kb /srv/cache  # uploads need a writable kb folder
USER app
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8000/healthz').status==200 else 1)"
ENTRYPOINT ["mcp-knowledge-server"]
CMD ["--transport", "http"]
