# API image. On every start: `specflow migrate` (Alembic upgrade to head; a no-op when
# the schema is current), then the API on port 8000. A failed migration stops the start.
# The API starts the parser (`specflow parser`, the parse queue in PostgreSQL) as its child process
# (src/api/parser_process.py), so this is the only image that installs the `parse` extra (Docling, torch CPU,
# OpenCV, PDFium) and carries the Docling models; the api process itself imports none of them.
# The parser's liveness port (PARSER_HEALTH_PORT, 8001) stays inside the container: the api probes it.
# Build context: backend/ (the last stage is the image; no --target needed):
#   docker build -f backend/docker/api/Dockerfile -t <registry>/specflow-api:<tag> backend
# Run ONE replica: the migration takes no lock.
# The base tag is a literal (no ARG); uv is pinned to an exact version.
# The build needs the network (PyPI, the PyTorch CPU index, huggingface.co); the container does not:
# the models are in the image and HF_HUB_OFFLINE=1.

# deps: the locked runtime dependencies including the `parse` extra (torch from the CPU index).
FROM python:3.12.13-slim-bookworm AS deps
ENV PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON_PREFERENCE=only-system
RUN pip install uv==0.11.21
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project --extra api --extra parse

# models: the Docling models, fetched at build time from Hugging Face at pinned commits
# (docs/file-parsers/engines/docling.md, 'Models'). Layout: the artifacts_path
# folders Docling looks for (<repo with / as -->). Only TableFormer v1 FAST is used (D4); V2 and ACCURATE are not fetched.
#   docling-project/docling-layout-heron  Apache-2.0
#   docling-project/docling-models        CDLA-Permissive-2.0 / Apache-2.0 (tag v2.3.0)
FROM deps AS models
ARG LAYOUT_REVISION=8f39ad3c0b4c58e9c2d2c84a38465abf757272d8
ARG TABLEFORMER_REVISION=fc0f2d45e2218ea24bce5045f58a389aed16dc23
RUN /app/.venv/bin/python - <<'PY'
import os

from huggingface_hub import snapshot_download

for repo, revision, patterns in (
    ("docling-project/docling-layout-heron", os.environ["LAYOUT_REVISION"], ["config.json", "preprocessor_config.json", "model.safetensors"]),
    ("docling-project/docling-models", os.environ["TABLEFORMER_REVISION"], ["model_artifacts/tableformer/fast/*"]),
):
    snapshot_download(repo_id=repo, revision=revision, allow_patterns=patterns, local_dir="/models/" + repo.replace("/", "--"))
PY

# build: the project itself NON-editable, so the runtime stage needs only the virtualenv (no src/ tree).
FROM deps AS build
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable --extra api --extra parse

# runtime: uid 10001, a HOME dir, the venv, the models, alembic.ini and migrations/, and git (the GitHub clone check,
# docs/github/clone.md). Logs go to stdout (the parser's too); the only files it writes are the temporary clones and
# the parse's temporary files under TMPDIR (/var/tmp/specflow: compose and the chart mount a disk volume there) and /tmp,
# so it runs on a read-only root filesystem.
FROM python:3.12.13-slim-bookworm
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:${PATH}" \
    HOME=/home/specflow \
    ALEMBIC_CONFIG=/app/alembic.ini \
    HF_HUB_OFFLINE=1 \
    DOCLING_ARTIFACTS_PATH=/opt/docling-models \
    MALLOC_ARENA_MAX=2
RUN apt-get update \
    && apt-get install --yes --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN groupadd --gid 10001 specflow \
    && useradd --uid 10001 --gid 10001 --create-home --home-dir /home/specflow \
        --shell /usr/sbin/nologin specflow \
    && install -d -o 10001 -g 10001 /var/lib/specflow/graph \
    && install -d -o 10001 -g 10001 -m 0700 /var/tmp/specflow   # graph build state (GRAPH_STATE_DIR); TMPDIR
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY --from=models /models /opt/docling-models
COPY alembic.ini ./
COPY migrations ./migrations
USER 10001:10001
EXPOSE 8000
# `exec` makes the API PID 1, so SIGTERM reaches it directly; it stops its parser child before it exits.
CMD ["sh", "-c", "specflow migrate && exec specflow api"]
