#!/usr/bin/env python3
"""Launch Zsh with the local crapsh environment."""

from __future__ import annotations

import argparse
import configparser
from dataclasses import dataclass
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence


ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = ROOT / "start_crapsh.ini"
PLUGIN = ROOT / "crapsh.zsh"

BUILT_IN = {
    "py": str(ROOT / "crapsh.py"),
    "state_dir": "/tmp/crapsh",
    "ai_sh_mode": "interactive",
    "t1_url": "http://127.0.0.1:8080",
    "t1_model": "qwen4-swift-iq4-xs",
    "t1_timeout": "45",
    "t1_api": "openai",
    "t2_url": "http://192.168.2.102:8080",
    "t2_model": "qwen35-4b-ik",
    "t2_timeout": "20",
    "t2_api": "openai",
    "plugin": str(PLUGIN),
    "user_zshrc": str(Path.home() / ".zshrc"),
    "load_user_zshrc": "true",
    "zsh": "/usr/bin/zsh",
}

ALLOWED_OPTIONS = frozenset(BUILT_IN)


class LauncherError(RuntimeError):
    """Report invalid launcher configuration or startup failure."""


@dataclass(frozen=True)
class LauncherSettings:
    """One fully validated local crapsh launcher configuration."""

    py: Path
    state_dir: Path
    ai_sh_mode: str
    t1_url: str
    t1_model: str
    t1_timeout: float
    t1_api: str
    t2_url: str
    t2_model: str
    t2_timeout: float
    t2_api: str
    plugin: Path
    user_zshrc: Path
    load_user_zshrc: bool
    zsh: Path


def _read_ini(paths: Sequence[Path]) -> configparser.ConfigParser:
    """Read and validate the launcher INI files."""
    parser = configparser.ConfigParser(
        interpolation=None,
        strict=True,
        empty_lines_in_values=False,
    )
    for path in paths:
        resolved = path.expanduser().resolve()
        if not resolved.is_file():
            raise LauncherError(f"launcher config not found: {resolved}")
        try:
            with resolved.open("r", encoding="utf-8") as stream:
                parser.read_file(stream, source=str(resolved))
        except configparser.Error as error:
            raise LauncherError(
                f"invalid launcher config {resolved}: {error}"
            ) from error

    unknown_sections = [
        section
        for section in parser.sections()
        if section != "crapsh"
    ]
    if unknown_sections:
        raise LauncherError(
            "unknown launcher section(s): "
            + ", ".join(sorted(unknown_sections))
        )
    if parser.has_section("crapsh"):
        unknown_options = [
            option
            for option in parser.options("crapsh")
            if option not in ALLOWED_OPTIONS
        ]
        if unknown_options:
            raise LauncherError(
                "unknown [crapsh] option(s): "
                + ", ".join(sorted(set(unknown_options)))
            )
    return parser


def _effective(
    parser: configparser.ConfigParser,
    key: str,
) -> str:
    """Read one effective INI value over built-in defaults."""
    if parser.has_option("crapsh", key):
        value = parser.get("crapsh", key, raw=True).strip()
        if value:
            return value
    value = BUILT_IN[key].strip()
    if not value:
        raise LauncherError(f"[crapsh] {key} must not be empty")
    return value


def _environment_override(
    environment: Mapping[str, str],
    name: str,
    cli_value: object,
    effective: str,
) -> str:
    """Apply one environment and CLI override."""
    if cli_value is not None:
        return str(cli_value)
    value = environment.get(name)
    return value if value is not None and value.strip() else effective


