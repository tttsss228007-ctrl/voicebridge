from __future__ import annotations

import pytest

from voicebridge.config.settings import TTSSettings
from voicebridge.storage.repositories import SettingsRepository
from voicebridge.tts.interface import TTSError, TTSErrorCode, validate_speed
from voicebridge.tts.preferences import (
    KEY_ENGINE,
    KEY_SPEED,
    KEY_VOICE,
    TTS_SETTING_KEYS,
    EffectiveTTSSettings,
    TTSSettingsStore,
)


def make_store(
    repo: SettingsRepository, *, engine: str = "piper", voice: str = "ru_RU-denis-medium", speed: float = 1.0
) -> TTSSettingsStore:
    return TTSSettingsStore(
        repo, TTSSettings(engine=engine, voice=voice, speed=speed)
    )


# ---- validate_speed --------------------------------------------------------
def test_validate_speed_accepts_bounds_and_normalizes_ints() -> None:
    assert validate_speed(0.5) == 0.5
    assert validate_speed(2) == 2.0
    assert isinstance(validate_speed(2), float)
    assert validate_speed(1.25) == 1.25


@pytest.mark.parametrize(
    "value", [0.0, 0.49, 2.01, -1, float("nan"), float("inf"), "1.0", None, True, False]
)
def test_validate_speed_rejects_out_of_range_and_non_numbers(value: object) -> None:
    with pytest.raises(TTSError) as exc_info:
        validate_speed(value)
    assert exc_info.value.code is TTSErrorCode.INVALID_REQUEST


# ---- seeding / priority ----------------------------------------------------
async def test_first_run_seeds_all_keys_from_config(
    settings_repo: SettingsRepository,
) -> None:
    store = make_store(settings_repo, engine="piper", voice="ru_RU-dmitri-medium", speed=1.2)
    effective = await store.load_or_seed()

    assert effective == EffectiveTTSSettings(
        engine="piper", voice="ru_RU-dmitri-medium", speed=1.2
    )
    assert effective.as_dict() == {
        "engine": "piper",
        "voice": "ru_RU-dmitri-medium",
        "speed": 1.2,
    }
    assert await settings_repo.get_many(TTS_SETTING_KEYS) == {
        "tts.engine": "piper",
        "tts.voice": "ru_RU-dmitri-medium",
        "tts.speed": 1.2,
    }


async def test_persisted_voice_and_speed_override_config_after_first_run(
    settings_repo: SettingsRepository,
) -> None:
    await settings_repo.set(KEY_ENGINE, "piper")
    await settings_repo.set(KEY_VOICE, "ru_RU-dmitri-medium")
    await settings_repo.set(KEY_SPEED, 1.4)

    # The YAML config still says denis/1.0, but the database wins.
    store = make_store(settings_repo, voice="ru_RU-denis-medium", speed=1.0)
    effective = await store.load_or_seed()
    assert effective.voice == "ru_RU-dmitri-medium"
    assert effective.speed == 1.4
    assert effective.engine == "piper"
    assert await settings_repo.get(KEY_VOICE) == "ru_RU-dmitri-medium"
    assert await settings_repo.get(KEY_SPEED) == 1.4

    # A restart with a different config keeps the persisted preferences.
    store2 = make_store(settings_repo, voice="ru_RU-denis-medium", speed=0.8)
    assert await store2.load_or_seed() == effective


async def test_configured_engine_wins_and_stored_engine_is_synced(
    settings_repo: SettingsRepository,
) -> None:
    await settings_repo.set(KEY_ENGINE, "mock")
    await settings_repo.set(KEY_VOICE, "ru_RU-dmitri-medium")
    store = make_store(settings_repo, engine="piper")
    effective = await store.load_or_seed()
    assert effective.engine == "piper"
    assert await settings_repo.get(KEY_ENGINE) == "piper"
    # Voice is untouched.
    assert await settings_repo.get(KEY_VOICE) == "ru_RU-dmitri-medium"


async def test_missing_keys_are_seeded_individually(
    settings_repo: SettingsRepository,
) -> None:
    await settings_repo.set(KEY_VOICE, "ru_RU-dmitri-medium")
    store = make_store(settings_repo, voice="ru_RU-denis-medium", speed=0.9)
    effective = await store.load_or_seed()
    assert effective.voice == "ru_RU-dmitri-medium"
    assert effective.speed == 0.9
    assert await settings_repo.get(KEY_ENGINE) == "piper"
    assert await settings_repo.get(KEY_SPEED) == 0.9


