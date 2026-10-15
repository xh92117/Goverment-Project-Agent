#!/usr/bin/env bash
#
# deploy.sh - Build, start, or stop Agent Base production services
#
# Commands:
#   deploy.sh                    — build + start
#   deploy.sh build              — build all images (mode-agnostic)
#   deploy.sh start              — start from pre-built images
#   deploy.sh down               — stop and remove containers
#
# Sandbox mode (local / aio / provisioner) is auto-detected from config.yaml.
#
# Examples:
#   deploy.sh                    # build + start
#   deploy.sh build              # build all images
#   deploy.sh start              # start pre-built images
#   deploy.sh down               # stop and remove containers
#
# Must be run from the repo root directory.

set -e

case "${1:-}" in
    build|start|down)
        CMD="$1"
        if [ -n "${2:-}" ]; then
            echo "Unknown argument: $2"
            echo "Usage: deploy.sh [build|start|down]"
            exit 1
        fi
        ;;
    "")
        CMD=""
        ;;
    *)
        echo "Unknown argument: $1"
        echo "Usage: deploy.sh [build|start|down]"
        exit 1
        ;;
esac

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

DOCKER_DIR="$REPO_ROOT/docker"
COMPOSE_CMD=(docker compose -p ndt-agent -f "$DOCKER_DIR/docker-compose.yaml")

# ── Colors ────────────────────────────────────────────────────────────────────

GREEN='\033[0;32m'
BLUE='\033[0;34m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

# ── AGENT_BASE_HOME ───────────────────────────────────────────────────────────

if [ -z "$AGENT_BASE_HOME" ] && [ -z "$DEER_FLOW_HOME" ]; then
    export AGENT_BASE_HOME="$REPO_ROOT/backend/.agent-base"
fi
if [ -z "$AGENT_BASE_HOME" ]; then
    export AGENT_BASE_HOME="$DEER_FLOW_HOME"
fi
echo -e "${BLUE}AGENT_BASE_HOME=$AGENT_BASE_HOME${NC}"
mkdir -p "$AGENT_BASE_HOME"

# ── AGENT_BASE_REPO_ROOT (for skills host path in DooD) ──────────────────────

export AGENT_BASE_REPO_ROOT="${AGENT_BASE_REPO_ROOT:-${DEER_FLOW_REPO_ROOT:-$REPO_ROOT}}"

# ── config.yaml ───────────────────────────────────────────────────────────────

if [ -z "$AGENT_BASE_CONFIG_PATH" ] && [ -z "$DEER_FLOW_CONFIG_PATH" ]; then
    export AGENT_BASE_CONFIG_PATH="$REPO_ROOT/config.yaml"
fi
if [ -z "$AGENT_BASE_CONFIG_PATH" ]; then
    export AGENT_BASE_CONFIG_PATH="$DEER_FLOW_CONFIG_PATH"
fi

if  [ "$CMD" != "down" ] && [ ! -f "$AGENT_BASE_CONFIG_PATH" ]; then
    # Try to seed from repo (config.example.yaml is the canonical template)
    if [ -f "$REPO_ROOT/config.example.yaml" ]; then
        cp "$REPO_ROOT/config.example.yaml" "$AGENT_BASE_CONFIG_PATH"
        echo -e "${GREEN}✓ Seeded config.example.yaml → $AGENT_BASE_CONFIG_PATH${NC}"
        echo -e "${YELLOW}⚠ config.yaml was seeded from the example template.${NC}"
        echo "  Run 'make setup' to generate a minimal config, or edit $AGENT_BASE_CONFIG_PATH manually before use."
    else
        echo -e "${RED}✗ No config.yaml found.${NC}"
        echo "  Run 'make setup' from the repo root (recommended),"
        echo "  or 'make config' for the full template, then set the required model API keys."
        exit 1
    fi
else
    echo -e "${GREEN}✓ config.yaml: $AGENT_BASE_CONFIG_PATH${NC}"
fi

if [ "$CMD" != "down" ] && [ ! -w "$AGENT_BASE_CONFIG_PATH" ]; then
    echo -e "${RED}✗ config.yaml is not writable: $AGENT_BASE_CONFIG_PATH${NC}" >&2
    echo "  The Gateway admin settings APIs persist model and parser selections to this file." >&2
    echo "  Grant the deployment user write access before starting the stack." >&2
    exit 1
fi

# ── extensions_config.json ───────────────────────────────────────────────────

