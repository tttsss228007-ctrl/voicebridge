# VoiceBridge

Круглосуточный микросервис: озвучивает сообщения целевого пользователя Discord с префиксом `!!!`
в его голосовом канале через локальный бесплатный TTS (Piper).

> **Статус:** Этапы 1 (Core), 2 (TTS: Piper), 3 (Discord selfbot-адаптер), 4 (интеграционное тестирование)
> и 5 (Docker/Bothost) завершены в коде и документации. Доступны адаптеры Discord `selfbot` (на
> `discord.py-self`) и `mock`, движки TTS `piper` и `mock`; для деплоя добавлены `Dockerfile`,
> `docker-entrypoint.sh`, `.dockerignore` и локальный `docker-compose.yml`.
> Сквозной цикл проверен через `Application` с реальным Piper и `MockDiscordAdapter`; selfbot-адаптер —
> юнит- и интеграционными тестами с fake-клиентом. **Не проверялось в текущей среде:** сборка и запуск
> Docker-образа (Docker не установлен), деплой на Bothost, реальный вход в Discord, голосовой handshake и
> слышимое воспроизведение в канал (нет user-токена и `ffmpeg`; для этого есть opt-in live-тест
> `tests/live/test_live_discord.py`).

## Возможности этапа 1

- Машина состояний: `STARTING → IDLE → TARGET_DETECTED → WAITING_FOR_COMMAND → CONNECTING → ACTIVE → DISCONNECTING → ERROR / STOPPING`; канал не занимается до валидной команды.
- Команды: проверка автора, префикс `!!!`, обрезка префикса, отбрасывание пустых, нормализация пробелов, лимит длины, дедупликация (в памяти + по SQLite после рестарта), расширяемые правила (`CommandRule`).
- Последовательная FIFO-очередь: `PENDING → PROCESSING → PLAYING → COMPLETED | CANCELLED | FAILED`; лимит размера, отмена только до начала воспроизведения, ошибка одного элемента не останавливает очередь, очистка при завершении сессии.
- SQLite (SQLAlchemy 2.x + aiosqlite): `settings` (голос, движок, модель, скорость), `history` (ID, текст, время получения, статус); аудио удаляется после воспроизведения; история старше 24 ч и «зависшие» записи чистятся при старте и периодически.
- Надёжность: graceful shutdown по SIGINT/SIGTERM (и SIGBREAK на Windows), повторные попытки подключения с backoff и ограничением, cooldown после ошибки без циклов переподключения, heartbeat-файл, проверка окружения.
- Конфигурация: YAML + `.env` + переменные окружения (`ENV > .env > YAML > defaults`), секреты только из окружения; `--check-config` валидирует конфиг без запуска.
- Структурированные логи (JSON или console) со словарём событий `EVENT_LOG_NAMES`; токены и текст сообщений в логи и события не попадают.
- Опциональный HTTP-сервер (`/health`, `/ready`) выключен по умолчанию; healthcheck через `python -m voicebridge.healthcheck`.
- Адаптер Discord изолирован интерфейсом `DiscordAdapter`: `mock` (офлайн/тесты) и `selfbot` (этап 3); официальный бот — возможное расширение.

## Возможности этапа 2 (TTS: Piper)

- Локальный бесплатный движок `PiperTTSEngine` (`piper-tts 1.9.2`, ONNX Runtime, CPU): синтез в рабочем
  потоке (`asyncio.to_thread`), кэш загруженных голосов, атомарная запись WAV (временный файл → `os.replace`),
  корректная отмена и `close()`.
- Голоса: `ru_RU-denis-medium` (по умолчанию) и `ru_RU-dmitri-medium`; пользовательские голоса — пары
  `*.onnx` + `*.onnx.json` в `user_models_dir`. Поиск идёт сначала в `models_dir` (встроенные), затем в
  `user_models_dir`. Никакой автозагрузки моделей во время работы нет.
- Валидация до старта: наличие обоих файлов, непустой `.onnx`, корректный JSON-конфиг, `audio.sample_rate`,
  `num_symbols`, `num_speakers`, `espeak.voice`, `phoneme_id_map`, известный `phoneme_type`, совпадение языка
  модели с `tts.language`, для каталожных голосов — размер и SHA-256 по закреплённому манифесту.
- Скорость `tts.speed` (0.5–2.0) отображается в `SynthesisConfig.length_scale = 1 / speed` (больше — быстрее).
- Настройки `tts.engine`, `tts.voice`, `tts.speed` хранятся в SQLite (`settings`): при первом запуске
  сидируются из YAML/ENV, затем `voice` и `speed` из БД имеют приоритет над конфигом и переживают рестарт.
  `engine` — настройка развёртывания: всегда используется движок из конфига, значение в БД синхронизируется.
  Некорректные сохранённые значения сбрасываются к значениям конфига с предупреждением в лог.
- `scripts/fetch_model.py` — загрузка только голосов из каталога по закреплённому коммиту
  `rhasspy/piper-voices`: временный `.part`-файл, проверка размера и SHA-256, атомарная замена, валидация
  пары файлов. Флаги: `--list`, `--all`, `--output DIR`, `--check`, `--force`.

