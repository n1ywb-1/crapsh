#!/usr/bin/env python3
"""Start Crapsh with every automatic feature enabled."""

from __future__ import annotations

from pathlib import Path
from collections.abc import Sequence
import sys

import start_crapsh


PROFILE = Path(__file__).resolve().with_name("profiles") / "all-automatics.ini"


def main(arguments: Sequence[str] | None = None) -> int:
    """Launch Crapsh with the all-automatics profile first."""
    supplied = list(sys.argv[1:] if arguments is None else arguments)
    return start_crapsh.main(["--config", str(PROFILE), *supplied])


if __name__ == "__main__":
    raise SystemExit(main())