if [ -z "$AGENT_BASE_EXTENSIONS_CONFIG_PATH" ] && [ -z "$DEER_FLOW_EXTENSIONS_CONFIG_PATH" ]; then
    export AGENT_BASE_EXTENSIONS_CONFIG_PATH="$REPO_ROOT/extensions_config.json"
fi
if [ -z "$AGENT_BASE_EXTENSIONS_CONFIG_PATH" ]; then
    export AGENT_BASE_EXTENSIONS_CONFIG_PATH="$DEER_FLOW_EXTENSIONS_CONFIG_PATH"
fi

if [ ! -f "$AGENT_BASE_EXTENSIONS_CONFIG_PATH" ]; then
    if [ -f "$REPO_ROOT/extensions_config.json" ]; then
        cp "$REPO_ROOT/extensions_config.json" "$AGENT_BASE_EXTENSIONS_CONFIG_PATH"
        echo -e "${GREEN}✓ Seeded extensions_config.json → $AGENT_BASE_EXTENSIONS_CONFIG_PATH${NC}"
    else
        # Create a minimal empty config so the gateway doesn't fail on startup
        echo '{"mcpServers":{},"skills":{}}' > "$AGENT_BASE_EXTENSIONS_CONFIG_PATH"
        echo -e "${YELLOW}⚠ extensions_config.json not found, created empty config at $AGENT_BASE_EXTENSIONS_CONFIG_PATH${NC}"
    fi
else
    echo -e "${GREEN}✓ extensions_config.json: $AGENT_BASE_EXTENSIONS_CONFIG_PATH${NC}"
fi


# ── BETTER_AUTH_SECRET ───────────────────────────────────────────────────────
# Required by Next.js in production. Generated once and persisted so auth
# sessions survive container restarts.

_secret_file="$AGENT_BASE_HOME/.better-auth-secret"
if [ -z "$BETTER_AUTH_SECRET" ]; then
    if [ -f "$_secret_file" ]; then
        export BETTER_AUTH_SECRET
        BETTER_AUTH_SECRET="$(cat "$_secret_file")"
        echo -e "${GREEN}✓ BETTER_AUTH_SECRET loaded from $_secret_file${NC}"
    else
        export BETTER_AUTH_SECRET
        if command -v python3 > /dev/null 2>&1 && \
            BETTER_AUTH_SECRET="$(python3 -c 'import sys; sys.version_info >= (3, 6) or sys.exit(1); import secrets; print(secrets.token_hex(32))' 2>/dev/null)"; then
            true
        elif command -v python > /dev/null 2>&1 && \
            BETTER_AUTH_SECRET="$(python -c 'import sys; sys.version_info >= (3, 6) or sys.exit(1); import secrets; print(secrets.token_hex(32))' 2>/dev/null)"; then
            true
        elif command -v openssl > /dev/null 2>&1 && \
            BETTER_AUTH_SECRET="$(openssl rand -hex 32)"; then
            true
        else
            echo -e "${RED}✗ Cannot generate BETTER_AUTH_SECRET: python3, python, and openssl are all unavailable.${NC}" >&2
            echo -e "${RED}  Set BETTER_AUTH_SECRET manually before running make up.${NC}" >&2
            exit 1
        fi
        echo "$BETTER_AUTH_SECRET" > "$_secret_file"
        chmod 600 "$_secret_file"
        echo -e "${GREEN}✓ BETTER_AUTH_SECRET generated → $_secret_file${NC}"
    fi
fi

# ── AGENT_BASE_INTERNAL_AUTH_TOKEN ───────────────────────────────────────────
# Shared by all Gateway workers so channel workers can call internal Gateway
# APIs even when the request is handled by a different Uvicorn worker.

_internal_auth_token_file="$AGENT_BASE_HOME/.internal-auth-token"
if [ -z "$AGENT_BASE_INTERNAL_AUTH_TOKEN" ]; then
    AGENT_BASE_INTERNAL_AUTH_TOKEN="${DEER_FLOW_INTERNAL_AUTH_TOKEN:-}"