## Возможности этапа 3 (Discord selfbot-адаптер)

- `SelfbotDiscordAdapter` (`src/voicebridge/discord/selfbot.py`) построен на `discord.py-self` и изолирован
  интерфейсом `DiscordAdapter`: ядро и тесты не зависят от библиотеки. Импорт `discord` ленивый (в `start()`),
  поэтому `voicebridge` и тесты работают и без extra `selfbot`.
- Вход по user-токену из `VOICEBRIDGE_DISCORD_USER_TOKEN` (fallback `DISCORD_USER_TOKEN`); пустой токен даёт
  понятную `AdapterNotAvailableError` ещё при сборке приложения. Токен не попадает в логи, события и тексты
  ошибок (в сообщениях он заменяется на `[REDACTED]`).
- `start()` ждёт `on_ready` (таймаут `discord.ready_timeout_s`, по умолчанию 60 с), поддерживает реконнект шлюза
  (`on_disconnect`/`on_resumed`) и при внезапном завершении клиентской задачи уведомляет ядро через
  `on_voice_disconnected`. `chunk_guilds_at_startup=False`: все участники гильдий не выкачиваются в память,
  готовность не задерживается (нужные voice state участники кэшируются библиотекой по мере событий).
- События: `on_message` → `IncomingMessage`, `on_raw_message_delete` → `on_message_deleted`,
  `on_voice_state_update` → `VoiceState`. При заданном `discord.target_user_id` адаптер отбрасывает чужие
  сообщения/голосовые состояния ещё до ядра (при пустом — фильтрует `SessionManager`). Собственный выход
  аккаунта из голоса инициирует `on_voice_disconnected`, кроме планового `leave_voice` и смены канала.
- Голос: `join_voice` ищет гильдию/канал (кэш → `fetch_channel`) и вызывает
  `VoiceChannel.connect(timeout=connect_timeout_s - 0.5, reconnect=True, self_deaf=..., self_mute=...)`;
  при ошибке, таймауте или отмене (включая внешнюю отмену `wait_for` из `SessionManager`) «зависшие»
  voice-клиенты отключаются/очищаются. Повторный вход в тот же канал идемпотентен, смена канала отключает
  старый voice-клиент без ложного `on_voice_disconnected`. `leave_voice` идемпотентен и ограничен
  `leave_timeout_s` (при таймауте/ошибке вызывается `cleanup()`).
- Воспроизведение: `play_audio(path)` создаёт `discord.FFmpegPCMAudio` (бинарь `discord.ffmpeg_executable`,
  по умолчанию `ffmpeg`) и ждёт завершения; `after`-колбэк из аудио-потока передаётся в event loop через
  `call_soon_threadsafe`. Ошибки ffmpeg/запуска/декодирования → `AudioPlaybackError`. Отмена задачи и
  `stop_playback()` останавливают плеер и не оставляют «зависшее» ожидание; `close()` останавливает
  воспроизведение, выходит из голоса, закрывает клиент и отменяет фоновую задачу (с таймаутом).
- Для работы нужны системный `ffmpeg` (декодирование WAV в PCM) и рабочий libopus (зависимость
  `discord.py-self[voice]`; на Linux обычно пакет `libopus0`). В Docker-образе устанавливаются `ffmpeg` и `libopus0`.
- **Не проверено с реальным Discord:** вход по user-токену, голосовой handshake и слышимое воспроизведение
  в канал в текущей среде не выполнялись. Проверены конфигурация и фабрика, маппинг событий, жизненный цикл,
  таймауты и отмена с fake-клиентом (`tests/selfbot_fakes.py`), интеграция с `SessionManager`, а также
  совместимость с установленным `discord.py-self 2.2.0a` (создание реального `Client`, регистрация
  обработчиков через `client.event`, сигнатуры `connect/play/stop/disconnect`, маппинг ошибки отсутствующего
  ffmpeg в `AudioPlaybackError`).

## Возможности этапа 4 (интеграционное тестирование)

- `tests/integration/test_full_cycle.py::test_full_cycle_with_real_piper_delete_leave_cleanup_and_restart` —
  сквозной сценарий через `build_application` с реальным `PiperTTSEngine` и `MockDiscordAdapter`
  (пропускается, если extra `piper` или модели недоступны; каталог моделей можно задать `VB_TEST_MODELS_DIR`):
  старт → вход целевого пользователя в канал (сервис не занимает канал заранее) → команда `!!!` → синтез
  Piper → воспроизведение (проверяется WAV: моно, 22050 Гц, 16 бит, ненулевой пик) → постановка второго и
  третьего сообщений в очередь → удаление второго сообщения во время воспроизведения (чужой канал и уже
  играющее сообщение игнорируются, ожидающее отменяется) → завершение воспроизведения и удаление WAV →
  выход цели (`target_left_voice`, `IDLE`) → shutdown (heartbeat и temp очищены, голоса Piper выгружены).
  Затем имитируется простой: в SQLite сохраняются `tts.voice=ru_RU-dmitri-medium` и `tts.speed=1.25`,
  добавляются просроченная запись истории, «зависшая» `PLAYING`-запись и orphan-файлы в `temp_dir`.
  Второй запуск с тем же YAML подхватывает голос/скорость из БД, удаляет просроченную историю, помечает
  зависшую запись `CANCELLED`, чистит temp, отклоняет повторно доставленный `message_id` по SQLite-дедупликации
  и синтезирует новую команду уже сохранённым голосом; после остановки состояние проверяется на диске.
