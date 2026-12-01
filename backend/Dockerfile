# Backend Dockerfile — multi-stage build
# Stage 1 (builder): compiles native Python extensions with build-essential
# Stage 2 (dev):     retains toolchain for dev containers (uv sync at startup)
# Stage 3 (runtime): clean image without compiler toolchain for production

# UV source image (override for restricted networks that cannot reach ghcr.io)
ARG UV_IMAGE=m.daocloud.io/ghcr.io/astral-sh/uv:0.7.20
ARG PYTHON_IMAGE=m.daocloud.io/docker.io/library/python:3.12-slim-bookworm
ARG DOCKER_CLI_IMAGE=m.daocloud.io/docker.io/library/docker:cli
# The TelegraphPole and IAE Linux SDKs use glibc 2.43 and
# GLIBCXX_3.4.32. Keep the Python build stage stable, but run the production
# gateway on an ABI-compatible distribution.
ARG RUNTIME_IMAGE=m.daocloud.io/docker.io/library/ubuntu:26.04

FROM ${UV_IMAGE} AS uv-source
FROM ${DOCKER_CLI_IMAGE} AS docker-cli
FROM ${PYTHON_IMAGE} AS builder

# ── Stage 1: Builder ──────────────────────────────────────────────────────────

ARG NODE_MAJOR=22
ARG APT_MIRROR
ARG UV_INDEX_URL
# Optional extras to install (e.g. "postgres" for PostgreSQL support)
# Usage: docker build --build-arg UV_EXTRAS=postgres ...
ARG UV_EXTRAS

# Optionally override apt mirror for restricted networks (e.g. APT_MIRROR=mirrors.aliyun.com)
RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources \
    && if [ -n "${APT_MIRROR}" ]; then \
      sed -i "s|deb.debian.org|${APT_MIRROR}|g" /etc/apt/sources.list.d/debian.sources 2>/dev/null || true; \
      sed -i "s|deb.debian.org|${APT_MIRROR}|g" /etc/apt/sources.list 2>/dev/null || true; \
    fi

# Install build tools + Node.js (build-essential needed for native Python extensions)
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    apt-get -o Acquire::Retries=3 update && apt-get -o Acquire::Retries=3 install -y --no-install-recommends \
    curl \
    build-essential \
    gnupg \
    ca-certificates \
    && mkdir -p /etc/apt/keyrings \
    && curl --retry 3 -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key | gpg --dearmor -o /etc/apt/keyrings/nodesource.gpg \
    && echo "deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_${NODE_MAJOR}.x nodistro main" > /etc/apt/sources.list.d/nodesource.list \
    && apt-get -o Acquire::Retries=3 update \
    && apt-get -o Acquire::Retries=3 install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

# Install uv (source image overridable via UV_IMAGE build arg)
COPY --from=uv-source /uv /uvx /usr/local/bin/

# Set working directory
WORKDIR /app

# Copy backend source code
COPY backend ./backend
# Project-shipped custom-agent templates are initialized into the persistent
# runtime volume on first boot.
COPY configs ./configs

# Install the NDT runtime and its MCP, document and search capabilities.
# When UV_EXTRAS is set (e.g. "postgres"), also installs that optional extra.
RUN --mount=type=cache,target=/root/.cache/uv \
    sh -c "cd backend && UV_INDEX_URL=${UV_INDEX_URL:-https://pypi.org/simple} uv sync --frozen --all-packages --no-dev --extra mcp --extra documents --extra search ${UV_EXTRAS:+--extra $UV_EXTRAS}"

# UTF-8 locale prevents UnicodeEncodeError on Chinese/emoji content in minimal
# containers where locale configuration may be missing and the default encoding is not UTF-8.
ENV LANG=C.UTF-8
ENV LC_ALL=C.UTF-8
ENV PYTHONIOENCODING=utf-8

