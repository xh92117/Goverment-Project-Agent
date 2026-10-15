#!/usr/bin/env bash
# Exercise the production launcher with an isolated deployment and fake Docker.
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
fixture_parent="$(cd "${TMPDIR:-/tmp}" && pwd -P)"
fixture_root="$(mktemp -d "$fixture_parent/ndt-server-compose.XXXXXX")"
cleanup_fixture() {
    case "$fixture_root" in
        "$fixture_parent"/ndt-server-compose.*) rm -rf -- "$fixture_root" ;;
        *) echo 'Refusing cleanup outside the verified test directory.' >&2 ;;
    esac
}
trap cleanup_fixture EXIT
mkdir -p "$fixture_root/scripts" "$fixture_root/docker" "$fixture_root/frontend" "$fixture_root/bin"
cp "$repo_root/scripts/server-compose.sh" "$fixture_root/scripts/server-compose.sh"
cp "$repo_root/scripts/deploy.sh" "$fixture_root/scripts/deploy.sh"
printf '{}\n' > "$fixture_root/extensions_config.json"
: > "$fixture_root/.env"
: > "$fixture_root/frontend/.env"
: > "$fixture_root/license.lic"
printf 'sandbox:\n  use: deerflow.sandbox.local:LocalSandboxProvider\n' > "$fixture_root/config.yaml"
cat > "$fixture_root/bin/docker" <<'DOCKER'
#!/usr/bin/env bash
if [ "${1:-}" = "inspect" ]; then
    if [ -f "$FIXTURE_ROOT/container-env-$2" ]; then
        cat "$FIXTURE_ROOT/container-env-$2"
        exit 0
    fi
    exit 1
fi
printf '%s\n' "$*" >> "$FIXTURE_ROOT/docker-calls"
for name in ADMIN_BOOTSTRAP_TOKEN PROVISIONER_AUTH_TOKEN BETTER_AUTH_SECRET AGENT_BASE_INTERNAL_AUTH_TOKEN; do
    printf '%s\n' "${!name}" > "$FIXTURE_ROOT/captured-$name"
done
DOCKER
chmod +x "$fixture_root/bin/docker"
# Git Bash cannot apply Linux directory modes on this Windows host. Simulate
# only those two external permission commands; Linux runs use the real tools.
case "$(uname -s)" in
    MINGW*|MSYS*)
        cat > "$fixture_root/bin/install" <<'INSTALL'
#!/usr/bin/env bash
[ "$1" = '-d' ] && [ "$2" = '-m' ] && [ "$3" = '0750' ]
shift 3
mkdir -p "$@"
INSTALL
        cat > "$fixture_root/bin/chmod" <<'CHMOD'
#!/usr/bin/env bash
[ "$1" = '600' ]
shift
for file in "$@"; do [ -f "$file" ]; done
CHMOD
        chmod +x "$fixture_root/bin/install" "$fixture_root/bin/chmod"
        ;;
esac
export FIXTURE_ROOT="$fixture_root"
export PATH="$fixture_root/bin:$PATH"
export AGENT_BASE_SERVER_STATE_ROOT="$fixture_root/state"
export NDT_TELEGRAPHPOLE_LINUX_LICENSE_PATH="$fixture_root/license.lic"
unset AGENT_BASE_HOME AGENT_BASE_KNOWLEDGE_ROOT AGENT_BASE_CONFIG_PATH AGENT_BASE_EXTENSIONS_CONFIG_PATH AGENT_BASE_SETTINGS_ENV_HOST_PATH
unset ADMIN_BOOTSTRAP_TOKEN PROVISIONER_AUTH_TOKEN BETTER_AUTH_SECRET AGENT_BASE_INTERNAL_AUTH_TOKEN
unset SKILLS_PVC_NAME USERDATA_PVC_NAME