- `tests/integration/test_full_cycle.py::test_application_reconnect_cancel_and_shutdown` — детерминированные
  сценарии через `Application` с `FakeTTSEngine`: две неудачные попытки подключения с backoff → успех;
  удаление сообщения во время синтеза (`PROCESSING` → `CANCELLED`, не воспроизводится); потеря голосового
  соединения (`ERROR`, cooldown) → восстановление по следующей команде; shutdown во время воспроизведения
  с ожидающим элементом (оба `CANCELLED` с причиной `shutdown`, выход из голоса, очистка, идемпотентность).
- `tests/integration/test_selfbot_integration.py::test_application_with_selfbot_fake_client_full_cycle` —
  `Application` + `SelfbotDiscordAdapter` на fake-клиенте: события `on_message`, `on_raw_message_delete`,
  `on_voice_state_update`, вход в канал, воспроизведение, отмена, выход цели и закрытие клиента.
- `tests/live/test_live_discord.py` — opt-in live-сценарий с реальным Discord и Piper (маркер `live`,
  по умолчанию пропускается); порядок ручного запуска — в разделе «Live-проверка».

## Возможности этапа 5 (Docker и Bothost)

- `Dockerfile` — multi-stage образ на `python:3.12-slim-bookworm`: зависимости `.[piper,selfbot]` ставятся
  в `/opt/venv` (в runtime попадает только venv), системные пакеты `ffmpeg`, `libopus0`, `ca-certificates`,
  `tini` и `gosu`. Оба каталожных голоса Piper скачиваются при сборке через
  `python -m voicebridge.tts.fetch_model --all --output /opt/voicebridge/models` с проверкой SHA-256
  (повторный `--check`); во время работы модели не загружаются.
- Конфиг по умолчанию — копия `config/config.example.yaml` в `/app/config/config.yaml`, резервная копия вне
  `/app` — `/opt/voicebridge/config.example.yaml` (`VOICEBRIDGE_CONFIG`), данные — `/app/data` (`voicebridge.db`,
  `tmp/`, `.heartbeat`, пользовательские голоса `/app/data/models`). `HEALTHCHECK` вызывает
  `python -m voicebridge.healthcheck` с `start-period=90s`.
- `docker-entrypoint.sh` — `tini` как PID 1, entrypoint от root создаёт `/app/data/tmp` и `/app/data/models`,
  выставляет владельца пользователю `voicebridge` (uid 10001). Если репозиторий смонтирован поверх `/app` и
  скрывает встроенный `/app/config/config.yaml`, entrypoint выбирает читаемый для `voicebridge` конфиг
  (`/app/config/config.yaml`, `/app/config/config.example.yaml` из репозитория или `/opt/voicebridge/config.example.yaml`).
  Если uid 10001 не может читать конфиг или писать в `/app/data` (bind mount `/app` на Bothost), entrypoint
  пишет диагностику (`ls -ld`) и остаётся root вместо циклического падения; иначе через `gosu` запускает
  `python -m voicebridge` от непривилегированного пользователя.
- `.dockerignore` исключает `.env*`, `data/`, `models/`, `.venv/`, тесты, базы и служебные файлы.
- `docker-compose.yml` — только локальный helper (volume `voicebridge_data:/app/data`, `.env`); на Bothost
  не используется.
- Статические контрактные тесты `tests/unit/test_docker_assets.py` проверяют Dockerfile, entrypoint,
  `.dockerignore`, compose и соответствие путей конфигу; **сам образ в текущей среде не собирался**.

## Голоса и модели Piper

| Голос | Лицензия | Примечание |
|---|---|---|
| `ru_RU-denis-medium` | CC0-1.0 | основной; датасет `OHF-Voice/voice-datasets` (CC0), база `rdh` (CC0) |
| `ru_RU-dmitri-medium` | CC0-1.0 (производный) | база `hi-fi_tts_92` (Hi-Fi TTS, **CC BY 4.0**, читатель Cori Samuel) — **требуется атрибуция** |

Голоса `natasha` (CC BY 4.0), `ruslan` (CC BY-NC-SA 4.0) и `irina` (лицензия неизвестна) в каталог не включены.
Тексты атрибуции и метаданные — в `src/voicebridge/tts/catalog.py`.

```powershell
# Список голосов каталога с лицензиями
python scripts/fetch_model.py --list

# Скачать оба голоса (≈126 МБ) в ./models
python scripts/fetch_model.py --all --output models

# Только проверить уже скачанные файлы (без сети; exit code 1 при ошибке)
python scripts/fetch_model.py --all --output models --check

# Перекачать конкретный голос
python scripts/fetch_model.py ru_RU-denis-medium --output models --force
```

