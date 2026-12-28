from __future__ import annotations

import argparse
import asyncio
import signal
import sys

import structlog

from voicebridge import __version__
from voicebridge.config.loader import ConfigError, load_secrets, load_settings
from voicebridge.config.settings import AppSettings, Secrets
from voicebridge.core.bootstrap import build_application
from voicebridge.logging.setup import configure_logging


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="voicebridge", description="VoiceBridge service")
    parser.add_argument("--config", default=None, help="Path to YAML configuration file")
    parser.add_argument("--version", action="store_true", help="Print version and exit")
    parser.add_argument(
        "--check-config", action="store_true", help="Validate configuration and exit"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.version:
        print(__version__)
        return 0
    try:
        settings = load_settings(args.config)
        secrets = load_secrets()
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    configure_logging(settings.logging.level, settings.logging.format)
    structlog.contextvars.bind_contextvars(service="voicebridge")
    log = structlog.get_logger("voicebridge.main")

    if args.check_config:
        print("Configuration is valid")
        return 0

    try:
        return asyncio.run(_run(settings, secrets))
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # noqa: BLE001 - top-level fatal error reporting
        log.error("FATAL_ERROR", error_type=type(exc).__name__, error=str(exc)[:300])
        return 1


async def _run(settings: AppSettings, secrets: Secrets) -> int:
    log = structlog.get_logger("voicebridge.main")
    app = await build_application(settings, secrets)
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed_loop_handlers: list[signal.Signals] = []
    installed_signal_handlers: list[signal.Signals] = []

    def request_stop(sig: signal.Signals) -> None:
        if not stop_event.is_set():
            log.info("SHUTDOWN_SIGNAL_RECEIVED", signal=sig.name)
            stop_event.set()

    stop_signals = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGBREAK"):  # Windows: Ctrl+Break / CTRL_BREAK_EVENT
        stop_signals.append(signal.SIGBREAK)
    for sig in stop_signals:
        try:
            loop.add_signal_handler(sig, request_stop, sig)
            installed_loop_handlers.append(sig)
        except (NotImplementedError, RuntimeError):
            try:
                signal.signal(
                    sig,
                    lambda _signum, _frame, s=sig: loop.call_soon_threadsafe(request_stop, s),
                )
                installed_signal_handlers.append(sig)
            except (ValueError, OSError):
                pass

    exit_code = 0
    try:
        await app.start()
        # Poll with a timeout so Python-level signal handlers are guaranteed to run
        # even on platforms where the event loop is not woken by signals (Windows).
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=0.25)
            except TimeoutError:
                continue
    except asyncio.CancelledError:
        exit_code = 1
    except Exception as exc:  # noqa: BLE001 - report and exit cleanly
        log.error("FATAL_ERROR", error_type=type(exc).__name__, error=str(exc)[:300])
        exit_code = 1
    finally:
        for sig in installed_loop_handlers:
            loop.remove_signal_handler(sig)
        for sig in installed_signal_handlers:
            try:
                signal.signal(sig, signal.SIG_DFL)
            except (ValueError, OSError):
                pass
        try:
            await app.stop(reason="shutdown" if exit_code == 0 else "fatal_error")
        except Exception:  # noqa: BLE001
            log.exception("Error during shutdown")
            exit_code = 1
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
