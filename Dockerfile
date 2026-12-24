# RemitOps API image.
#
# Two stages: "build" installs the locked dependencies and the package with uv; "runtime" receives
# only the finished virtual environment, the migrations, the policy and the sources file. The
# runtime has no uv, no pip and no build tools, runs as an unprivileged user, and every base
# image is pinned by digest (a tag can be moved to different contents; a digest cannot).
#
#   docker build -t remitops-api:dev .

FROM ghcr.io/astral-sh/uv:0.11.29@sha256:eb2843a1e56fd9e30c7276ce1a52cba86e64c7b385f5e3279a0e08e02dd058fc AS uv

# --- build ---------------------------------------------------------------------------------------
FROM python:3.12.16-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app

# Dependencies first, in their own layer: rebuilt only when the lock file changes.
COPY pyproject.toml uv.lock .python-version ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# Then the package itself, installed as a regular (non-editable) package, so the runtime
# needs no source tree.
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable

# --- runtime -------------------------------------------------------------------------------------
FROM python:3.12.16-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS runtime
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:$PATH"

# The base image ships pip for convenience; a production image has no use for an installer.
RUN python -m pip uninstall --yes pip \
    && useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin remitops

WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY alembic.ini ./
COPY migrations ./migrations
COPY policy ./policy
COPY sources ./sources
COPY guardrails ./guardrails

USER 10001
EXPOSE 8000

# Liveness only: /healthz touches no dependency. Python, because the slim image has no curl.
HEALTHCHECK --interval=10s --timeout=10s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=5)"]

# --no-server-header: responses do not name the server software.
CMD ["uvicorn", "--factory", "remitops.api.app:create_app", "--host", "0.0.0.0", "--port", "8000", \
     "--no-server-header"]