В Docker-образе модели скачиваются при сборке в `/opt/voicebridge/models` (с проверкой SHA-256);
пользовательские голоса — в `/app/data/models` (постоянный том Bothost). Для локального запуска укажите `tts.models_dir: D:/tts/models`
и `tts.user_models_dir: D:/tts/data/models` (или переменные `VOICEBRIDGE_TTS__MODELS_DIR` /
`VOICEBRIDGE_TTS__USER_MODELS_DIR`). Если прямой доступ к CDN Hugging Face закрыт, скачайте модели на
машине с доступом или через прокси; скрипт проверяет SHA-256, поэтому подмена файлов будет обнаружена.

### Замеры на реальных моделях

Локальная машина (Windows, Python 3.14.5, CPU ONNX Runtime, без GPU), один прогон; цифры ориентировочные:

| Голос | validate | warmup | Фраза | speed | Синтез | Длительность аудио | RTF |
|---|---|---|---|---|---|---|---|
| denis | 0.99 с | 2.64 с | короткая (28 симв.) | 1.0 | 0.45 с | 2.33 с | 0.19 |
| denis | | | длинная (≈220 симв.) | 0.8 | 3.11 с | 17.95 с | 0.17 |
| denis | | | длинная | 1.0 | 2.56 с | 15.50 с | 0.17 |
| denis | | | длинная | 1.2 | 2.66 с | 14.02 с | 0.19 |
| dmitri | 0.55 с | 2.31 с | короткая | 1.0 | 0.47 с | 1.92 с | 0.24 |
| dmitri | | | длинная | 0.8 | 2.99 с | 16.56 с | 0.18 |
| dmitri | | | длинная | 1.0 | 3.18 с | 14.35 с | 0.22 |
| dmitri | | | длинная | 1.2 | 4.44 с | 13.09 с | 0.34 |

Память (Working Set процесса): после `warmup` denis ≈187 МБ, dmitri ≈234 МБ; пик за серию синтезов —
≈362 МБ (denis) и ≈386 МБ (dmitri) при последовательной загрузке обоих голосов в один процесс. В штатном
режиме загружается один голос; для тарифа 1 ГБ RAM запас остаётся, но не рекомендуется держать несколько
голосов одновременно (кэш хранит все загруженные за процесс голоса). Замеры на Bothost не проводились.
Выход: WAV 22050 Гц, моно, 16 бит; проверено наличие ненулевого сигнала (RMS/peak).

## Требования

- Python 3.12+ (проверено на 3.14.5, Windows; образ использует Python 3.12).
- Для selfbot-адаптера: системный `ffmpeg` в PATH (или путь в `discord.ffmpeg_executable`), рабочий libopus
  (на Linux — `libopus0`); библиотека `discord.py-self` ставится extra `selfbot`.
- Для Docker/Bothost: Docker Engine (сборка образа требует доступа к PyPI, GitHub и CDN каталога Hugging Face);
  на Bothost — тариф не ниже среднего (ориентир 1 ГБ RAM) и постоянный том `/app/data`.

