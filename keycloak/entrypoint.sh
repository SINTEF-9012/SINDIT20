#!/bin/bash
set -e

PGDATA="${PGDATA:-/var/lib/postgresql/data}"
KC_DB_NAME="${KC_DB_NAME:-keycloak}"
# Seconds the whole startup (PostgreSQL setup, Keycloak ready) may take; after
# that the container stops with an error instead of waiting forever.
STARTUP_TIMEOUT="${STARTUP_TIMEOUT:-300}"
# Seconds PostgreSQL and Keycloak get to exit after TERM before they are killed.
STOP_GRACE="${STOP_GRACE:-20}"
READY_CHECK=/usr/local/bin/keycloak-ready

: "${KC_DB_USERNAME:?KC_DB_USERNAME is required}"
: "${KC_DB_PASSWORD:?KC_DB_PASSWORD is required}"
: "${KC_BOOTSTRAP_ADMIN_USERNAME:?KC_BOOTSTRAP_ADMIN_USERNAME is required}"
: "${KC_BOOTSTRAP_ADMIN_PASSWORD:?KC_BOOTSTRAP_ADMIN_PASSWORD is required}"
# Fills ${KEYCLOAK_CLIENT_SECRET} in the realm import (import/sindit-realm.json).
: "${KEYCLOAK_CLIENT_SECRET:?KEYCLOAK_CLIENT_SECRET is required}"
if [ -z "${KC_HOSTNAME:-}" ] && [ "${KC_HOSTNAME_STRICT:-true}" != "false" ]; then
    echo "KC_HOSTNAME is required (the public URL of Keycloak)" >&2
    exit 1
fi
for value in "$STARTUP_TIMEOUT" "$STOP_GRACE"; do
    case "$value" in
        '' | *[!0-9]*)
            echo "STARTUP_TIMEOUT and STOP_GRACE must be numbers of seconds" >&2
            exit 1
            ;;
    esac
done

DEADLINE=$((SECONDS + STARTUP_TIMEOUT))
PGPID=""
KCPID=""

running() {
    [ -n "$1" ] && kill -0 "$1" 2>/dev/null
}

# Stops both processes: TERM, then KILL after STOP_GRACE seconds.
stop_all() {
    trap - TERM INT
    local pid limit=$((SECONDS + STOP_GRACE))
    for pid in $KCPID $PGPID; do kill "$pid" 2>/dev/null || true; done
    while running "$KCPID" || running "$PGPID"; do
        if [ "$SECONDS" -ge "$limit" ]; then
            echo "Still running after $STOP_GRACE s; killing" >&2
            for pid in $KCPID $PGPID; do kill -KILL "$pid" 2>/dev/null || true; done
            break
        fi
        sleep 1
    done
    wait 2>/dev/null || true
}

fail() {
    echo "$1" >&2
    stop_all
    exit 1
}

trap 'stop_all; exit 0' TERM INT

check_children() {
    if [ -n "$PGPID" ] && ! running "$PGPID"; then
        fail "PostgreSQL exited during startup"
    fi
    if [ -n "$KCPID" ] && ! running "$KCPID"; then
        fail "Keycloak exited during startup"
    fi
}

# bounded <name> <command>: runs a setup command as the postgres user, within
# the startup time.
bounded() {
    local name="$1" left=$((DEADLINE - SECONDS))
    [ "$left" -gt 0 ] || fail "$name: startup took longer than $STARTUP_TIMEOUT s"
    timeout -k 5 "$left" su -s /bin/bash postgres -c "$2" \
        || fail "$name failed or took longer than $STARTUP_TIMEOUT s in total"
}

# wait_for <name> <command...>: runs the command every second until it
# succeeds; fails when PostgreSQL or Keycloak has exited or the startup time
# is up.
wait_for() {
    local name="$1"
    shift
    until "$@" 2>/dev/null; do
        check_children
        [ "$SECONDS" -lt "$DEADLINE" ] \
            || fail "$name not ready after $STARTUP_TIMEOUT s; giving up"
        sleep 1
    done
}

postgres_ready() {
    timeout 5 su -s /bin/bash postgres -c "$PG_BIN/pg_isready -h 127.0.0.1 -q"
}

PG_BIN="/usr/lib/postgresql/$(ls /usr/lib/postgresql | sort -V | tail -1)/bin"

# Ensure correct ownership (handles stale volumes from a different postgres image)
install -d -m 0700 -o postgres -g postgres "$PGDATA"
chown -R postgres:postgres "$PGDATA"

# Initialize data directory on first run
if [ ! -f "$PGDATA/PG_VERSION" ]; then
    bounded initdb "$PG_BIN/initdb -D '$PGDATA' --no-locale --encoding=UTF8"
fi

# Start PostgreSQL, bound to localhost only
su -s /bin/bash postgres -c "$PG_BIN/postgres -D '$PGDATA' -h 127.0.0.1" &
PGPID=$!

echo "Waiting for PostgreSQL..."
wait_for PostgreSQL postgres_ready
echo "PostgreSQL ready"

# Create Keycloak user and database (idempotent)
bounded "Creating the database user" "$PG_BIN/psql -h 127.0.0.1 -tAc \"SELECT 1 FROM pg_roles WHERE rolname='$KC_DB_USERNAME'\" | grep -q 1 \
    || $PG_BIN/psql -h 127.0.0.1 -c \"CREATE USER \\\"$KC_DB_USERNAME\\\" WITH PASSWORD '$KC_DB_PASSWORD'\""
bounded "Creating the database" "$PG_BIN/psql -h 127.0.0.1 -tAc \"SELECT 1 FROM pg_database WHERE datname='$KC_DB_NAME'\" | grep -q 1 \
    || $PG_BIN/createdb -h 127.0.0.1 -O '$KC_DB_USERNAME' '$KC_DB_NAME'"
check_children

export KC_DB_URL="jdbc:postgresql://127.0.0.1:5432/$KC_DB_NAME"

# Start Keycloak in background. The realm import (first start only) fills
# ${KEYCLOAK_CLIENT_SECRET} from the environment; Keycloak generates the keys.
echo "Starting Keycloak..."
/opt/keycloak/bin/kc.sh start --optimized --import-realm &
KCPID=$!

echo "Waiting for Keycloak to be ready..."
wait_for Keycloak "$READY_CHECK"
echo "Keycloak ready"

# Exit when either process dies: stop the other one and exit non-zero, so the
# container's restart policy applies.
status=0
wait -n "$PGPID" "$KCPID" || status=$?
echo "PostgreSQL or Keycloak exited (status $status); stopping" >&2
stop_all
exit $((status == 0 ? 1 : status))
