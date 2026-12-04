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

# Forwarded headers (X-Forwarded-*) are read only from an explicitly named
# proxy: with KC_PROXY_TRUSTED_ADDRESSES set, KC_PROXY_HEADERS defaults to
# xforwarded; without it, Keycloak ignores the headers (direct access).
if [ -n "${KC_PROXY_TRUSTED_ADDRESSES:-}" ]; then
    export KC_PROXY_HEADERS="${KC_PROXY_HEADERS:-xforwarded}"
elif [ -n "${KC_PROXY_HEADERS:-}" ]; then
    echo "KC_PROXY_HEADERS needs KC_PROXY_TRUSTED_ADDRESSES (the proxy's address)" >&2
    exit 1
else
    unset KC_PROXY_HEADERS KC_PROXY_TRUSTED_ADDRESSES
fi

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

# Seconds left of the startup time (0 when it is up).
time_left() {
    local left=$((DEADLINE - SECONDS))
    echo $((left > 0 ? left : 0))
}

# bounded <name> <command...>: runs a setup command within the startup time.
bounded() {
    local name="$1" left
    shift
    left=$(time_left)
    [ "$left" -gt 0 ] || fail "$name: startup took longer than $STARTUP_TIMEOUT s"
    timeout -k 5 "$left" "$@" \
        || fail "$name failed or took longer than $STARTUP_TIMEOUT s in total"
}

# as_postgres <name> <shell command>: bounded, as the postgres user.
as_postgres() {
    bounded "$1" su -s /bin/bash postgres -c "$2"
}

# wait_for <name> <command...>: runs the command every second until it
# succeeds within the startup time; fails when PostgreSQL or Keycloak has
# exited or the startup time is up. Each try is cut off at the deadline, and a
# success after the deadline does not count.
wait_for() {
    local name="$1" left
    shift
    while true; do
        left=$(time_left)
        if [ "$left" -gt 0 ] && timeout -k 1 "$left" "$@" 2>/dev/null \
            && [ "$SECONDS" -le "$DEADLINE" ]; then
            return 0
        fi
        check_children
        [ "$SECONDS" -lt "$DEADLINE" ] \
            || fail "$name not ready after $STARTUP_TIMEOUT s; giving up"
        sleep 1
    done
}

PG_BIN="/usr/lib/postgresql/$(ls /usr/lib/postgresql | sort -V | tail -1)/bin"

# Ensure correct ownership (handles stale volumes from a different postgres image)
# (part of the startup time: raise STARTUP_TIMEOUT for a very large volume)
bounded "Creating the data folder" install -d -m 0700 -o postgres -g postgres "$PGDATA"
bounded "Setting the data folder's owner" chown -R postgres:postgres "$PGDATA"

# Initialize data directory on first run
if [ ! -f "$PGDATA/PG_VERSION" ]; then
    as_postgres initdb "$PG_BIN/initdb -D '$PGDATA' --no-locale --encoding=UTF8"
fi

# Start PostgreSQL, bound to localhost only. setpriv execs the postmaster, so
# PGPID is PostgreSQL itself and gets the whole STOP_GRACE to shut down (su
# would stay in between and kill it two seconds after forwarding TERM).
setpriv --reuid=postgres --regid=postgres --init-groups \
    "$PG_BIN/postgres" -D "$PGDATA" -h 127.0.0.1 &
PGPID=$!

echo "Waiting for PostgreSQL..."
wait_for PostgreSQL su -s /bin/bash postgres -c "$PG_BIN/pg_isready -h 127.0.0.1 -q"
echo "PostgreSQL ready"

# Create Keycloak user and database (idempotent)
as_postgres "Creating the database user" "$PG_BIN/psql -h 127.0.0.1 -tAc \"SELECT 1 FROM pg_roles WHERE rolname='$KC_DB_USERNAME'\" | grep -q 1 \
    || $PG_BIN/psql -h 127.0.0.1 -c \"CREATE USER \\\"$KC_DB_USERNAME\\\" WITH PASSWORD '$KC_DB_PASSWORD'\""
as_postgres "Creating the database" "$PG_BIN/psql -h 127.0.0.1 -tAc \"SELECT 1 FROM pg_database WHERE datname='$KC_DB_NAME'\" | grep -q 1 \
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