## Установка и запуск (локально)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[piper,selfbot,dev]"
```

> **Почему `discord.py-self` не с PyPI:** версия `2.1.0` на PyPI требует `discord_protos<1.0.0` (подходящей
> версии на PyPI нет) и `davey==0.1.0` (нет wheel для Python 3.14/Windows). Поэтому в `pyproject.toml`
> extra `selfbot` закрепляет коммит `f3301d9a0a8561885c926a98524db37734b4cf67` (`2.2.0a`) с GitHub-архива;
> его зависимости (`discord_protos`, `PyNaCl`, `davey`, `audioop-lts`, `curl_cffi`, `aiohttp`, `tzlocal`)
> устанавливаются автоматически. Для установки нужен доступ к GitHub.

Скопируйте `.env.example` в `.env` и укажите `VOICEBRIDGE_DISCORD_USER_TOKEN=<user-токен>` (не коммитьте `.env`),
в YAML задайте `discord.adapter: selfbot` и `discord.target_user_id: "<числовой ID>"`. Целевой пользователь —
отдельный аккаунт (не тот, чей user-токен используется). Команды с префиксом `!!!`
пишутся в текстовом чате того же голосового канала, в котором находится целевой пользователь: бот входит в
канал только после валидной команды и выходит, когда целевой пользователь покидает канал (или при остановке).
Для локального запуска удобнее взять свой YAML: в `config/config.example.yaml` указаны контейнерные пути
`/app/data/...`. Для локальной проверки Piper без Discord задайте `discord.adapter: mock`,
`discord.target_user_id: "100"`, `tts.engine: piper`, `tts.models_dir: D:/tts/models`,
`tts.user_models_dir: D:/tts/data/models` и локальные пути `storage.*`/`health.*`.

```powershell
python -m voicebridge --config config/config.example.yaml --check-config
python -m voicebridge --config my-local.yaml
python -m voicebridge --version
```

Остановка: `Ctrl+C` (SIGINT) или SIGTERM — сервис завершает сессию, останавливает очередь, удаляет
heartbeat и временные аудиофайлы, пишет `SERVICE_STOPPING` и выходит с кодом 0.

Healthcheck (для Docker/Bothost):

```powershell
$env:VOICEBRIDGE_HEARTBEAT_FILE = "D:\tts\data\.heartbeat"
$env:VOICEBRIDGE_HEARTBEAT_MAX_AGE_S = "30"
python -m voicebridge.healthcheck   # 0 — ok, 1 — stale/missing, 2 — неверные параметры
```

## Docker и Bothost

> Docker не установлен в среде разработки, поэтому образ в этом репозитории **не собирался и не запускался**;
> ниже — проверенная статическими тестами конфигурация и команды для запуска на машине с Docker / в панели Bothost.

### Сборка образа

```powershell
docker build -t voicebridge:latest .
```

- Multi-stage: зависимости `.[piper,selfbot]` устанавливаются в `/opt/venv` (Python 3.12), в runtime-образ
  копируется только venv.
- Runtime-пакеты: `ffmpeg` (декодирование WAV для голоса), `libopus0` (libopus для `discord.py-self`),
  `ca-certificates`, `tini` (PID 1) и `gosu` (сброс привилегий).
- Модели Piper: при сборке выполняется `python -m voicebridge.tts.fetch_model --all --output /opt/voicebridge/models`
  и контрольный `--check` (размер и SHA-256 по закреплённому каталогу). Оба голоса (`ru_RU-denis-medium`,
  `ru_RU-dmitri-medium`) оказываются встроены в образ; во время работы ничего не скачивается.
- Сборке нужен доступ к PyPI, GitHub (архив `discord.py-self`) и CDN каталога Hugging Face. Если CDN
  недоступен, соберите образ с `--build-arg FETCH_MODELS=0` и примонтируйте модели только для чтения:

```powershell
docker build --build-arg FETCH_MODELS=0 -t voicebridge:latest .
# при запуске: -v D:\tts\models:/opt/voicebridge/models:ro
```

  Альтернатива — положить пары `*.onnx` + `*.onnx.json` в `/app/data/models` (пользовательские голоса).

### Локальный запуск

```powershell
docker run -d --name voicebridge --restart unless-stopped `
  -e VOICEBRIDGE_DISCORD_USER_TOKEN="<user-токен selfbot-аккаунта>" `
  -e VOICEBRIDGE_DISCORD__TARGET_USER_ID="<числовой ID целевого аккаунта>" `
  -v voicebridge_data:/app/data `
  voicebridge:latest
```

Или локальный `docker-compose.yml` (не используется на Bothost): скопируйте `.env.example` в `.env`, укажите
`VOICEBRIDGE_DISCORD_USER_TOKEN` и раскомментируйте `VOICEBRIDGE_DISCORD__TARGET_USER_ID`, затем
`docker compose up -d --build`.

В образе уже есть `/app/config/config.yaml` (копия `config/config.example.yaml` с путями `/opt/voicebridge/models`,
`/app/data/...`), поэтому для запуска достаточно переменных окружения. Секреты в образ не попадают
(`.env*` исключены `.dockerignore`). Для своего конфига смонтируйте его в `/app/config/config.yaml` или задайте
`VOICEBRIDGE_CONFIG`.

Проверка и остановка:

```powershell
docker logs -f voicebridge
docker inspect --format '{{.State.Health.Status}}' voicebridge
docker exec voicebridge python -m voicebridge.healthcheck
docker stop -t 20 voicebridge   # SIGTERM -> tini -> python: graceful shutdown, exit code 0
```

`HEALTHCHECK` использует `python -m voicebridge.healthcheck` (`VOICEBRIDGE_HEARTBEAT_FILE=/app/data/.heartbeat`,
`VOICEBRIDGE_HEARTBEAT_MAX_AGE_S=30`, интервал 30 с, `start-period=90s`, так как heartbeat появляется только после
Discord READY — до 60 с — и прогрева Piper). Если меняете путь/порог heartbeat в `health:` (переменные
`VOICEBRIDGE_HEALTH__*`), согласованно меняйте и `VOICEBRIDGE_HEARTBEAT_*` для healthcheck.

### Bothost

Репозиторий для деплоя: публичный `https://github.com/tttsss228007-ctrl/voicebridge` (ветка `main`).
Bothost умеет собирать кастомный `Dockerfile` из Git и автоматически передеплоивать бота при пуше в ветку
(по документации bothost.ru/docs: `custom-dockerfile`, `git-repository-access`, `database-storage`).

**Тариф:** Basic («Популярный», 99 ₽/мес по данным сайта на момент написания): 2 vCPU, 1 ГБ RAM, 5 ГБ SSD,
постоянное хранилище (Volume). На Starter (0 ₽, 256 МБ RAM) данных при перезапуске стираются, а памяти может
не хватить. Цены и условия проверяйте в панели; `docker-compose.yml` на Bothost не используется. Замеры на
Bothost не проводились.

**Порядок настройки в панели:**
1. Создайте бота: платформа Discord, тариф Basic.
2. Подключите репозиторий: в разделе **Git репозитории** (или в форме бота) укажите
   `https://github.com/tttsss228007-ctrl/voicebridge`, ветку `main`. Приватный репозиторий требует доступа
   на чтение: fine-grained PAT с правом **Contents: Read-only** только на этот репозиторий (Username:
   `x-access-token`, Token: PAT) либо сделайте репозиторий публичным — секретов, моделей и `.env` в нём нет.