def load_settings(
    parsed: argparse.Namespace,
    environment: Mapping[str, str],
) -> LauncherSettings:
    """Compose and validate one launcher settings object."""
    config_paths = [DEFAULT_CONFIG, *parsed.config]
    parser = _read_ini(config_paths)

    py = Path(
        _environment_override(
            environment,
            "CRAPSH_PY",
            getattr(parsed, "py", None),
            _effective(parser, "py"),
        )
    ).expanduser().resolve()
    state_dir = Path(
        _environment_override(
            environment,
            "CRAPSH_STATE_DIR",
            getattr(parsed, "state_dir", None),
            _effective(parser, "state_dir"),
        )
    ).expanduser().resolve()
    ai_sh_mode = _environment_override(
        environment,
        "AI_SH_MODE",
        getattr(parsed, "ai_sh_mode", None),
        _effective(parser, "ai_sh_mode"),
    ).strip()
    t1_url = _environment_override(
        environment,
        "CRAPSH_T1_URL",
        getattr(parsed, "t1_url", None),
        _effective(parser, "t1_url"),
    ).strip()
    t1_model = _environment_override(
        environment,
        "CRAPSH_T1_MODEL",
        getattr(parsed, "t1_model", None),
        _effective(parser, "t1_model"),
    ).strip()
    t1_api = _environment_override(
        environment,
        "CRAPSH_T1_API",
        getattr(parsed, "t1_api", None),
        _effective(parser, "t1_api"),
    ).strip()
    t2_url = _environment_override(
        environment,
        "CRAPSH_T2_URL",
        getattr(parsed, "t2_url", None),
        _effective(parser, "t2_url"),
    ).strip()
    t2_model = _environment_override(
        environment,
        "CRAPSH_T2_MODEL",
        getattr(parsed, "t2_model", None),
        _effective(parser, "t2_model"),
    ).strip()
    t2_api = _environment_override(
        environment,
        "CRAPSH_T2_API",
        getattr(parsed, "t2_api", None),
        _effective(parser, "t2_api"),
    ).strip()
    plugin = Path(
        _environment_override(
            environment,
            "CRAPSH_PLUGIN",
            getattr(parsed, "plugin", None),
            _effective(parser, "plugin"),
        )
    ).expanduser().resolve()
    user_zshrc = Path(
        _environment_override(
            environment,
            "CRAPSH_USER_ZSHRC",
            getattr(parsed, "user_zshrc", None),
            _effective(parser, "user_zshrc"),
        )
    ).expanduser().resolve()
    zsh = Path(
        _environment_override(
            environment,
            "CRAPSH_ZSH",
            getattr(parsed, "shell", None),
            _effective(parser, "zsh"),
        )
    ).expanduser().resolve()

    t1_timeout_raw = _environment_override(
        environment,
        "CRAPSH_T1_TIMEOUT",
        getattr(parsed, "t1_timeout", None),
        _effective(parser, "t1_timeout"),
    )
    t2_timeout_raw = _environment_override(
        environment,
        "CRAPSH_T2_TIMEOUT",
        getattr(parsed, "t2_timeout", None),
        _effective(parser, "t2_timeout"),
    )
    try:
        t1_timeout = float(t1_timeout_raw)
        t2_timeout = float(t2_timeout_raw)
    except ValueError as error:
        raise LauncherError(f"invalid timeout: {error}") from error

    if t1_timeout <= 0 or t2_timeout <= 0:
        raise LauncherError("timeouts must be positive")
    if ai_sh_mode not in {"interactive", "agent"}:
        raise LauncherError(
            f"AI_SH_MODE must be interactive or agent: {ai_sh_mode}"
        )
    if t1_api not in {"ollama", "openai", "auto"}:
        raise LauncherError(f"invalid CRAPSH_T1_API: {t1_api}")
    if t2_api not in {"ollama", "openai", "auto"}:
        raise LauncherError(f"invalid CRAPSH_T2_API: {t2_api}")
    if not t1_url or not t1_model:
        raise LauncherError("Tier 1 URL and model must not be empty")
    if not t2_url or not t2_model:
        raise LauncherError("Tier 2 URL and model must not be empty")

    load_user_zshrc = bool(
        getattr(parsed, "no_user_zshrc", False)
    ) is False
    if parser.has_option("crapsh", "load_user_zshrc"):
        try:
            load_user_zshrc = parser.getboolean(
                "crapsh",
                "load_user_zshrc",
                raw=True,
            )
        except configparser.Error as error:
            raise LauncherError(
                f"invalid load_user_zshrc: {error}"
            ) from error
    if getattr(parsed, "no_user_zshrc", False):
        load_user_zshrc = False

    return LauncherSettings(
        py=py,
        state_dir=state_dir,
        ai_sh_mode=ai_sh_mode,
        t1_url=t1_url,
        t1_model=t1_model,
        t1_timeout=t1_timeout,
        t1_api=t1_api,
        t2_url=t2_url,
        t2_model=t2_model,
        t2_timeout=t2_timeout,
        t2_api=t2_api,
        plugin=plugin,
        user_zshrc=user_zshrc,
        load_user_zshrc=load_user_zshrc,
        zsh=zsh,
    )


