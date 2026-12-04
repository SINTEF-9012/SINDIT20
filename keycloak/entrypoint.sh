#!/bin/bash
set -e

PGDATA="${PGDATA:-/var/lib/postgresql/data}"
KC_DB_NAME="${KC_DB_NAME:-keycloak}"
# Port of Keycloak's management interface (health), as Keycloak reads it.
MGMT_PORT="${KC_HTTP_MANAGEMENT_PORT:-9000}"
# Seconds PostgreSQL and Keycloak together may take to get ready; after that
# the container stops with an error instead of waiting forever.
STARTUP_TIMEOUT="${STARTUP_TIMEOUT:-300}"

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
case "$STARTUP_TIMEOUT" in
    '' | *[!0-9]*)
        echo "STARTUP_TIMEOUT must be a number of seconds" >&2
        exit 1
        ;;
esac

PG_BIN="/usr/lib/postgresql/$(ls /usr/lib/postgresql | sort -V | tail -1)/bin"

PGPID=""
KCPID=""

stop_all() {
    trap - TERM INT
    [ -n "$KCPID" ] && kill "$KCPID" 2>/dev/null || true
    [ -n "$PGPID" ] && kill "$PGPID" 2>/dev/null || true
    wait 2>/dev/null || true
}

fail() {
    echo "$1" >&2
    stop_all
    exit 1
}

trap 'stop_all; exit 0' TERM INT

DEADLINE=$((SECONDS + STARTUP_TIMEOUT))

# wait_for <name> <pid> <command...>: runs the command every second until it
# succeeds; fails when process <pid> has exited or the startup time is up.
wait_for() {
    local name="$1" pid="$2"
    shift 2
    until "$@" 2>/dev/null; do
        kill -0 "$pid" 2>/dev/null || fail "$name exited during startup"
        [ "$SECONDS" -lt "$DEADLINE" ] \
            || fail "$name not ready after $STARTUP_TIMEOUT s; giving up"
        sleep 1
    done
}

postgres_ready() {
    su -s /bin/bash postgres -c "$PG_BIN/pg_isready -h 127.0.0.1 -q"
}

management_port_open() {
    bash -c "exec 3<>/dev/tcp/127.0.0.1/$MGMT_PORT"
}

# Ensure correct ownership (handles stale volumes from a different postgres image)
install -d -m 0700 -o postgres -g postgres "$PGDATA"
chown -R postgres:postgres "$PGDATA"

# Initialize data directory on first run
if [ ! -f "$PGDATA/PG_VERSION" ]; then
    su -s /bin/bash postgres -c "$PG_BIN/initdb -D '$PGDATA' --no-locale --encoding=UTF8"
fi

# Start PostgreSQL, bound to localhost only
su -s /bin/bash postgres -c "$PG_BIN/postgres -D '$PGDATA' -h 127.0.0.1" &
PGPID=$!

echo "Waiting for PostgreSQL..."
wait_for PostgreSQL "$PGPID" postgres_ready
echo "PostgreSQL ready"

# Create Keycloak user and database (idempotent)
su -s /bin/bash postgres -c "$PG_BIN/psql -h 127.0.0.1 -tAc \"SELECT 1 FROM pg_roles WHERE rolname='$KC_DB_USERNAME'\" | grep -q 1 \
    || $PG_BIN/psql -h 127.0.0.1 -c \"CREATE USER \\\"$KC_DB_USERNAME\\\" WITH PASSWORD '$KC_DB_PASSWORD'\""
su -s /bin/bash postgres -c "$PG_BIN/psql -h 127.0.0.1 -tAc \"SELECT 1 FROM pg_database WHERE datname='$KC_DB_NAME'\" | grep -q 1 \
    || $PG_BIN/createdb -h 127.0.0.1 -O '$KC_DB_USERNAME' '$KC_DB_NAME'"

export KC_DB_URL="jdbc:postgresql://127.0.0.1:5432/$KC_DB_NAME"

# Start Keycloak in background. The realm import (first start only) fills
# ${KEYCLOAK_CLIENT_SECRET} from the environment; Keycloak generates the keys.
echo "Starting Keycloak..."
/opt/keycloak/bin/kc.sh start --optimized --import-realm &
KCPID=$!

echo "Waiting for Keycloak management port..."
wait_for Keycloak "$KCPID" management_port_open
echo "Keycloak ready"

# Exit when either process dies: stop the other one and exit non-zero, so the
# container's restart policy applies.
status=0
wait -n "$PGPID" "$KCPID" || status=$?
echo "PostgreSQL or Keycloak exited (status $status); stopping" >&2
stop_all
exit $((status == 0 ? 1 : status))