3. В **«Дополнительные настройки»** включите галочку **«Использовать собственный Dockerfile»** — без неё
   платформа попробует автоопределение и не соберёт Piper/selfbot-образ.
4. Добавьте переменные окружения (см. ниже) — в первую очередь `VOICEBRIDGE_DISCORD_USER_TOKEN` и
   `VOICEBRIDGE_DISCORD__TARGET_USER_ID`.
5. Убедитесь, что постоянное хранилище примонтировано в `/app/data`.
6. Запустите деплой и смотрите логи: сначала сборки, затем работы.

**Переменные окружения в панели:**
- `VOICEBRIDGE_DISCORD_USER_TOKEN` — user-токен selfbot-аккаунта (обязательно; fallback — `DISCORD_USER_TOKEN`);
- `VOICEBRIDGE_DISCORD__TARGET_USER_ID` — числовой Discord ID целевого аккаунта (обязательно);
- `DISCORD_BOT_TOKEN` (и `BOT_TOKEN`/`DISCORD_TOKEN`), которые платформа задаёт сама, **не** используются как
  user-токен (selfbot-адаптер читает только `VOICEBRIDGE_DISCORD_USER_TOKEN` / `DISCORD_USER_TOKEN`; проверено
  тестом);
- опционально: `VOICEBRIDGE_LOGGING__FORMAT=console` (читаемые логи вместо JSON), `VOICEBRIDGE_LOGGING__LEVEL`,
  `VOICEBRIDGE_TTS__VOICE` / `VOICEBRIDGE_TTS__SPEED` (действуют при первом запуске, дальше приоритет у SQLite),
  `VOICEBRIDGE_QUEUE__*`, `VOICEBRIDGE_SESSION__*`.

**Как это работает на Bothost (bind mount `/app`):**
- На части нод Bothost монтирует исходники репозитория в `/app` при запуске контейнера, поэтому `WORKDIR`
  вынесен в `/usr/src/app`, а пакет и venv установлены в `/opt/venv` — mount их не скрывает.
- `/app/data` — постоянное хранилище: `voicebridge.db` (включая сохранённые голос/скорость), `tmp/`,
  `.heartbeat`, пользовательские голоса `models/`. Entrypoint от root создаёт каталоги и выставляет владельца
  `voicebridge` (uid 10001); если uid 10001 не может читать конфиг или писать в `/app/data` (на практике:
  bind mount `/app` на Bothost закрыт для uid 10001), сервис остаётся работать от root — иначе контейнер
  падал бы с `PermissionError: '/app/config/config.yaml'`; в остальных случаях используется `gosu`.
- Встроенный `/app/config/config.yaml` при mount скрывается; entrypoint берёт читаемый конфиг из
  `/app/config/config.example.yaml` или резервной копии `/opt/voicebridge/config.example.yaml` (вне `/app`),
  переменные окружения всё равно имеют приоритет.
- Модели Piper встроены в образ (`/opt/voicebridge/models`) и скачиваются только при сборке; во время работы
  автозагрузки нет.
- **Порт не требуется** (`api.enabled: false`); `EXPOSE 8080` — только для опционального HTTP API.
- **Healthcheck:** в образе задан `HEALTHCHECK` (`python -m voicebridge.healthcheck`); если панель использует
  собственную проверку, укажите эту команду или проверяйте свежесть `/app/data/.heartbeat`.

**Если сборка упала:**
- Нет доступа к Hugging Face / GitHub с билд-ноды (частая причина на российских IP): в профиле Bothost есть
  опция «Зарубежный IP для API и нейросетей», либо соберите образ там, где доступ есть, с `FETCH_MODELS=0` и
  загрузите модели в `/app/data/models` (пользовательские голоса) / смонтируйте `/opt/voicebridge/models`.
- `pip install` не смог скачать `discord.py-self` с GitHub — та же причина, смотрите логи сборки.
- Контейнер в `restarting`: смотрите первую ошибку в runtime-логах (чаще всего — пустой/неверный
  `VOICEBRIDGE_DISCORD_USER_TOKEN` или `VOICEBRIDGE_DISCORD__TARGET_USER_ID`).

**Обновление:** пуш в `main` запускает передеплой; том `/app/data` сохраняет БД и пользовательские голоса. При
старте зависшие записи истории помечаются `CANCELLED`, temp и просроченная история очищаются.

**Стоимость/лимиты:** все компоненты бесплатные (Piper, `discord.py-self`, ffmpeg, libopus); оплачивается
только хостинг Bothost. По замерам Windows-машины процессу нужно ~190–390 МБ RSS, 1 ГБ RAM достаточно с
запасом; на Bothost замеры не проводились.

## Конфигурация

Приоритет источников: **переменные окружения > `.env` > YAML > значения по умолчанию**.
Любое поле YAML можно переопределить переменной `VOICEBRIDGE_<СЕКЦИЯ>__<ПОЛЕ>` (двойное подчёркивание),
например `VOICEBRIDGE_TTS__VOICE=ru_RU-dmitri-medium`, `VOICEBRIDGE_LOGGING__LEVEL=DEBUG`.
Путь к конфигу: `--config PATH` или `VOICEBRIDGE_CONFIG`.

