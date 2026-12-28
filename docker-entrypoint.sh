#!/bin/sh
# VoiceBridge container entrypoint.
#
# Runs as root on container start (unless the image is started with --user):
# makes sure the persistent data directory exists and is writable, chooses a
# config file the runtime user can read, then drops privileges to the
# unprivileged `voicebridge` user via gosu when possible.
#
# Hosting panels like Bothost bind-mount the repository over /app with host
# permissions; uid 10001 may be unable to traverse /app (so neither the config
# nor /app/data is reachable). In that case the entrypoint falls back to the
# bundled config outside /app and keeps running as root instead of crash-looping.
set -eu

DATA_DIR="/app/data"
RUNTIME_USER="voicebridge"
BUNDLED_CONFIG="/opt/voicebridge/config.example.yaml"
DEFAULT_CONFIG_PATH="/app/config/config.yaml"

log() {
    printf '[voicebridge-entrypoint] %s\n' "$*" >&2
}

log_paths() {
    for path in /app /app/config /app/data "$DEFAULT_CONFIG_PATH" "$BUNDLED_CONFIG" "$DATA_DIR/tmp"; do
        if [ -e "$path" ]; then
            ls -ld "$path" 2>&1 || true
        else
            log "missing: $path"
        fi
    done
}

models_readable() {
    [ -d "$MODELS_DIR" ] || return 0
    gosu "$RUNTIME_USER" sh -c '
        dir=$1
        [ -r "$dir" ] && [ -x "$dir" ] || exit 1
        for f in "$dir"/*; do
            [ -e "$f" ] || continue
            [ -r "$f" ] || exit 1
        done
    ' sh "$MODELS_DIR"
}

CONFIG_PATH="${VOICEBRIDGE_CONFIG:-$DEFAULT_CONFIG_PATH}"
MODELS_DIR="${VOICEBRIDGE_TTS__MODELS_DIR:-/opt/voicebridge/models}"

if [ "$(id -u)" = "0" ]; then
    mkdir -p "$DATA_DIR/tmp" "$DATA_DIR/models"
    chown -R "$RUNTIME_USER:$RUNTIME_USER" "$DATA_DIR" 2>/dev/null || true

    # The image bakes /app/config/config.yaml, but a bind mount of the repo over
    # /app hides it. Prefer a repo config readable by the runtime user, then
    # fall back to the bundled copy outside /app (env overrides still apply).
    if [ -z "${VOICEBRIDGE_CONFIG:-}" ] || [ "$CONFIG_PATH" = "$DEFAULT_CONFIG_PATH" ]; then
        if [ -f "$DEFAULT_CONFIG_PATH" ] && gosu "$RUNTIME_USER" test -r "$DEFAULT_CONFIG_PATH"; then
            CONFIG_PATH="$DEFAULT_CONFIG_PATH"
        elif [ -f /app/config/config.example.yaml ] && gosu "$RUNTIME_USER" test -r /app/config/config.example.yaml; then
            CONFIG_PATH="/app/config/config.example.yaml"
        else
            CONFIG_PATH="$BUNDLED_CONFIG"
        fi
        export VOICEBRIDGE_CONFIG="$CONFIG_PATH"
    fi

    if [ -r "$CONFIG_PATH" ] \
        && gosu "$RUNTIME_USER" test -r "$CONFIG_PATH" \
        && gosu "$RUNTIME_USER" test -x "$DATA_DIR" \
        && gosu "$RUNTIME_USER" test -w "$DATA_DIR/tmp" \
        && models_readable; then
        log "starting as $RUNTIME_USER with config $CONFIG_PATH"
        exec gosu "$RUNTIME_USER" "$@"
    fi

    log "user $RUNTIME_USER cannot access config/data; staying root (config $CONFIG_PATH)"
    log_paths
    exec "$@"
fi

# Already running as an unprivileged user (e.g. docker run --user ...).
log "already running as uid=$(id -u); config $CONFIG_PATH"
mkdir -p "$DATA_DIR/tmp" "$DATA_DIR/models" 2>/dev/null || true
exec "$@"
