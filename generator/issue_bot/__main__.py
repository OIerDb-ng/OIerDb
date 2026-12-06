#!/usr/bin/env python3
from pathlib import Path
import sys

PACKAGE_DIR = str(Path(__file__).resolve().parent)
GENERATOR_DIR = str(Path(__file__).resolve().parent.parent)
sys.path[:] = [
    GENERATOR_DIR,
    *(entry for entry in sys.path if entry not in {PACKAGE_DIR, GENERATOR_DIR}),
]

from issue_bot.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