bash "$fixture_root/scripts/server-compose.sh" up -d > "$fixture_root/output"
for pair in 'ADMIN_BOOTSTRAP_TOKEN:.admin-bootstrap-token' 'PROVISIONER_AUTH_TOKEN:.provisioner-auth-token' 'AGENT_BASE_INTERNAL_AUTH_TOKEN:.internal-auth-token' 'BETTER_AUTH_SECRET:.better-auth-secret'; do
    name="${pair%%:*}"; file="${pair#*:}"
    [ "$(wc -c < "$fixture_root/state/data/$file" | tr -d ' ')" -eq 65 ]
    cmp "$fixture_root/state/data/$file" "$fixture_root/captured-$name"
    cp "$fixture_root/state/data/$file" "$fixture_root/first-$name"
    ! grep -qF -f "$fixture_root/state/data/$file" "$fixture_root/output" "$fixture_root/docker-calls"
done
[ -f "$fixture_root/state/settings.env" ]
grep -q 'frontend gateway worker nginx' "$fixture_root/docker-calls"
bash "$fixture_root/scripts/server-compose.sh" up -d > "$fixture_root/output"
cmp "$fixture_root/first-ADMIN_BOOTSTRAP_TOKEN" "$fixture_root/state/data/.admin-bootstrap-token"
cmp "$fixture_root/first-PROVISIONER_AUTH_TOKEN" "$fixture_root/state/data/.provisioner-auth-token"
cmp "$fixture_root/first-AGENT_BASE_INTERNAL_AUTH_TOKEN" "$fixture_root/state/data/.internal-auth-token"
cmp "$fixture_root/first-BETTER_AUTH_SECRET" "$fixture_root/state/data/.better-auth-secret"

