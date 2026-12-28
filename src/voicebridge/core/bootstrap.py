from __future__ import annotations

from voicebridge.config.loader import ConfigError, load_secrets
from voicebridge.config.settings import AppSettings, Secrets
from voicebridge.core.application import Application
from voicebridge.discord.factory import create_adapter
from voicebridge.tts.engines import create_tts_engine


async def build_application(settings: AppSettings, secrets: Secrets | None = None) -> Application:
    """Create the production application from settings and environment secrets."""
    resolved_secrets = secrets if secrets is not None else load_secrets()
    if not settings.discord.enabled:
        raise ConfigError(
            "discord.enabled=false is not supported; use discord.adapter: mock for offline runs"
        )
    adapter = create_adapter(settings.discord, resolved_secrets)
    tts = create_tts_engine(settings.tts)
    return Application(settings, adapter=adapter, tts=tts, secrets=resolved_secrets)
