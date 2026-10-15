#!/usr/bin/env bash
# Build a verified, separate config release. Activation is an explicit deployment step.
# Pass --output-dir <new-directory>, --config <file>, or explicit legacy --in-place.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONFIG="${AGENT_BASE_CONFIG_PATH:-${DEER_FLOW_CONFIG_PATH:-}}"
if [ -z "$CONFIG" ]; then
    if [ -f "$REPO_ROOT/backend/config.yaml" ]; then
        CONFIG="$REPO_ROOT/backend/config.yaml"
    elif [ -f "$REPO_ROOT/config.yaml" ]; then
        CONFIG="$REPO_ROOT/config.yaml"
    fi
fi

EXAMPLE="$REPO_ROOT/config.example.yaml"
PROJECT="$REPO_ROOT/backend"
if command -v cygpath >/dev/null 2>&1; then
    [ -z "$CONFIG" ] || CONFIG="$(cygpath -w "$CONFIG")"
    EXAMPLE="$(cygpath -w "$EXAMPLE")"
    PROJECT="$(cygpath -w "$PROJECT")"
    SCRIPT="$(cygpath -w "$REPO_ROOT/scripts/config_release.py")"
else
    SCRIPT="$REPO_ROOT/scripts/config_release.py"
fi
ARGS=(build --operation upgrade --example "$EXAMPLE")
[ -z "$CONFIG" ] || ARGS+=(--config "$CONFIG")
# --project selects dependencies without changing the caller's working directory;
# relative input/example/output paths retain their command-line meaning.
exec uv run --project "$PROJECT" --locked --no-env-file python "$SCRIPT" "${ARGS[@]}" "$@"