fi
if  [ "$CMD" != "down" ] && [ -z "$AGENT_BASE_INTERNAL_AUTH_TOKEN" ]; then
    if [ -f "$_internal_auth_token_file" ]; then
        export AGENT_BASE_INTERNAL_AUTH_TOKEN
        AGENT_BASE_INTERNAL_AUTH_TOKEN="$(cat "$_internal_auth_token_file")"
        echo -e "${GREEN}✓ AGENT_BASE_INTERNAL_AUTH_TOKEN loaded from $_internal_auth_token_file${NC}"
    else
        export AGENT_BASE_INTERNAL_AUTH_TOKEN
        if command -v python3 > /dev/null 2>&1 && \
            AGENT_BASE_INTERNAL_AUTH_TOKEN="$(python3 -c 'import sys; sys.version_info >= (3, 6) or sys.exit(1); import secrets; print(secrets.token_urlsafe(32))' 2>/dev/null)"; then
            true
        elif command -v python > /dev/null 2>&1 && \
            AGENT_BASE_INTERNAL_AUTH_TOKEN="$(python -c 'import sys; sys.version_info >= (3, 6) or sys.exit(1); import secrets; print(secrets.token_urlsafe(32))' 2>/dev/null)"; then
            true
        elif command -v openssl > /dev/null 2>&1 && \
            AGENT_BASE_INTERNAL_AUTH_TOKEN="$(openssl rand -hex 32)"; then
            true
        else
            echo -e "${RED}✗ Cannot generate AGENT_BASE_INTERNAL_AUTH_TOKEN: python3, python, and openssl are all unavailable.${NC}" >&2
            echo -e "${RED}  Set AGENT_BASE_INTERNAL_AUTH_TOKEN manually before running make up.${NC}" >&2
            exit 1
        fi
        echo "$AGENT_BASE_INTERNAL_AUTH_TOKEN" > "$_internal_auth_token_file"
        chmod 600 "$_internal_auth_token_file"
        echo -e "${GREEN}✓ AGENT_BASE_INTERNAL_AUTH_TOKEN generated → $_internal_auth_token_file${NC}"
    fi
fi
export AGENT_BASE_INTERNAL_AUTH_TOKEN
if [ "$CMD" != "down" ] && [[ -z "${AGENT_BASE_INTERNAL_AUTH_TOKEN//[[:space:]]/}" ]]; then
    echo "AGENT_BASE_INTERNAL_AUTH_TOKEN is empty: $_internal_auth_token_file. Set a stable internal service token explicitly." >&2
    exit 1
fi

# ── detect_sandbox_mode ───────────────────────────────────────────────────────

