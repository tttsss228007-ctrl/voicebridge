from __future__ import annotations

import os
import sys
import time
from pathlib import Path

DEFAULT_HEARTBEAT_FILE = "/app/data/.heartbeat"
DEFAULT_MAX_AGE_S = 30.0


def check_heartbeat_file(path: Path, max_age_s: float, *, now: float | None = None) -> tuple[bool, str]:
    """Return (ok, message) for the heartbeat file freshness check."""
    current = time.time() if now is None else now
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return False, f"heartbeat file not found: {path}"
    except OSError as exc:
        return False, f"heartbeat file is unreadable: {exc}"
    try:
        timestamp = float(raw)
    except ValueError:
        return False, "heartbeat file is corrupted"
    age = current - timestamp
    if age > max_age_s:
        return False, f"heartbeat is stale ({age:.1f}s > {max_age_s:.1f}s)"
    if age < -max_age_s:
        return False, "heartbeat timestamp is in the future"
    return True, f"heartbeat ok ({max(age, 0.0):.1f}s old)"


def main() -> int:
    path = Path(os.environ.get("VOICEBRIDGE_HEARTBEAT_FILE", DEFAULT_HEARTBEAT_FILE))
    try:
        max_age_s = float(os.environ.get("VOICEBRIDGE_HEARTBEAT_MAX_AGE_S", str(DEFAULT_MAX_AGE_S)))
    except ValueError:
        print("invalid VOICEBRIDGE_HEARTBEAT_MAX_AGE_S", file=sys.stderr)
        return 2
    ok, message = check_heartbeat_file(path, max_age_s)
    print(message, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
