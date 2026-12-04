#!/bin/bash
# Exits 0 only if Keycloak's readiness endpoint answers 200 within 5 seconds.
# Used by the entrypoint and by the Compose healthcheck. Plain bash: the image
# has no curl.
port="${KC_HTTP_MANAGEMENT_PORT:-9000}"
exec timeout 5 bash -c '
    exec 3<>"/dev/tcp/127.0.0.1/$1" || exit 1
    printf "GET /health/ready HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n" >&3
    IFS= read -r status <&3 || exit 1
    case "$status" in
        "HTTP/1."?" 200"*) exit 0 ;;
    esac
    exit 1
' keycloak-ready "$port" 2>/dev/null