# All four credentials share the same damage guard, without format migrations.
secret_pairs=('BETTER_AUTH_SECRET:.better-auth-secret' 'AGENT_BASE_INTERNAL_AUTH_TOKEN:.internal-auth-token' 'ADMIN_BOOTSTRAP_TOKEN:.admin-bootstrap-token' 'PROVISIONER_AUTH_TOKEN:.provisioner-auth-token')
for pair in "${secret_pairs[@]}"; do
    name="${pair%%:*}"; file="${pair#*:}"
    for blank_value in '' '   ' $'\n' $'\t\r\n'; do
        printf '%s' "$blank_value" > "$fixture_root/state/data/$file"
        printf '%s' "$blank_value" > "$fixture_root/expected-invalid-secret"
        cp "$fixture_root/docker-calls" "$fixture_root/expected-docker-calls"
        if bash "$fixture_root/scripts/server-compose.sh" up -d > "$fixture_root/output" 2>&1; then
            echo "A blank $name file should fail before starting services." >&2
            exit 1
        fi
        grep -q "$name secret file must not be blank" "$fixture_root/output"
        cmp "$fixture_root/state/data/$file" "$fixture_root/expected-invalid-secret"
        cmp "$fixture_root/docker-calls" "$fixture_root/expected-docker-calls"
    done
    # A directory must not be replaced, even with an explicit rotation value.
    rm -- "$fixture_root/state/data/$file"
    mkdir "$fixture_root/state/data/$file"
    if env "$name=operator-override" bash "$fixture_root/scripts/server-compose.sh" up -d > "$fixture_root/output" 2>&1; then
        echo "A non-regular $name path should fail." >&2
        exit 1
    fi
    grep -q "$name secret file must be a readable regular file" "$fixture_root/output"
    [ -d "$fixture_root/state/data/$file" ]
    cmp "$fixture_root/docker-calls" "$fixture_root/expected-docker-calls"
    rmdir "$fixture_root/state/data/$file"
    # Symlinks are meaningful POSIX deployment checks; Git Bash models links differently.
    case "$(uname -s)" in
        MINGW*|MSYS*) ;;
        *)
            printf 'fixture-link-target\n' > "$fixture_root/link-target"
            ln -s "$fixture_root/link-target" "$fixture_root/state/data/$file"
            if env "$name=operator-override" bash "$fixture_root/scripts/server-compose.sh" up -d > "$fixture_root/output" 2>&1; then
                echo "A linked $name path should fail." >&2
                exit 1
            fi
            [ "$(cat "$fixture_root/link-target")" = 'fixture-link-target' ]
            [ -L "$fixture_root/state/data/$file" ]
            cmp "$fixture_root/docker-calls" "$fixture_root/expected-docker-calls"
            rm -- "$fixture_root/state/data/$file"
            ;;
    esac
    cp "$fixture_root/first-$name" "$fixture_root/state/data/$file"
    # Higher-precedence blank input must not fall back to a valid saved token.
    for source in shell host; do
        cp "$fixture_root/docker-calls" "$fixture_root/expected-docker-calls"
        if [ "$source" = 'host' ]; then
            printf '%s="   "\n' "$name" > "$fixture_root/.env"
            if bash "$fixture_root/scripts/server-compose.sh" up -d > "$fixture_root/output" 2>&1; then
                echo "A blank host $name should fail." >&2
                exit 1
            fi
            : > "$fixture_root/.env"
        elif env "$name=   " bash "$fixture_root/scripts/server-compose.sh" up -d > "$fixture_root/output" 2>&1; then
            echo "A blank shell $name should fail." >&2
            exit 1
        fi
        grep -q "$name must not be blank" "$fixture_root/output"
        cmp "$fixture_root/first-$name" "$fixture_root/state/data/$file"
        cmp "$fixture_root/docker-calls" "$fixture_root/expected-docker-calls"
    done
    # An unusable old-container value cannot be persisted as a new credential.
    case "$name" in
        BETTER_AUTH_SECRET) container='ndt-agent-frontend' ;;
        PROVISIONER_AUTH_TOKEN) container='ndt-agent-provisioner' ;;
        *) container='ndt-agent-gateway' ;;
    esac
    rm -- "$fixture_root/state/data/$file"
    printf '%s=   \n' "$name" > "$fixture_root/container-env-$container"
    if bash "$fixture_root/scripts/server-compose.sh" up -d > "$fixture_root/output" 2>&1; then
        echo "A blank container $name should fail." >&2
        exit 1
    fi
    grep -q "$name must not be blank" "$fixture_root/output"
    [ ! -e "$fixture_root/state/data/$file" ]
    cmp "$fixture_root/docker-calls" "$fixture_root/expected-docker-calls"
    rm -- "$fixture_root/container-env-$container"
    cp "$fixture_root/first-$name" "$fixture_root/state/data/$file"
    # Explicit valid values permit an operator to repair a damaged regular file.
    : > "$fixture_root/state/data/$file"
    printf '%s=host-repair-%s\n' "$name" "$name" > "$fixture_root/.env"
    env "$name=shell-repair-$name" bash "$fixture_root/scripts/server-compose.sh" up -d > "$fixture_root/output" 2>&1
    [ "$(cat "$fixture_root/state/data/$file")" = "shell-repair-$name" ]
    cmp "$fixture_root/state/data/$file" "$fixture_root/captured-$name"
    ! grep -q "shell-repair-$name" "$fixture_root/output" "$fixture_root/docker-calls"
    : > "$fixture_root/state/data/$file"
    bash "$fixture_root/scripts/server-compose.sh" up -d > "$fixture_root/output" 2>&1
    [ "$(cat "$fixture_root/state/data/$file")" = "host-repair-$name" ]
    : > "$fixture_root/.env"
    cp "$fixture_root/first-$name" "$fixture_root/state/data/$file"
done