@pytest.mark.parametrize("bad_voice", ["", "   ", 123, None, ["ru_RU-denis-medium"]])
async def test_invalid_persisted_voice_is_reset_to_config_default(
    settings_repo: SettingsRepository, bad_voice: object
) -> None:
    await settings_repo.set(KEY_VOICE, bad_voice)
    store = make_store(settings_repo, voice="ru_RU-denis-medium")
    effective = await store.load_or_seed()
    assert effective.voice == "ru_RU-denis-medium"
    assert await settings_repo.get(KEY_VOICE) == "ru_RU-denis-medium"


@pytest.mark.parametrize("bad_speed", [0.1, 5, "fast", None, True, [1.0]])
async def test_invalid_persisted_speed_is_reset_to_config_default(
    settings_repo: SettingsRepository, bad_speed: object
) -> None:
    await settings_repo.set(KEY_SPEED, bad_speed)
    store = make_store(settings_repo, speed=1.1)
    effective = await store.load_or_seed()
    assert effective.speed == 1.1
    assert await settings_repo.get(KEY_SPEED) == 1.1


async def test_whitespace_voice_and_integer_speed_are_normalized(
    settings_repo: SettingsRepository,
) -> None:
    await settings_repo.set(KEY_VOICE, "  ru_RU-dmitri-medium  ")
    await settings_repo.set(KEY_SPEED, 1)
    store = make_store(settings_repo)
    effective = await store.load_or_seed()
    assert effective.voice == "ru_RU-dmitri-medium"
    assert effective.speed == 1.0
    assert isinstance(effective.speed, float)
    assert await settings_repo.get(KEY_VOICE) == "ru_RU-dmitri-medium"
    stored_speed = await settings_repo.get(KEY_SPEED)
    assert stored_speed == 1.0 and isinstance(stored_speed, float)


async def test_invalid_persisted_engine_is_reset_to_configured(
    settings_repo: SettingsRepository,
) -> None:
    await settings_repo.set(KEY_ENGINE, "   ")
    store = make_store(settings_repo, engine="piper")
    effective = await store.load_or_seed()
    assert effective.engine == "piper"
    assert await settings_repo.get(KEY_ENGINE) == "piper"


async def test_engine_case_difference_is_synced_to_configured_spelling(
    settings_repo: SettingsRepository,
) -> None:
    await settings_repo.set(KEY_ENGINE, "Piper")
    store = make_store(settings_repo, engine="piper")
    effective = await store.load_or_seed()
    assert effective.engine == "piper"
    assert await settings_repo.get(KEY_ENGINE) == "piper"


# ---- explicit updates ------------------------------------------------------
async def test_setters_update_repository_and_survive_reload(
    settings_repo: SettingsRepository,
) -> None:
    store = make_store(settings_repo)
    await store.load_or_seed()

    await store.set_voice("  ru_RU-dmitri-medium ")
    await store.set_speed(1.35)
    await store.set_engine("mock")

    assert await settings_repo.get(KEY_VOICE) == "ru_RU-dmitri-medium"
    assert await settings_repo.get(KEY_SPEED) == 1.35
    assert await settings_repo.get(KEY_ENGINE) == "mock"

    reloaded = await make_store(settings_repo, engine="piper").load_or_seed()
    assert reloaded.voice == "ru_RU-dmitri-medium"
    assert reloaded.speed == 1.35
    # Deployment engine (piper) takes precedence over stored engine.
    assert reloaded.engine == "piper"
    assert await settings_repo.get(KEY_ENGINE) == "piper"


async def test_setters_reject_invalid_values(
    settings_repo: SettingsRepository,
) -> None:
    store = make_store(settings_repo)
    with pytest.raises(ValueError):
        await store.set_voice("   ")
    with pytest.raises(ValueError):
        await store.set_engine("")
    with pytest.raises(TTSError) as exc_info:
        await store.set_speed(9.0)
    assert exc_info.value.code is TTSErrorCode.INVALID_REQUEST
    assert await settings_repo.get_many(TTS_SETTING_KEYS) == {}
