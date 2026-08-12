#!/usr/bin/env python3
"""CubbitSync launcher.

Kept as a script entry point so `python3 cubbit_sync.py` still works the way it
did in v1. The application itself lives in the `cubbitsync` package next to
this file.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from cubbitsync.__main__ import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