# Reuse arbitrary historical values from the existing container, without generation.
printf 'BETTER_AUTH_SECRET=legacy-auth!=\n' > "$fixture_root/container-env-ndt-agent-frontend"
printf 'AGENT_BASE_INTERNAL_AUTH_TOKEN=legacy-internal!=\nADMIN_BOOTSTRAP_TOKEN=legacy-bootstrap!=\n' > "$fixture_root/container-env-ndt-agent-gateway"
printf 'PROVISIONER_AUTH_TOKEN=legacy-provisioner!=\n' > "$fixture_root/container-env-ndt-agent-provisioner"
for pair in "${secret_pairs[@]}"; do rm -- "$fixture_root/state/data/${pair#*:}"; done
bash "$fixture_root/scripts/server-compose.sh" up -d > "$fixture_root/output" 2>&1
for pair in "${secret_pairs[@]}"; do
    name="${pair%%:*}"; file="${pair#*:}"
    case "$name" in
        BETTER_AUTH_SECRET) expected='legacy-auth!=' ;;
        AGENT_BASE_INTERNAL_AUTH_TOKEN) expected='legacy-internal!=' ;;
        ADMIN_BOOTSTRAP_TOKEN) expected='legacy-bootstrap!=' ;;
        PROVISIONER_AUTH_TOKEN) expected='legacy-provisioner!=' ;;
    esac
    [ "$(cat "$fixture_root/state/data/$file")" = "$expected" ]
    cmp "$fixture_root/state/data/$file" "$fixture_root/captured-$name"
    ! grep -qF "$expected" "$fixture_root/output" "$fixture_root/docker-calls"
done
rm -- "$fixture_root"/container-env-*

# Only the generator lookup is hidden; the actual launcher still runs in its own
# process. Reused credentials do not require a generation capability.
without_secret_generators() (
    command() {
        if [ "${1:-}" = '-v' ] && { [ "${2:-}" = 'openssl' ] || [ "${2:-}" = 'python3' ]; }; then return 1; fi
        builtin command "$@"
    }
    export -f command
    bash "$fixture_root/scripts/server-compose.sh" up -d
)
without_secret_generators > "$fixture_root/output" 2>&1
for pair in "${secret_pairs[@]}"; do
    name="${pair%%:*}"; file="${pair#*:}"
    cmp "$fixture_root/state/data/$file" "$fixture_root/captured-$name"
done
# Capability absence must fail without persisting an empty credential.
rm -- "$fixture_root/state/data/.provisioner-auth-token"
cp "$fixture_root/docker-calls" "$fixture_root/expected-docker-calls"
if without_secret_generators > "$fixture_root/output" 2>&1; then
    echo 'A missing secret generator should fail before starting services.' >&2
    exit 1
fi
grep -q 'openssl or python3 is required' "$fixture_root/output"
[ ! -e "$fixture_root/state/data/.provisioner-auth-token" ]
cmp "$fixture_root/docker-calls" "$fixture_root/expected-docker-calls"
cp "$fixture_root/first-PROVISIONER_AUTH_TOKEN" "$fixture_root/state/data/.provisioner-auth-token"

# Host configuration wins; the writable settings file never supplies controls.
printf 'ADMIN_BOOTSTRAP_TOKEN=explicit-host-bootstrap\nPROVISIONER_AUTH_TOKEN=explicit-host-provisioner\nAGENT_BASE_INTERNAL_AUTH_TOKEN=explicit-host-internal\n' > "$fixture_root/.env"
printf 'ADMIN_BOOTSTRAP_TOKEN=attacker\nAGENT_BASE_HOME=/\nAGENT_BASE_INTERNAL_AUTH_TOKEN=attacker\n' > "$fixture_root/state/settings.env"
bash "$fixture_root/scripts/server-compose.sh" up -d > "$fixture_root/output"
[ "$(cat "$fixture_root/captured-ADMIN_BOOTSTRAP_TOKEN")" = 'explicit-host-bootstrap' ]
[ "$(cat "$fixture_root/captured-PROVISIONER_AUTH_TOKEN")" = 'explicit-host-provisioner' ]
[ "$(cat "$fixture_root/captured-AGENT_BASE_INTERNAL_AUTH_TOKEN")" = 'explicit-host-internal' ]
cmp "$fixture_root/captured-AGENT_BASE_INTERNAL_AUTH_TOKEN" "$fixture_root/state/data/.internal-auth-token"
! grep -q 'explicit-host-internal' "$fixture_root/output" "$fixture_root/docker-calls"
[ ! -f "$fixture_root/state/.admin-bootstrap-token" ]