Секреты в YAML запрещены (конфиг с `token`/`secret` отклоняется без вывода значения):

| Переменная | Назначение |
|---|---|
| `VOICEBRIDGE_DISCORD_USER_TOKEN` | user-токен для selfbot-адаптера |
| `DISCORD_USER_TOKEN` | запасное имя для user-токена |
| `DISCORD_BOT_TOKEN` | токен официального бота (будущее расширение; адаптер `bot` не входит) |

Параметры selfbot-адаптера в секции `discord`: `connect_timeout_s`, `leave_timeout_s`, `ready_timeout_s`,
`ffmpeg_executable`, `self_deaf`, `self_mute` (см. `config/config.example.yaml`).

Остальные переменные и примеры — в `.env.example`. Пример YAML — `config/config.example.yaml`.

## Тесты

```powershell
.\.venv\Scripts\python.exe -m pytest
```

Сейчас: **360 passed, 1 skipped** (~35 с). Тесты не используют реальный Discord и сеть: `MockDiscordAdapter`,
fake-клиент `discord.py-self` (`tests/selfbot_fakes.py`, без импорта библиотеки), `FakeTTSEngine`,
`MockTTSEngine`, fake-голос Piper (пишет настоящий WAV), fake HTTP-opener для `fetch_model`, временные
SQLite-базы и `tmp_path`; проверяются юнит- и интеграционные сценарии, включая полный путь
`SessionManager` + `SelfbotDiscordAdapter`, сквозной цикл `Application` с реальным Piper (`MockDiscordAdapter`),
отмену/реконнект/shutdown, graceful shutdown реального подпроцесса по сигналу и статические контракты
Docker/Bothost (`tests/unit/test_docker_assets.py`: Dockerfile, entrypoint, `.dockerignore`, compose,
env-only конфигурация как на Bothost, неиспользование `DISCORD_BOT_TOKEN` как user-токена). Единственный
пропущенный тест по умолчанию — opt-in live-сценарий (`tests/live/test_live_discord.py`, маркер `live`).

Сквозной тест с реальным Piper использует голоса из `models/` (или `VB_TEST_MODELS_DIR`) и автоматически
пропускается, если extra `piper` не установлен или файлы моделей отсутствуют; при наличии обоих он
выполняется в обычном прогоне (~10 с). В текущей среде он пройден с `ru_RU-denis-medium` и
`ru_RU-dmitri-medium`.

Отдельно вручную проверено (не входит в pytest из-за размера моделей): загрузка `ru_RU-denis-medium` и
`ru_RU-dmitri-medium` через `scripts/fetch_model.py` с проверкой SHA-256, реальный синтез Piper
(скорости 0.8/1.0/1.2, оба голоса, ненулевой WAV), а также полный пайплайн `Application` с реальным
`PiperTTSEngine` и `MockDiscordAdapter`. Субъективное качество звука на слух не проверялось.

### Live-проверка (вручную)

Live-тест проверяет реальный путь, который нельзя автоматизировать без токена и голосового клиента Discord:
вход selfbot-аккаунта, голосовой handshake, синтез Piper и воспроизведение в настоящий голосовой канал,
выход цели и очистку. Он **не входит** в обычный прогон и запускается только явно на тестовом аккаунте и
тестовом сервере.

Нужны: отдельный аккаунт с user-токеном (не целевой и не основной аккаунт), отдельный целевой аккаунт,
общий тестовый сервер с голосовым каналом, системный `ffmpeg` (в PATH или путь в `VB_LIVE_FFMPEG`) и
скачанные модели Piper в `models/` (или каталог в `VB_LIVE_MODELS_DIR`).

```powershell
$env:VB_LIVE_TEST = "1"
$env:DISCORD_USER_TOKEN = "<user-токен selfbot-аккаунта>"       # или VOICEBRIDGE_DISCORD_USER_TOKEN
$env:VB_LIVE_TARGET_USER_ID = "<числовой ID целевого аккаунта>"
$env:VB_LIVE_VOICE_CHANNEL_ID = "<ID ожидаемого голосового канала>"  # опционально, для проверки канала
$env:VB_LIVE_FFMPEG = "C:\ffmpeg\bin\ffmpeg.exe"                # опционально, если ffmpeg не в PATH
# опционально: VB_LIVE_MODELS_DIR, VB_LIVE_VOICE, VB_LIVE_SPEED, VB_LIVE_TIMEOUT_S (по умолчанию 180 с)
.\.venv\Scripts\python.exe -m pytest tests/live -m live -s
```

