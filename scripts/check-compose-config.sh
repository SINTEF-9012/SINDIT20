#!/bin/sh
# Checks that docker-compose.yaml renders for every Docker option of docs/install.md ("Run with Docker Compose"),
# with .env.example and placeholder secrets, and runs the services the option
# names; and that Compose refuses to start without the Keycloak secrets.
# Needs the docker CLI with Compose v2, no Docker daemon and no frontend
# checkout. Run from anywhere: ./scripts/check-compose-config.sh
set -eu

cd "$(dirname "$0")/.."
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
failed=0

# env <file> <NAME=value>...: .env.example with these values set.
env_file() {
    file="$work/$1"
    shift
    cp .env.example "$file"
    for pair in "$@"; do
        name=${pair%%=*}
        grep -v "^#\{0,1\}$name=" "$file" >"$file.tmp" || true
        mv "$file.tmp" "$file"
        printf '%s\n' "$pair" >>"$file"
    done
}

# compose <env file> <arguments>: docker compose with that file only; the
# caller's exported variables (which take precedence over --env-file) are not
# passed, but for what the docker CLI itself needs.
compose() {
    file="$1"
    shift
    env -i PATH="$PATH" HOME="${HOME:-/}" ${DOCKER_CONFIG:+DOCKER_CONFIG="$DOCKER_CONFIG"} \
        docker compose --env-file "$file" "$@"
}

# check <option> <expected services, sorted, space-separated>
check() {
    if ! services=$(compose "$work/$1" config --services); then
        echo "FAIL $1: docker compose config failed" >&2
        failed=1
        return
    fi
    services=$(printf '%s\n' "$services" | sort | tr '\n' ' ' | sed 's/ $//')
    if [ "$services" = "$2" ]; then
        echo "ok   $1: $services"
    else
        echo "FAIL $1: runs '$services', expected '$2'" >&2
        failed=1
    fi
}

secrets="KC_DB_PASSWORD=placeholder KC_BOOTSTRAP_ADMIN_PASSWORD=placeholder KEYCLOAK_CLIENT_SECRET=placeholder"

# shellcheck disable=SC2086 # $secrets is a list of words
env_file d1-keycloak $secrets
check d1-keycloak "frontend graphdb keycloak sindit"

# shellcheck disable=SC2086
env_file d2-accounts $secrets COMPOSE_PROFILES=backend,frontend USE_KEYCLOAK=false
check d2-accounts "frontend graphdb sindit"

# shellcheck disable=SC2086
env_file d3-own-keycloak $secrets COMPOSE_PROFILES=backend,frontend \
    KEYCLOAK_SERVER_URL=https://auth.example.org KC_HOSTNAME=https://auth.example.org
check d3-own-keycloak "frontend graphdb sindit"

# shellcheck disable=SC2086
env_file d4-backend-only $secrets COMPOSE_PROFILES=keycloak,backend
check d4-backend-only "graphdb keycloak sindit"

# shellcheck disable=SC2086
env_file d5-services-only $secrets COMPOSE_PROFILES=keycloak
check d5-services-only "graphdb keycloak"

# The frontend's public backend URL (the dataspace form's default): empty
# unless SINDIT_API_PUBLIC_URL is set, then that value.
# public_url <option> <expected value as rendered>
public_url() {
    if ! rendered=$(compose "$work/$1" config frontend); then
        echo "FAIL $1: docker compose config failed" >&2
        failed=1
    elif printf '%s\n' "$rendered" | sed 's/^ *//' |
        grep -qxF "PUBLIC_SINDIT_BACKEND_PUBLIC_URL: $2"; then
        echo "ok   $1: PUBLIC_SINDIT_BACKEND_PUBLIC_URL: $2"
    else
        echo "FAIL $1: PUBLIC_SINDIT_BACKEND_PUBLIC_URL is not $2" >&2
        failed=1
    fi
}
public_url d1-keycloak '""'
# shellcheck disable=SC2086
env_file d1-public-url $secrets SINDIT_API_PUBLIC_URL=https://sindit-api.example.org
public_url d1-public-url https://sindit-api.example.org

# Without any one of the Keycloak secrets, the others set: Compose must refuse
# to start, naming it.
for missing in KC_DB_PASSWORD KC_BOOTSTRAP_ADMIN_USERNAME KC_BOOTSTRAP_ADMIN_PASSWORD \
    KEYCLOAK_CLIENT_SECRET; do
    # shellcheck disable=SC2086
    env_file "no-$missing" $secrets KC_BOOTSTRAP_ADMIN_USERNAME=placeholder "$missing="
    if errors=$(compose "$work/no-$missing" config --quiet 2>&1); then
        echo "FAIL no-$missing: renders without $missing" >&2
        failed=1
    elif printf '%s\n' "$errors" | grep -q "$missing is required"; then
        echo "ok   no-$missing: refused"
    else
        printf '%s\n' "$errors" >&2
        echo "FAIL no-$missing: failed for another reason" >&2
        failed=1
    fi
done

exit "$failed"