for empty_url in '' '  provisioner_url: ""' '  provisioner_url: null'; do
    printf 'sandbox:\n  use: deerflow.community.aio_sandbox:AioSandboxProvider\n%s\n' "$empty_url" > "$fixture_root/config.yaml"
    if bash "$fixture_root/scripts/server-compose.sh" up -d gateway > "$fixture_root/output" 2>&1; then
        echo 'Local AIO should fail before starting production services.' >&2
        exit 1
    fi
    grep -q 'Configure sandbox.provisioner_url' "$fixture_root/output"
done
printf 'sandbox:\n  use: deerflow.community.aio_sandbox:AioSandboxProvider\n  provisioner_url: http://provisioner:8002\n' > "$fixture_root/config.yaml"
if bash "$fixture_root/scripts/server-compose.sh" up -d > "$fixture_root/output" 2>&1; then
    echo 'Production remote AIO should require PVCs before starting services.' >&2
    exit 1
fi
grep -q 'requires SKILLS_PVC_NAME and USERDATA_PVC_NAME' "$fixture_root/output"
printf 'SKILLS_PVC_NAME=fixture-skills\nUSERDATA_PVC_NAME=fixture-userdata\n' >> "$fixture_root/.env"
bash "$fixture_root/scripts/server-compose.sh" up -d > "$fixture_root/output"
tail -n 1 "$fixture_root/docker-calls" | grep -q 'frontend gateway worker nginx provisioner'

# The legacy production entry also shares a persistent token across restarts.
export AGENT_BASE_HOME="$fixture_root/legacy-runtime"
export AGENT_BASE_CONFIG_PATH="$fixture_root/config.yaml"
export AGENT_BASE_EXTENSIONS_CONFIG_PATH="$fixture_root/extensions_config.json"
unset AGENT_BASE_INTERNAL_AUTH_TOKEN DEER_FLOW_INTERNAL_AUTH_TOKEN BETTER_AUTH_SECRET
printf 'sandbox:\n  use: deerflow.sandbox.local:LocalSandboxProvider\n' > "$fixture_root/config.yaml"
bash "$fixture_root/scripts/deploy.sh" start > "$fixture_root/output"
cmp "$AGENT_BASE_HOME/.internal-auth-token" "$fixture_root/captured-AGENT_BASE_INTERNAL_AUTH_TOKEN"
cp "$AGENT_BASE_HOME/.internal-auth-token" "$fixture_root/legacy-first-internal"
! grep -qF -f "$AGENT_BASE_HOME/.internal-auth-token" "$fixture_root/output" "$fixture_root/docker-calls"
bash "$fixture_root/scripts/deploy.sh" start > "$fixture_root/output"
cmp "$AGENT_BASE_HOME/.internal-auth-token" "$fixture_root/legacy-first-internal"
printf '\n' > "$AGENT_BASE_HOME/.internal-auth-token"
if bash "$fixture_root/scripts/deploy.sh" start > "$fixture_root/output" 2>&1; then
    echo 'Legacy deployment should reject an empty internal secret file.' >&2
    exit 1
fi
grep -q 'AGENT_BASE_INTERNAL_AUTH_TOKEN is empty' "$fixture_root/output"
[ "$(wc -c < "$AGENT_BASE_HOME/.internal-auth-token" | tr -d ' ')" -eq 1 ]
echo 'Production launcher checks passed.'
