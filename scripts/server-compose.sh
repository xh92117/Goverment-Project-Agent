#!/usr/bin/env bash
# Stable Docker Compose entry point for the dedicated Linux server.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
COMPOSE_FILE="$REPO_ROOT/docker/docker-compose.server.yaml"
SERVER_STATE_ROOT="${AGENT_BASE_SERVER_STATE_ROOT:-/srv/agent-base}"

if ! command -v docker >/dev/null 2>&1; then
    echo "Docker is required." >&2
    exit 1
fi

if [ ! -f "$REPO_ROOT/.env" ]; then
    echo "Missing $REPO_ROOT/.env" >&2
    exit 1
fi
if [ ! -f "$REPO_ROOT/frontend/.env" ]; then
    echo "Missing $REPO_ROOT/frontend/.env" >&2
    exit 1
fi

env_file_path() {
    local key="$1"
    local line value
    line="$(grep -m 1 -E "^[[:space:]]*(export[[:space:]]+)?${key}=" "$REPO_ROOT/.env" || true)"
    value="${line#*=}"
    value="${value%$'\r'}"
    if [[ "$value" == \"*\" || "$value" == \'*\' ]]; then
        value="${value:1:${#value}-2}"
    fi
    printf '%s' "$value"
}

# Production storage paths are deployment-managed; shell overrides remain explicit.
export AGENT_BASE_HOME="${AGENT_BASE_HOME:-$(env_file_path AGENT_BASE_HOME)}"
export AGENT_BASE_HOME="${AGENT_BASE_HOME:-$SERVER_STATE_ROOT/data}"
export AGENT_BASE_KNOWLEDGE_ROOT="${AGENT_BASE_KNOWLEDGE_ROOT:-$(env_file_path AGENT_BASE_KNOWLEDGE_ROOT)}"
export AGENT_BASE_KNOWLEDGE_ROOT="${AGENT_BASE_KNOWLEDGE_ROOT:-$SERVER_STATE_ROOT/public-knowledge}"
export AGENT_BASE_CONFIG_PATH="${AGENT_BASE_CONFIG_PATH:-$REPO_ROOT/config.yaml}"
export AGENT_BASE_EXTENSIONS_CONFIG_PATH="${AGENT_BASE_EXTENSIONS_CONFIG_PATH:-$REPO_ROOT/extensions_config.json}"
export AGENT_BASE_SETTINGS_ENV_HOST_PATH="${AGENT_BASE_SETTINGS_ENV_HOST_PATH:-$(env_file_path AGENT_BASE_SETTINGS_ENV_HOST_PATH)}"
export AGENT_BASE_SETTINGS_ENV_HOST_PATH="${AGENT_BASE_SETTINGS_ENV_HOST_PATH:-$SERVER_STATE_ROOT/settings.env}"
export AGENT_BASE_REPO_ROOT="$REPO_ROOT"
export SKILLS_PVC_NAME="${SKILLS_PVC_NAME:-$(env_file_path SKILLS_PVC_NAME)}"
export USERDATA_PVC_NAME="${USERDATA_PVC_NAME:-$(env_file_path USERDATA_PVC_NAME)}"
export NDT_TELEGRAPHPOLE_LINUX_LICENSE_PATH="${NDT_TELEGRAPHPOLE_LINUX_LICENSE_PATH:-$REPO_ROOT/instrument-sdks/telegraphpole/linux/TelegraphPole.lic}"

for required_file in "$AGENT_BASE_CONFIG_PATH" "$AGENT_BASE_EXTENSIONS_CONFIG_PATH"; do
    if [ ! -f "$required_file" ]; then
        echo "Missing required deployment file: $required_file" >&2
        exit 1
    fi
done
if [ ! -f "$NDT_TELEGRAPHPOLE_LINUX_LICENSE_PATH" ]; then
    echo "Missing Linux TelegraphPole license: $NDT_TELEGRAPHPOLE_LINUX_LICENSE_PATH" >&2
    exit 1
fi

install -d -m 0750 "$AGENT_BASE_HOME" "$AGENT_BASE_KNOWLEDGE_ROOT"
install -d -m 0750 "$(dirname "$AGENT_BASE_SETTINGS_ENV_HOST_PATH")"
if [ ! -e "$AGENT_BASE_SETTINGS_ENV_HOST_PATH" ]; then
    (umask 077; : > "$AGENT_BASE_SETTINGS_ENV_HOST_PATH")
fi
if [ ! -f "$AGENT_BASE_SETTINGS_ENV_HOST_PATH" ]; then
    echo "Settings environment path must be an existing regular file." >&2
    exit 1
fi
chmod 600 "$AGENT_BASE_SETTINGS_ENV_HOST_PATH"

container_env_value() {
    local container_name="$1"
    local env_name="$2"
    local env_lines
    env_lines="$(docker inspect "$container_name" --format '{{range .Config.Env}}{{println .}}{{end}}' 2>/dev/null || true)"
    printf '%s\n' "$env_lines" | sed -n "s/^${env_name}=//p" | head -n 1
}

generate_secret() {
    if command -v openssl >/dev/null 2>&1; then
        openssl rand -hex 32
    elif command -v python3 >/dev/null 2>&1; then
        python3 -c 'import secrets; print(secrets.token_hex(32))'
    else
        echo "openssl or python3 is required to generate deployment secrets." >&2
        return 1
    fi
}

load_or_create_secret() {
    local env_name="$1"
    local secret_file="$2"
    local container_name="$3"
    local value="${!env_name:-}"

    # Persistent credentials must never follow links or silently rotate on damage.
    if { [ -e "$secret_file" ] || [ -L "$secret_file" ]; } && { [ ! -f "$secret_file" ] || [ -L "$secret_file" ] || [ ! -r "$secret_file" ]; }; then
        echo "$env_name secret file must be a readable regular file, not a link: $secret_file" >&2
        return 1
    fi
    if [ -z "$value" ]; then
        value="$(env_file_path "$env_name")"
    fi
    if [ -z "$value" ] && [ -e "$secret_file" ]; then
        value="$(<"$secret_file")"
        if [[ -z "${value//[[:space:]]/}" ]]; then
            echo "$env_name secret file must not be blank: $secret_file. Set $env_name explicitly." >&2
            return 1
        fi
    fi
    if [ -z "$value" ]; then
        value="$(container_env_value "$container_name" "$env_name")"
    fi
    if [ -z "$value" ]; then
        value="$(generate_secret)"
    fi
    if [[ -z "${value//[[:space:]]/}" ]]; then
        echo "$env_name must not be blank; configure a stable deployment secret." >&2
        return 1
    fi

    umask 077
    printf '%s\n' "$value" > "$secret_file"
    chmod 600 "$secret_file"
    printf -v "$env_name" '%s' "$value"
    export "$env_name"
}

load_or_create_secret "BETTER_AUTH_SECRET" "$AGENT_BASE_HOME/.better-auth-secret" "ndt-agent-frontend"
load_or_create_secret "AGENT_BASE_INTERNAL_AUTH_TOKEN" "$AGENT_BASE_HOME/.internal-auth-token" "ndt-agent-gateway"
load_or_create_secret "ADMIN_BOOTSTRAP_TOKEN" "$AGENT_BASE_HOME/.admin-bootstrap-token" "ndt-agent-gateway"
load_or_create_secret "PROVISIONER_AUTH_TOKEN" "$AGENT_BASE_HOME/.provisioner-auth-token" "ndt-agent-provisioner"

detect_sandbox_mode() {
    local sandbox_use=""
    local provisioner_url=""

    sandbox_use="$(awk '
        /^[[:space:]]*sandbox:[[:space:]]*$/ { in_sandbox=1; next }
        in_sandbox && /^[^[:space:]#]/ { in_sandbox=0 }
        in_sandbox && /^[[:space:]]*use:[[:space:]]*/ {
            line=$0; sub(/^[[:space:]]*use:[[:space:]]*/, "", line); print line; exit
        }
    ' "$AGENT_BASE_CONFIG_PATH")"

    provisioner_url="$(awk '
        /^[[:space:]]*sandbox:[[:space:]]*$/ { in_sandbox=1; next }
        in_sandbox && /^[^[:space:]#]/ { in_sandbox=0 }
        in_sandbox && /^[[:space:]]*provisioner_url:[[:space:]]*/ {
            line=$0; sub(/^[[:space:]]*provisioner_url:[[:space:]]*/, "", line); print line; exit
        }
    ' "$AGENT_BASE_CONFIG_PATH")"

    # Ignore YAML quotes/comments around an empty URL so local AIO cannot pass.
    provisioner_url="${provisioner_url%%#*}"
    provisioner_url="${provisioner_url//\"/}"
    provisioner_url="${provisioner_url//\'/}"
    provisioner_url="${provisioner_url//[[:space:]]/}"
    if [[ "$sandbox_use" == *":AioSandboxProvider"* ]] && [ -n "$provisioner_url" ] && [ "$provisioner_url" != "null" ] && [ "$provisioner_url" != "~" ]; then
        echo "provisioner"
    elif [[ "$sandbox_use" == *":AioSandboxProvider"* ]]; then
        echo "aio"
    else
        echo "local"
    fi
}

cd "$REPO_ROOT"
compose_command=(docker compose \
    --env-file "$REPO_ROOT/.env" \
    -p ndt-agent \
    -f "$COMPOSE_FILE")
compose_args=("$@")

if [ "${compose_args[0]:-}" = "up" ]; then
    sandbox_mode="$(detect_sandbox_mode)"
    if [ "$sandbox_mode" = "aio" ]; then
        echo "Production Gateway has no host Docker socket. Configure sandbox.provisioner_url before starting AIO sandbox mode." >&2
        exit 1
    fi
    has_explicit_service=false
    provisioner_requested=false
    for arg in "${compose_args[@]}"; do
        if [ "$arg" = "provisioner" ]; then
            provisioner_requested=true
        fi
        case "$arg" in
            nginx|frontend|gateway|worker|provisioner)
                has_explicit_service=true
                ;;
        esac
    done

    if [ "$sandbox_mode" = "provisioner" ] || [ "$provisioner_requested" = true ]; then
        if [ -z "$SKILLS_PVC_NAME" ] || [ -z "$USERDATA_PVC_NAME" ]; then
            echo "Production provisioner requires SKILLS_PVC_NAME and USERDATA_PVC_NAME. Create/populate the PVCs and configure their names before starting remote AIO mode." >&2
            exit 1
        fi
    fi

    if [ "$has_explicit_service" = false ]; then
        server_services=(frontend gateway worker nginx)
        if [ "$sandbox_mode" = "provisioner" ]; then
            server_services+=(provisioner)
        else
            # A provisioner left by an older deployment must not keep restarting
            # when the active sandbox mode does not use Kubernetes.
            "${compose_command[@]}" stop provisioner >/dev/null 2>&1 || true
        fi
        echo "Server sandbox mode: $sandbox_mode"
        compose_args+=("${server_services[@]}")
    fi
fi

exec "${compose_command[@]}" "${compose_args[@]}"
