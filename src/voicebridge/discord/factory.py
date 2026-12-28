from __future__ import annotations

from voicebridge.config.settings import DiscordSettings, Secrets
from voicebridge.discord.interface import AdapterNotAvailableError, DiscordAdapter
from voicebridge.discord.mock import MockDiscordAdapter


def create_adapter(settings: DiscordSettings, secrets: Secrets) -> DiscordAdapter:
    """Create the configured Discord adapter (mock or selfbot)."""
    adapter = settings.adapter
    if adapter == "mock":
        return MockDiscordAdapter()
    if adapter == "selfbot":
        token = secrets.user_token()
        if token is None or not token.strip():
            raise AdapterNotAvailableError(
                "Discord selfbot adapter requires a user token: "
                "set VOICEBRIDGE_DISCORD_USER_TOKEN (or DISCORD_USER_TOKEN)"
            )
        # Imported lazily: the module does not require discord.py-self until start().
        from voicebridge.discord.selfbot import SelfbotDiscordAdapter

        return SelfbotDiscordAdapter(
            token=token.strip(),
            target_user_id=settings.target_user_id or None,
            connect_timeout_s=settings.connect_timeout_s,
            leave_timeout_s=settings.leave_timeout_s,
            ready_timeout_s=settings.ready_timeout_s,
            ffmpeg_executable=settings.ffmpeg_executable,
            self_deaf=settings.self_deaf,
            self_mute=settings.self_mute,
        )
    if adapter == "bot":
        raise AdapterNotAvailableError(
            "Discord adapter 'bot' is not included; this project targets the selfbot adapter"
        )
    raise AdapterNotAvailableError(f"Unknown Discord adapter: {adapter}")


__all__ = ["AdapterNotAvailableError", "create_adapter"]
