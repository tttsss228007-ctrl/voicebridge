from __future__ import annotations

import logging
from pathlib import Path

log = logging.getLogger(__name__)


def prepare_temp_dir(temp_dir: Path) -> Path:
    """Create the temp directory and remove stale files left from a previous run."""
    temp_dir.mkdir(parents=True, exist_ok=True)
    for entry in temp_dir.iterdir():
        if entry.is_file() or entry.is_symlink():
            safe_unlink(entry)
    return temp_dir


def safe_unlink(path: Path) -> bool:
    """Delete a file if it exists. Returns True when the file was removed."""
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:  # pragma: no cover - defensive
        log.warning("Failed to remove temp file %s: %s", path.name, exc)
        return False