# Vendor SDK distributions belong beside application source; machine licenses
# are excluded by the root .dockerignore.
COPY instrument-sdks ./instrument-sdks

# ── Stage 2: Dev ──────────────────────────────────────────────────────────────
# Retains compiler toolchain from builder so startup-time `uv sync` can build
# source distributions in development containers.
FROM builder AS dev

# Install Docker CLI (for DooD: allows starting sandbox containers via host Docker socket)
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker

EXPOSE 8001

CMD ["sh", "-c", "cd backend && PYTHONPATH=. uv run uvicorn app.gateway.app:app --host 0.0.0.0 --port 8001"]

# ── Stage 3: Runtime ──────────────────────────────────────────────────────────
# Clean image without build-essential — reduces size (~200 MB) and attack surface.
FROM ${RUNTIME_IMAGE}

ENV LANG=C.UTF-8
ENV LC_ALL=C.UTF-8
ENV PYTHONIOENCODING=utf-8

# Install the Ubuntu runtime dependencies needed by the copied CPython 3.12
# distribution and the Linux instrument SDKs.
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    apt-get -o Acquire::Retries=3 update \
    && apt-get -o Acquire::Retries=3 install -y --no-install-recommends \
      ca-certificates \
      libstdc++6 \
      openssl \
      python3 \
    && rm -rf /var/lib/apt/lists/*

# The locked backend environment was built with the official CPython 3.12
# image. CPython built against an older glibc remains compatible with this
# newer runtime; copy it with /usr/local so the venv interpreter and native
# extensions keep the exact Python ABI used during uv sync.
COPY --from=builder /usr/local /usr/local
RUN printf '%s\n' /usr/local/lib > /etc/ld.so.conf.d/python-local.conf \
    && ldconfig

# Copy Node.js runtime from builder (provides npx for MCP servers)
COPY --from=builder /usr/bin/node /usr/bin/node
COPY --from=builder /usr/lib/node_modules /usr/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/bin/npx

# Install Docker CLI (for DooD: allows starting sandbox containers via host Docker socket)
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker

# Install uv (source image overridable via UV_IMAGE build arg)
COPY --from=uv-source /uv /uvx /usr/local/bin/

# Set working directory
WORKDIR /app

# Copy backend with pre-built virtualenv from builder
COPY --from=builder /app/backend /app/backend
COPY scripts/import_ndt_standards.py ./scripts/import_ndt_standards.py
# Copy project-shipped agent templates into the final runtime image
COPY --from=builder /app/configs ./configs
COPY --from=builder /app/instrument-sdks ./instrument-sdks
RUN chmod 0555 /app/instrument-sdks/telegraphpole/linux/demo /app/instrument-sdks/iae/linux/ndt-iae \
    && chmod 0444 /app/instrument-sdks/telegraphpole/linux/libTelegraphPole.so /app/instrument-sdks/iae/linux/libIAE_Ana.so.1 \
    && sdk_dir=/app/instrument-sdks/telegraphpole/linux \
    && dependency_report="$(LD_LIBRARY_PATH="$sdk_dir" ldd "$sdk_dir/demo" 2>&1; LD_LIBRARY_PATH="$sdk_dir" ldd "$sdk_dir/libTelegraphPole.so" 2>&1)" \
    && printf '%s\n' "$dependency_report" \
    && ! printf '%s\n' "$dependency_report" | grep -F 'not found' \
    && iae_runner=/app/instrument-sdks/iae/linux/ndt-iae \
    && iae_dependencies="$(ldd "$iae_runner" 2>&1)" \
    && printf '%s\n' "$iae_dependencies" \
    && ! printf '%s\n' "$iae_dependencies" | grep -F 'not found'
# Expose Gateway API port.
EXPOSE 8001

# Default command (can be overridden in docker-compose)
CMD ["sh", "-c", "cd backend && PYTHONPATH=. uv run --no-sync uvicorn app.gateway.app:app --host 0.0.0.0 --port 8001"]
