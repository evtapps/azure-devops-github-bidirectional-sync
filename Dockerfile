# syntax=docker/dockerfile:1.7

# ─── Builder: install Python deps into a relocatable prefix ──────────────────
FROM python:3.12-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build
COPY pyproject.toml requirements.txt README.md ./
COPY src ./src
# Install the package itself (and its declared deps from pyproject.toml).
# This registers the `ado-gh-sync` console script under /install/bin.
RUN pip install --prefix=/install .

# ─── Runtime: slim image with git + non-root user ────────────────────────────
FROM python:3.12-slim AS runtime

# OCI labels — link the image back to the source repo (used by GHCR sidebar).
# `docker.yml` overrides title/description via metadata-action at push time
# so the registry view is always in sync with the repo.
LABEL org.opencontainers.image.title="ado-gh-sync"
LABEL org.opencontainers.image.description="Bi-directional sync between Azure DevOps and GitHub with ADO as authority."
LABEL org.opencontainers.image.licenses="MIT"
LABEL org.opencontainers.image.source="https://github.com/evtapps/azure-devops-github-bidirectional-sync"
LABEL org.opencontainers.image.documentation="https://github.com/evtapps/azure-devops-github-bidirectional-sync/tree/main/docs"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app/src \
    MIRROR_ROOT=/data/mirrors

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
         git \
         ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 app \
    && useradd  --system --uid 10001 --gid app --home-dir /app --shell /sbin/nologin app \
    && mkdir -p /app /data/mirrors \
    && chown -R app:app /app /data

COPY --from=builder /install /usr/local

WORKDIR /app
COPY --chown=app:app pyproject.toml README.md ./
COPY --chown=app:app src ./src

USER app:app
EXPOSE 8000

CMD ["uvicorn", "ado_gh_sync.main:app", \
     "--host", "0.0.0.0", \
     "--port", "8000", \
     "--proxy-headers", \
     "--forwarded-allow-ips=*"]
