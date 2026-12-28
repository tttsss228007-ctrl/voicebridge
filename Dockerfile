# VoiceBridge production image: Python 3.12, Piper TTS, discord.py-self voice.
#
# Build (needs network access to PyPI, GitHub and the Hugging Face catalog CDN):
#   docker build -t voicebridge:latest .
#
# Curated Piper voices are downloaded during the build with
# `python -m voicebridge.tts.fetch_model --all` and verified against the
# pinned SHA-256 manifest; nothing is downloaded at runtime. For offline builds
# pass `--build-arg FETCH_MODELS=0` and mount models read-only at
# /opt/voicebridge/models (or place custom voices in /app/data/models).

FROM python:3.12-slim-bookworm AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

ARG FETCH_MODELS=1

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

WORKDIR /usr/src/app
COPY pyproject.toml README.md ./
COPY src ./src

# Runtime extras only: Piper engine + selfbot voice adapter (pinned in pyproject).
RUN pip install --no-cache-dir ".[piper,selfbot]"

# Bundle both curated voices (ru_RU-denis-medium, ru_RU-dmitri-medium) with
# size + SHA-256 verification. Re-check after download to fail the build early.
RUN mkdir -p /opt/voicebridge/models \
    && if [ "$FETCH_MODELS" = "1" ]; then \
         python -m voicebridge.tts.fetch_model --all --output /opt/voicebridge/models \
         && python -m voicebridge.tts.fetch_model --all --output /opt/voicebridge/models --check; \
       else \
         echo "FETCH_MODELS=$FETCH_MODELS: skipping model download"; \
       fi


FROM python:3.12-slim-bookworm AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PATH="/opt/venv/bin:$PATH" \
    HOME="/home/voicebridge" \
    VOICEBRIDGE_CONFIG="/app/config/config.yaml" \
    VOICEBRIDGE_HEARTBEAT_FILE="/app/data/.heartbeat" \
    VOICEBRIDGE_HEARTBEAT_MAX_AGE_S="30"

# ffmpeg decodes TTS WAV files for voice playback; libopus0 is loaded by
# discord.py-self for voice encoding; tini is PID 1 (signal forwarding and
# zombie reaping); gosu lets the entrypoint fix /app/data ownership and drop
# privileges to the unprivileged voicebridge user (uid 10001).
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        ffmpeg \
        libopus0 \
        tini \
        gosu \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --home-dir /home/voicebridge --uid 10001 \
        --user-group --shell /usr/sbin/nologin voicebridge \
    && mkdir -p /app/config /app/data/tmp /app/data/models /opt/voicebridge/models /usr/src/app \
    && chmod 0755 /app /app/config /app/data /app/data/tmp /app/data/models /opt/voicebridge /opt/voicebridge/models \
    && chown -R voicebridge:voicebridge /app /usr/src/app

COPY --from=builder /opt/venv /opt/venv
COPY --from=builder /opt/voicebridge/models/ /opt/voicebridge/models/
COPY config/config.example.yaml /app/config/config.yaml
# Fallback copy outside /app: a bind mount of the repository over /app hides
# the baked config and may be unreadable for the unprivileged runtime user.
COPY config/config.example.yaml /opt/voicebridge/config.example.yaml
COPY docker-entrypoint.sh /usr/local/bin/voicebridge-entrypoint
RUN chmod 0755 /usr/local/bin/voicebridge-entrypoint
RUN chmod 0644 /app/config/config.yaml /opt/voicebridge/config.example.yaml \
    && chmod -R a+rX /opt/voicebridge/models

WORKDIR /usr/src/app
EXPOSE 8080

# The heartbeat file is created after Discord READY and Piper warmup
# (ready_timeout_s defaults to 60s), hence the generous start period.
HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
    CMD ["python", "-m", "voicebridge.healthcheck"]

# Entrypoint starts as root only to ensure /app/data is writable (important
# for bind mounts on hosting panels), then execs the command as voicebridge.
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/voicebridge-entrypoint"]
CMD ["python", "-m", "voicebridge"]