Чек-лист (выполняет оператор под управлением теста):
- [ ] Сервис стартует, статус `ready`, в логе нет ошибок; selfbot входит в Discord.
- [ ] Целевой аккаунт входит в голосовой канал — сервис переходит в `WAITING_FOR_COMMAND` и **не** занимает канал.
- [ ] Целевой аккаунт пишет в текстовый чат канала `!!! Проверка связи` — selfbot входит в канал.
- [ ] Фраза синтезирована Piper и слышна в канале (субъективная проверка на слух); `TTSGenerationStarted` с `engine=piper`, нужным голосом.
- [ ] После сообщения `[LIVE] Фраза синтезирована и воспроизведена` целевой аккаунт покидает канал.
- [ ] Сервис переходит в `IDLE`, причина `target_left_voice`, temp-каталог пуст, `QueueItemFailed` нет.
- [ ] После остановки (или завершения теста) heartbeat и temp удалены, процесс завершается кодом 0.

Дополнительно вручную стоит проверить удаление сообщения во время воспроизведения и реконнект на реальном
Discord (для этого можно запустить сервис из YAML и удалить второе сообщение, пока звучит первое). Полный
набор этих проверок автоматически выполнен с реальным Piper через `MockDiscordAdapter`.

**Статус live-проверки:** не выполнена в текущей среде (нет user-токена и `ffmpeg`); требуется запуск
оператором на тестовом сервере. Пока она не пройдена, реальный вход в Discord и слышимое воспроизведение
считаются непроверенными.

## Структура

```
src/voicebridge/
  config/      настройки (Pydantic Settings) и загрузчик YAML/.env/ENV
  core/        машина состояний, события и шина, SessionManager, Application, bootstrap, heartbeat
  commands/    парсер, дедупликация, процессор команд
  queue/       PlaybackQueue (FIFO, статусы, отмена, TTS + воспроизведение)
  storage/     SQLAlchemy-модели, репозитории, очистка истории
  discord/     интерфейс адаптера, mock-адаптер, selfbot-адаптер (discord.py-self), фабрика
  tts/         интерфейс, каталог голосов и SHA-256, реестр/валидация моделей, настройки в SQLite,
               fetch_model, движки engines/piper.py и engines/mock.py, фабрика
  logging/     настройка structlog, маппинг событий в лог
  api/         FastAPI /health и /ready
  main.py, healthcheck.py
scripts/
  fetch_model.py  загрузка каталожных голосов Piper с проверкой SHA-256
tests/         unit/, integration/ и live/ (opt-in, маркер live)
Dockerfile, docker-entrypoint.sh, .dockerignore
docker-compose.yml  локальный helper (Bothost его не использует)
```

## Лицензии и ограничения

- **selfbot** (`discord.py-self`, user-токен) нарушает Discord ToS и несёт риск блокировки/удаления аккаунта — используется осознанно как Вариант B; адаптер изолирован, официальный бот возможен как расширение. Не используйте основной аккаунт; учитывайте, что user-аккаунт видит события всех своих серверов (адаптер фильтрует их по `target_user_id`).
- `discord.py-self` распространяется под MIT; в проекте закреплён коммит `f3301d9a0a8561885c926a98524db37734b4cf67` (`2.2.0a`) с GitHub-архива, так как PyPI-версия `2.1.0` имеет несовместимые ограничения зависимостей. При обновлении коммита перепроверьте API и тесты.
- `piper-tts 1.9.2` распространяется под **GPL-3.0-or-later** (зависимость используется как отдельный движок; учитывайте при распространении образа).
- Голоса Piper: `ru_RU-denis-medium` — CC0; `ru_RU-dmitri-medium` — база `hi-fi_tts_92` (Hi-Fi TTS, CC BY 4.0, читатель Cori Samuel), требуется атрибуция. Голоса `natasha` (CC BY 4.0), `ruslan` (CC BY-NC-SA 4.0) и `irina` (Unknown) не включены в каталог.
- Пользовательские голоса из `user_models_dir` не проверяются по SHA-256 (файлы предоставляет оператор); проверяются структура и язык. Ответственность за лицензию такого голоса — на операторе.
- Silero (рассматривается как будущая опция) — CC BY-NC 4.0, требует PyTorch.
- **Ограничения проверки этапа 3 и live-проверки этапа 4:** реальный вход в Discord, голосовой handshake и воспроизведение звука в канал не проверялись (в среде разработки нет user-токена и `ffmpeg`). Автоматические тесты этапа 4 (включая сквозной цикл с реальным Piper и `MockDiscordAdapter`) пройдены; live-тест `tests/live/test_live_discord.py` написан, но не запускался. Перед продакшеном нужна проверка на тестовом аккаунте и тестовом сервере.
- **Ограничения проверки этапа 5:** Docker в среде разработки не установлен, поэтому `Dockerfile`, `docker-entrypoint.sh` и `docker-compose.yml` проверены только статическими тестами и ревью; образ не собирался, контейнер не запускался, деплой на Bothost не выполнялся, `HEALTHCHECK`/`ffmpeg`/`libopus` внутри контейнера не проверялись. Наличие manylinux/cp312 wheels для runtime-зависимостей (кроме pure-python `discord.py-self`) подтверждено `pip download` (47 файлов). При первой сборке на машине с Docker возможны правки; сборка требует сети к PyPI, GitHub и Hugging Face (см. «Docker и Bothost»). Замеры памяти/цены Bothost не проверялись; возможное расхождение страниц тарифа — риск.