def build_environment(
    base_environment: Mapping[str, str] | None = None,
    settings: LauncherSettings | None = None,
) -> dict[str, str]:
    """Build one local crapsh environment, removing Tier 3 variables."""
    if settings is None:
        environment = dict(base_environment or {})
        parser = configparser.ConfigParser(
            interpolation=None,
            strict=True,
            empty_lines_in_values=False,
        )
        if DEFAULT_CONFIG.is_file():
            parser.read(DEFAULT_CONFIG, encoding="utf-8")
        settings = LauncherSettings(
            py=Path(_effective(parser, "py")).expanduser().resolve(),
            state_dir=Path(
                _effective(parser, "state_dir")
            ).expanduser().resolve(),
            ai_sh_mode=_effective(parser, "ai_sh_mode"),
            t1_url=_effective(parser, "t1_url"),
            t1_model=_effective(parser, "t1_model"),
            t1_timeout=float(_effective(parser, "t1_timeout")),
            t1_api=_effective(parser, "t1_api"),
            t2_url=_effective(parser, "t2_url"),
            t2_model=_effective(parser, "t2_model"),
            t2_timeout=float(_effective(parser, "t2_timeout")),
            t2_api=_effective(parser, "t2_api"),
            plugin=Path(_effective(parser, "plugin")).expanduser().resolve(),
            user_zshrc=Path(
                _effective(parser, "user_zshrc")
            ).expanduser().resolve(),
            load_user_zshrc=True,
            zsh=Path(_effective(parser, "zsh")).expanduser().resolve(),
        )
    else:
        environment = dict(base_environment or {})

    environment.update(
        {
            "CRAPSH_PY": str(settings.py),
            "CRAPSH_STATE_DIR": str(settings.state_dir),
            "AI_SH_MODE": settings.ai_sh_mode,
            "CRAPSH_API_MODE": "openai",
            "CRAPSH_T1_URL": settings.t1_url,
            "CRAPSH_T1_MODEL": settings.t1_model,
            "CRAPSH_T1_TIMEOUT": str(settings.t1_timeout),
            "CRAPSH_T1_API": settings.t1_api,
            "CRAPSH_T2_URL": settings.t2_url,
            "CRAPSH_T2_MODEL": settings.t2_model,
            "CRAPSH_T2_TIMEOUT": str(settings.t2_timeout),
            "CRAPSH_T2_API": settings.t2_api,
        }
    )
    for key in (
        "CRAPSH_T3A_URL",
        "CRAPSH_T3B_URL",
        "CRAPSH_T3_MODEL",
        "CRAPSH_T3_TIMEOUT",
        "CRAPSH_T3_API",
    ):
        environment.pop(key, None)
    return environment


def build_zshrc(settings: LauncherSettings) -> str:
    """Build the temporary Zsh startup content."""
    lines: list[str] = []
    if settings.load_user_zshrc and settings.user_zshrc.is_file():
        lines.append(f"source {shlex.quote(str(settings.user_zshrc))}")
    lines.append(f"source {shlex.quote(str(settings.plugin))}")
    return "\n".join(lines) + "\n"


def parse_arguments(arguments: Sequence[str]) -> argparse.Namespace:
    """Parse launcher configuration and override arguments."""
    parser = argparse.ArgumentParser(
        description="Start Zsh with local crapsh environment variables.",
    )
    parser.add_argument(
        "--config",
        action="append",
        type=Path,
        default=[],
        help="repeatable additional INI config",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print effective environment and startup content",
    )
    parser.add_argument(
        "--no-user-zshrc",
        action="store_true",
        help="do not source the existing user Zsh startup file",
    )
    parser.add_argument("--shell")
    parser.add_argument("--plugin", type=Path)
    parser.add_argument("--user-zshrc", type=Path)
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--ai-sh-mode")
    parser.add_argument("--t1-url")
    parser.add_argument("--t1-model")
    parser.add_argument("--t1-api")
    parser.add_argument("--t1-timeout", type=float)
    parser.add_argument("--t2-url")
    parser.add_argument("--t2-model")
    parser.add_argument("--t2-api")
    parser.add_argument("--t2-timeout", type=float)
    parser.add_argument("--py", type=Path)
    return parser.parse_args(arguments)


def main(arguments: Sequence[str] | None = None) -> int:
    """Print or launch the configured Zsh environment."""
    parsed = parse_arguments(
        sys.argv[1:] if arguments is None else arguments
    )
    try:
        settings = load_settings(parsed, os.environ)
        environment = build_environment(os.environ, settings)
        zshrc = build_zshrc(settings)

        if parsed.dry_run:
            print(f"ZSH={settings.zsh}")
            for key in sorted(
                key
                for key in environment
                if key == "AI_SH_MODE" or key.startswith("CRAPSH_")
            ):
                print(f"{key}={shlex.quote(environment[key])}")
            print("ZDOTDIR_STARTUP:")
            print(zshrc, end="")
            return 0

        if not settings.zsh.is_file():
            raise LauncherError(f"Zsh executable not found: {settings.zsh}")
        if not settings.plugin.is_file():
            raise LauncherError(f"crapsh plugin not found: {settings.plugin}")

        with tempfile.TemporaryDirectory(prefix="crapsh-zdotdir-") as tmp:
            zdotdir = Path(tmp)
            (zdotdir / ".zshrc").write_text(
                zshrc,
                encoding="utf-8",
            )
            environment["ZDOTDIR"] = str(zdotdir)
            result = subprocess.run(
                [str(settings.zsh), "-d", "-i"],
                env=environment,
                check=False,
            )
        return result.returncode
    except (LauncherError, OSError, subprocess.SubprocessError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
