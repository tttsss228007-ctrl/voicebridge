#!/usr/bin/env python3
"""CLI wrapper: download curated Piper voices with SHA-256 verification.

Usage (from the repository root, with the package installed or PYTHONPATH=src):

    python scripts/fetch_model.py --list
    python scripts/fetch_model.py --all --output models
    python scripts/fetch_model.py ru_RU-denis-medium --output models
    python scripts/fetch_model.py --all --output models --check
"""

from __future__ import annotations

import sys
from pathlib import Path

# Allow running directly from a source checkout without installing the package.
_SRC = Path(__file__).resolve().parents[1] / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from voicebridge.tts.fetch_model import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