detect_sandbox_mode() {
    local sandbox_use=""
    local provisioner_url=""

    [ -f "$AGENT_BASE_CONFIG_PATH" ] || { echo "local"; return; }

    sandbox_use=$(awk '
        /^[[:space:]]*sandbox:[[:space:]]*$/ { in_sandbox=1; next }
        in_sandbox && /^[^[:space:]#]/ { in_sandbox=0 }
        in_sandbox && /^[[:space:]]*use:[[:space:]]*/ {
            line=$0; sub(/^[[:space:]]*use:[[:space:]]*/, "", line); print line; exit
        }
    ' "$AGENT_BASE_CONFIG_PATH")

    provisioner_url=$(awk '
        /^[[:space:]]*sandbox:[[:space:]]*$/ { in_sandbox=1; next }
        in_sandbox && /^[^[:space:]#]/ { in_sandbox=0 }
        in_sandbox && /^[[:space:]]*provisioner_url:[[:space:]]*/ {
            line=$0; sub(/^[[:space:]]*provisioner_url:[[:space:]]*/, "", line); print line; exit
        }
    ' "$AGENT_BASE_CONFIG_PATH")

    if [[ "$sandbox_use" == *"deerflow.community.aio_sandbox:AioSandboxProvider"* ]]; then
        if [ -n "$provisioner_url" ]; then
            echo "provisioner"
        else
            echo "aio"
        fi
    else
        echo "local"
    fi
}

# ── down ──────────────────────────────────────────────────────────────────────

if [ "$CMD" = "down" ]; then
    # Set minimal env var defaults so docker compose can parse the file without
    # warning about unset variables that appear in volume specs.
    export AGENT_BASE_HOME="${AGENT_BASE_HOME:-$REPO_ROOT/backend/.agent-base}"
    export AGENT_BASE_CONFIG_PATH="${AGENT_BASE_CONFIG_PATH:-$AGENT_BASE_HOME/config.yaml}"
    export AGENT_BASE_EXTENSIONS_CONFIG_PATH="${AGENT_BASE_EXTENSIONS_CONFIG_PATH:-$AGENT_BASE_HOME/extensions_config.json}"
    export AGENT_BASE_DOCKER_SOCKET="${AGENT_BASE_DOCKER_SOCKET:-${DEER_FLOW_DOCKER_SOCKET:-/var/run/docker.sock}}"
    export AGENT_BASE_REPO_ROOT="${AGENT_BASE_REPO_ROOT:-${DEER_FLOW_REPO_ROOT:-$REPO_ROOT}}"
    export BETTER_AUTH_SECRET="${BETTER_AUTH_SECRET:-placeholder}"
    export AGENT_BASE_INTERNAL_AUTH_TOKEN="${AGENT_BASE_INTERNAL_AUTH_TOKEN:-placeholder}"
    "${COMPOSE_CMD[@]}" down
    exit 0
fi

# ── build ────────────────────────────────────────────────────────────────────
# Build produces mode-agnostic images. No --gateway or sandbox detection needed.

if [ "$CMD" = "build" ]; then
    echo "=========================================="
    echo "  Agent Base - Building Images"
    echo "=========================================="
    echo ""

    # Docker socket is needed for compose to parse volume specs
    if [ -z "$AGENT_BASE_DOCKER_SOCKET" ] && [ -z "$DEER_FLOW_DOCKER_SOCKET" ]; then
        export AGENT_BASE_DOCKER_SOCKET="/var/run/docker.sock"
    fi
    if [ -z "$AGENT_BASE_DOCKER_SOCKET" ]; then
        export AGENT_BASE_DOCKER_SOCKET="$DEER_FLOW_DOCKER_SOCKET"
    fi

    "${COMPOSE_CMD[@]}" build

    echo ""
    echo "=========================================="
    echo "  ✓ Images built successfully"
    echo "=========================================="
    echo ""
    echo "  Next: deploy.sh start"
    echo ""
    exit 0
fi

# ── Banner ────────────────────────────────────────────────────────────────────

echo "=========================================="
echo "  Agent Base Production Deployment"
echo "=========================================="
echo ""

# ── Detect runtime configuration ────────────────────────────────────────────
# Only needed for start / up — determines whether provisioner is launched.

sandbox_mode="$(detect_sandbox_mode)"
echo -e "${BLUE}Sandbox mode: $sandbox_mode${NC}"

echo -e "${BLUE}Runtime: Gateway embedded agent runtime${NC}"

services="frontend gateway nginx"

if [ "$sandbox_mode" = "provisioner" ]; then
    services="$services provisioner"
fi

# ── AGENT_BASE_DOCKER_SOCKET ─────────────────────────────────────────────────

if [ -z "$AGENT_BASE_DOCKER_SOCKET" ] && [ -z "$DEER_FLOW_DOCKER_SOCKET" ]; then
    export AGENT_BASE_DOCKER_SOCKET="/var/run/docker.sock"
fi
if [ -z "$AGENT_BASE_DOCKER_SOCKET" ]; then
    export AGENT_BASE_DOCKER_SOCKET="$DEER_FLOW_DOCKER_SOCKET"
fi

if [ "$sandbox_mode" != "local" ]; then
    if [ ! -S "$AGENT_BASE_DOCKER_SOCKET" ]; then
        echo -e "${RED}⚠ Docker socket not found at $AGENT_BASE_DOCKER_SOCKET${NC}"
        echo "  AioSandboxProvider (DooD) will not work."
        exit 1
    else
        echo -e "${GREEN}✓ Docker socket: $AGENT_BASE_DOCKER_SOCKET${NC}"
    fi
fi

echo ""

# ── Start / Up ───────────────────────────────────────────────────────────────

if [ "$CMD" = "start" ]; then
    echo "Starting containers (no rebuild)..."
    echo ""
    # shellcheck disable=SC2086
    "${COMPOSE_CMD[@]}" up -d --remove-orphans $services
else
    # Default: build + start
    echo "Building images and starting containers..."
    echo ""
    # shellcheck disable=SC2086
    "${COMPOSE_CMD[@]}" up --build -d --remove-orphans $services
fi

echo ""
echo "=========================================="
echo "  Agent Base is running!"
echo "=========================================="
echo ""
echo "  🌐 Application: http://localhost:${PORT:-2026}"
echo "  📡 API Gateway: http://localhost:${PORT:-2026}/api/*"
echo "  🤖 Runtime:     Gateway embedded"
echo "  API:            /api/langgraph/* → Gateway"
echo ""
echo "  Manage:"
echo "    make down        — stop and remove containers"
echo "    make docker-logs — view logs"
echo ""

