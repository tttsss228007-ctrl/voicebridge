#!/bin/sh
# VoiceBridge container entrypoint.
#
# Runs as root on container start (unless the image is started with --user):
# makes sure the persistent data directory exists and is writable, then drops
# privileges to the unprivileged `voicebridge` user via gosu. Keeping this in
# the entrypoint makes bind-mounted /app/data volumes work on hosting panels
# that mount volumes owned by root.
set -eu

DATA_DIR="/app/data"
RUNTIME_USER="voicebridge"

# The image bakes /app/config/config.yaml. If a hosting panel mounts a
# repository over /app and hides it, fall back to the bundled example config
# (environment overrides still apply) so env-only deployments keep working.
if [ -n "${VOICEBRIDGE_CONFIG:-}" ] && [ ! -f "$VOICEBRIDGE_CONFIG" ] &&
    [ "$VOICEBRIDGE_CONFIG" = "/app/config/config.yaml" ] &&
    [ -f /app/config/config.example.yaml ]; then
    if cp /app/config/config.example.yaml /app/config/config.yaml 2>/dev/null; then
        :
    else
        export VOICEBRIDGE_CONFIG=/app/config/config.example.yaml
    fi
fi

if [ "$(id -u)" = "0" ]; then
    mkdir -p "$DATA_DIR/tmp" "$DATA_DIR/models"
    chown -R "$RUNTIME_USER:$RUNTIME_USER" "$DATA_DIR" 2>/dev/null || true
    exec gosu "$RUNTIME_USER" "$@"
fi

# Already running as an unprivileged user (e.g. docker run --user ...).
mkdir -p "$DATA_DIR/tmp" "$DATA_DIR/models" 2>/dev/null || true
exec "$@"
