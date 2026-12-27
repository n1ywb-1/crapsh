#!/usr/bin/env python3
"""Start Crapsh connected to Google AI Studio with all automatic features enabled."""

from __future__ import annotations

from pathlib import Path
from collections.abc import Sequence
import os
import sys

import start_crapsh


def _load_gemini_key_file() -> None:
    """Load API key from ~/.gemini-api-key.sh if present and keys are not set."""
    if os.environ.get("GEMINI_API_KEY") or os.environ.get("CRAPSH_API_KEY"):
        return
    key_path = Path.home() / ".gemini-api-key.sh"
    if not key_path.is_file():
        return
    try:
        content = key_path.read_text(encoding="utf-8")
        for line in content.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            if "=" in line:
                parts = line.split("=", 1)
                k = parts[0].strip()
                v = parts[1].strip().strip("'\"")
                if k in {"GEMINI_API_KEY", "CRAPSH_API_KEY", "API_KEY"} and v:
                    os.environ[k if k != "API_KEY" else "GEMINI_API_KEY"] = v
    except OSError:
        pass


PROFILE = Path(__file__).resolve().with_name("profiles") / "google.ini"


def main(arguments: Sequence[str] | None = None) -> int:
    """Launch Crapsh with the Google AI Studio profile first."""
    _load_gemini_key_file()
    if os.environ.get("GEMINI_API_KEY") and not os.environ.get("CRAPSH_API_KEY"):
        os.environ["CRAPSH_API_KEY"] = os.environ["GEMINI_API_KEY"]
    os.environ["CRAPSH_API_MODE"] = "google"
    os.environ["CRAPSH_URL"] = "https://generativelanguage.googleapis.com/v1beta/openai"
    os.environ["CRAPSH_MODEL"] = "gemini-flash-lite-latest"
    for m in [
        "CRAPSH_COMPLETION_MODEL",
        "CRAPSH_PLAN_MODEL",
        "CRAPSH_SUMMARIZE_MODEL",
        "CRAPSH_FIX_MODEL",
        "CRAPSH_ASK_MODEL",
        "CRAPSH_GEN_MODEL",
        "CRAPSH_REVIEW_MODEL",
        "CRAPSH_SYSTEM1_MODEL",
    ]:
        os.environ[m] = "gemini-flash-lite-latest"
    if os.environ.get("CRAPSH_SUMMARIZE_URL") in {"http://127.0.0.1:8082", "http://localhost:8082"}:
        del os.environ["CRAPSH_SUMMARIZE_URL"]
    if os.environ.get("CRAPSH_SYSTEM1_URL") in {"http://127.0.0.1:8083", "http://localhost:8083"}:
        del os.environ["CRAPSH_SYSTEM1_URL"]
    supplied = list(sys.argv[1:] if arguments is None else arguments)
    return start_crapsh.main(["--config", str(PROFILE), *supplied])


if __name__ == "__main__":
    raise SystemExit(main())
