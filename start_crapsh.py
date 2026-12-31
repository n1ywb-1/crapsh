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
    "url": "http://127.0.0.1:8080",
    "model": "qwen4-ud-q4-ks",
    "timeout": "300",
    "api_mode": "openai",
    "completion_model": "",
    "plan_model": "",
    "summarize_model": "aion-instruct-2.3b",
    "summarize_url": "http://127.0.0.1:8082",
    "fix_model": "",
    "ask_model": "",
    "gen_model": "",
    "review_model": "",
    "tag_model": "",
    "annotate_model": "",
    "tqa_model": "",
    "classify_model": "",
    "xlate_model": "",
    "condense_model": "",
    "embed_model": "",
    "sim_model": "",
    "rerank_model": "",
    "query_model": "",
    "system1_url": "http://127.0.0.1:8083",
    "system1_model": "",
    "plugin": str(PLUGIN),
    "user_zshrc": str(Path.home() / ".zshrc"),
    "load_user_zshrc": "true",
    "zsh": "/usr/bin/zsh",
    "tui_key": "^G",
    "complete_key": "^[[Z",
    "tui_chord": "^Xg",
    "complete_chord": "^Xc",
    "plan_after_command": "false",
    "sf_after_command": "false",
    "idle_plan": "false",
    "idle_timeout": "120",
    "context_gauge": "true",
    "context_timeout": "0.3",
    "context_max": "32768",
    "menu_max_tokens": "512",
    "warm_on_start": "true",
    "warm_timeout": "30",
    "memory": "true",
    "memory_db": str(
        Path.home() / ".local/state/crapsh/memory.sqlite3"
    ),
    "memory_max_results": "3",
    "memory_max_chars": "2000",
    "autopilot_delay": "5",
    "autopilot_max_steps": "50",
    "autopilot_timeout": "3600",
    "autopilot_max_failures": "3",
    "autopilot_risk_threshold": "0.75",
    "autopilot_reasoning": "true",
    "autopilot_max_tokens": "1024",
    "autopilot_reasoning_stream": "true",
    "autopilot_backup": "true",
    "autopilot_backup_dir": str(
        Path.home() / ".local/state/crapsh/autopilot-backups"
    ),
    "autopilot_allowlist": str(
        Path.home() / ".local/state/crapsh/autopilot.allow.json"
    ),
    "autopilot_key": "^Xa",
}

ALLOWED_OPTIONS = frozenset(BUILT_IN)


class LauncherError(RuntimeError):
    """Report invalid launcher configuration or startup failure."""


@dataclass(frozen=True)
class LauncherSettings:
    """One fully validated local crapsh launcher configuration."""

    py: Path
    state_dir: Path
    url: str
    model: str
    timeout: float
    api_mode: str
    completion_model: str
    plan_model: str
    summarize_model: str
    summarize_url: str
    fix_model: str
    ask_model: str
    gen_model: str
    review_model: str
    tag_model: str
    annotate_model: str
    tqa_model: str
    classify_model: str
    xlate_model: str
    condense_model: str
    embed_model: str
    sim_model: str
    rerank_model: str
    query_model: str
    system1_url: str
    system1_model: str
    plugin: Path
    user_zshrc: Path
    load_user_zshrc: bool
    zsh: Path
    tui_key: str
    complete_key: str
    tui_chord: str
    complete_chord: str
    plan_after_command: bool
    sf_after_command: bool
    idle_plan: bool
    idle_timeout: int
    context_gauge: bool
    context_timeout: float
    context_max: int
    menu_max_tokens: int
    warm_on_start: bool
    warm_timeout: int
    memory: bool
    memory_db: Path
    memory_max_results: int
    memory_max_chars: int
    autopilot_delay: int
    autopilot_max_steps: int
    autopilot_timeout: int
    autopilot_max_failures: int
    autopilot_risk_threshold: float
    autopilot_reasoning: bool
    autopilot_max_tokens: int
    autopilot_reasoning_stream: bool
    autopilot_backup: bool
    autopilot_backup_dir: Path
    autopilot_allowlist: Path
    autopilot_key: str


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
    # Keys with an empty built-in default are optional; summarize_model and
    # the two routing URLs default to a value but may be blanked to disable
    # that feature or route.
    optional_empty = {
        name for name, default in BUILT_IN.items() if not default
    } | {"summarize_model", "summarize_url", "system1_url"}
    if key in optional_empty:
        return value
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
    url = _environment_override(
        environment,
        "CRAPSH_URL",
        getattr(parsed, "url", None),
        _effective(parser, "url"),
    ).strip()
    model = _environment_override(
        environment,
        "CRAPSH_MODEL",
        getattr(parsed, "model", None),
        _effective(parser, "model"),
    ).strip()
    api_mode = _environment_override(
        environment,
        "CRAPSH_API_MODE",
        getattr(parsed, "api_mode", None),
        _effective(parser, "api_mode"),
    ).strip()
    completion_model = _environment_override(
        environment,
        "CRAPSH_COMPLETION_MODEL",
        getattr(parsed, "completion_model", None),
        _effective(parser, "completion_model"),
    ).strip()
    plan_model = _environment_override(
        environment,
        "CRAPSH_PLAN_MODEL",
        getattr(parsed, "plan_model", None),
        _effective(parser, "plan_model"),
    ).strip()
    summarize_model = _environment_override(
        environment,
        "CRAPSH_SUMMARIZE_MODEL",
        getattr(parsed, "summarize_model", None),
        _effective(parser, "summarize_model"),
    ).strip()
    summarize_url = _environment_override(
        environment,
        "CRAPSH_SUMMARIZE_URL",
        getattr(parsed, "summarize_url", None),
        _effective(parser, "summarize_url"),
    ).strip().rstrip("/")
    fix_model = _environment_override(
        environment,
        "CRAPSH_FIX_MODEL",
        getattr(parsed, "fix_model", None),
        _effective(parser, "fix_model"),
    ).strip()
    ask_model = _environment_override(
        environment,
        "CRAPSH_ASK_MODEL",
        getattr(parsed, "ask_model", None),
        _effective(parser, "ask_model"),
    ).strip()
    gen_model = _environment_override(
        environment,
        "CRAPSH_GEN_MODEL",
        getattr(parsed, "gen_model", None),
        _effective(parser, "gen_model"),
    ).strip()
    review_model = _environment_override(
        environment,
        "CRAPSH_REVIEW_MODEL",
        getattr(parsed, "review_model", None),
        _effective(parser, "review_model"),
    ).strip()
    tag_model = _environment_override(
        environment,
        "CRAPSH_TAG_MODEL",
        getattr(parsed, "tag_model", None),
        _effective(parser, "tag_model"),
    ).strip()
    annotate_model = _environment_override(
        environment,
        "CRAPSH_ANNOTATE_MODEL",
        getattr(parsed, "annotate_model", None),
        _effective(parser, "annotate_model"),
    ).strip()
    tqa_model = _environment_override(
        environment,
        "CRAPSH_TQA_MODEL",
        getattr(parsed, "tqa_model", None),
        _effective(parser, "tqa_model"),
    ).strip()
    classify_model = _environment_override(
        environment,
        "CRAPSH_CLASSIFY_MODEL",
        getattr(parsed, "classify_model", None),
        _effective(parser, "classify_model"),
    ).strip()
    xlate_model = _environment_override(
        environment,
        "CRAPSH_XLATE_MODEL",
        getattr(parsed, "xlate_model", None),
        _effective(parser, "xlate_model"),
    ).strip()
    condense_model = _environment_override(
        environment,
        "CRAPSH_CONDENSE_MODEL",
        getattr(parsed, "condense_model", None),
        _effective(parser, "condense_model"),
    ).strip()
    embed_model = _environment_override(
        environment,
        "CRAPSH_EMBED_MODEL",
        getattr(parsed, "embed_model", None),
        _effective(parser, "embed_model"),
    ).strip()
    sim_model = _environment_override(
        environment,
        "CRAPSH_SIM_MODEL",
        getattr(parsed, "sim_model", None),
        _effective(parser, "sim_model"),
    ).strip()
    rerank_model = _environment_override(
        environment,
        "CRAPSH_RERANK_MODEL",
        getattr(parsed, "rerank_model", None),
        _effective(parser, "rerank_model"),
    ).strip()
    query_model = _environment_override(
        environment,
        "CRAPSH_QUERY_MODEL",
        getattr(parsed, "query_model", None),
        _effective(parser, "query_model"),
    ).strip()
    system1_url = _environment_override(
        environment,
        "CRAPSH_SYSTEM1_URL",
        getattr(parsed, "system1_url", None),
        _effective(parser, "system1_url"),
    ).strip().rstrip("/")
    system1_model = _environment_override(
        environment,
        "CRAPSH_SYSTEM1_MODEL",
        getattr(parsed, "system1_model", None),
        _effective(parser, "system1_model"),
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
    tui_key = _environment_override(
        environment,
        "CRAPSH_TUI_KEY",
        getattr(parsed, "tui_key", None),
        _effective(parser, "tui_key"),
    ).strip()
    complete_key = _environment_override(
        environment,
        "CRAPSH_COMPLETE_KEY",
        getattr(parsed, "complete_key", None),
        _effective(parser, "complete_key"),
    ).strip()
    tui_chord = _environment_override(
        environment,
        "CRAPSH_TUI_CHORD",
        getattr(parsed, "tui_chord", None),
        _effective(parser, "tui_chord"),
    ).strip()
    complete_chord = _environment_override(
        environment,
        "CRAPSH_COMPLETE_CHORD",
        getattr(parsed, "complete_chord", None),
        _effective(parser, "complete_chord"),
    ).strip()
    plan_after_command_raw = _environment_override(
        environment,
        "CRAPSH_PLAN_AFTER_COMMAND",
        getattr(parsed, "plan_after_command", None),
        _effective(parser, "plan_after_command"),
    ).strip().lower()
    sf_after_command_raw = _environment_override(
        environment,
        "CRAPSH_SF_AFTER_COMMAND",
        getattr(parsed, "sf_after_command", None),
        _effective(parser, "sf_after_command"),
    ).strip().lower()
    idle_plan_raw = _environment_override(
        environment,
        "CRAPSH_IDLE_PLAN",
        getattr(parsed, "idle_plan", None),
        _effective(parser, "idle_plan"),
    ).strip().lower()
    idle_timeout_raw = _environment_override(
        environment,
        "CRAPSH_IDLE_TIMEOUT",
        getattr(parsed, "idle_timeout", None),
        _effective(parser, "idle_timeout"),
    ).strip()
    context_gauge_raw = _environment_override(
        environment,
        "CRAPSH_CONTEXT_GAUGE",
        getattr(parsed, "context_gauge", None),
        _effective(parser, "context_gauge"),
    ).strip().lower()
    context_timeout_raw = _environment_override(
        environment,
        "CRAPSH_CONTEXT_TIMEOUT",
        getattr(parsed, "context_timeout", None),
        _effective(parser, "context_timeout"),
    ).strip()
    context_max_raw = _environment_override(
        environment,
        "CRAPSH_CONTEXT_MAX",
        getattr(parsed, "context_max", None),
        _effective(parser, "context_max"),
    ).strip()
    menu_max_tokens_raw = _environment_override(
        environment,
        "CRAPSH_MENU_MAX_TOKENS",
        getattr(parsed, "menu_max_tokens", None),
        _effective(parser, "menu_max_tokens"),
    ).strip()
    warm_on_start_raw = _environment_override(
        environment,
        "CRAPSH_WARM_ON_START",
        getattr(parsed, "warm_on_start", None),
        _effective(parser, "warm_on_start"),
    ).strip().lower()
    warm_timeout_raw = _environment_override(
        environment,
        "CRAPSH_WARM_TIMEOUT",
        getattr(parsed, "warm_timeout", None),
        _effective(parser, "warm_timeout"),
    ).strip()
    memory_raw = _environment_override(
        environment,
        "CRAPSH_MEMORY",
        getattr(parsed, "memory", None),
        _effective(parser, "memory"),
    ).strip().lower()
    memory_db = Path(
        _environment_override(
            environment,
            "CRAPSH_MEMORY_DB",
            getattr(parsed, "memory_db", None),
            _effective(parser, "memory_db"),
        )
    ).expanduser().resolve()
    memory_max_results_raw = _environment_override(
        environment,
        "CRAPSH_MEMORY_MAX_RESULTS",
        getattr(parsed, "memory_max_results", None),
        _effective(parser, "memory_max_results"),
    ).strip()
    memory_max_chars_raw = _environment_override(
        environment,
        "CRAPSH_MEMORY_MAX_CHARS",
        getattr(parsed, "memory_max_chars", None),
        _effective(parser, "memory_max_chars"),
    ).strip()
    autopilot_delay_raw = _environment_override(
        environment,
        "CRAPSH_AUTOPILOT_DELAY",
        getattr(parsed, "autopilot_delay", None),
        _effective(parser, "autopilot_delay"),
    ).strip()
    autopilot_max_steps_raw = _environment_override(
        environment,
        "CRAPSH_AUTOPILOT_MAX_STEPS",
        getattr(parsed, "autopilot_max_steps", None),
        _effective(parser, "autopilot_max_steps"),
    ).strip()
    autopilot_timeout_raw = _environment_override(
        environment,
        "CRAPSH_AUTOPILOT_TIMEOUT",
        getattr(parsed, "autopilot_timeout", None),
        _effective(parser, "autopilot_timeout"),
    ).strip()
    autopilot_max_failures_raw = _environment_override(
        environment,
        "CRAPSH_AUTOPILOT_MAX_FAILURES",
        getattr(parsed, "autopilot_max_failures", None),
        _effective(parser, "autopilot_max_failures"),
    ).strip()
    autopilot_risk_threshold_raw = _environment_override(
        environment,
        "CRAPSH_AUTOPILOT_RISK_THRESHOLD",
        getattr(parsed, "autopilot_risk_threshold", None),
        _effective(parser, "autopilot_risk_threshold"),
    ).strip()
    autopilot_reasoning_raw = _environment_override(
        environment,
        "CRAPSH_AUTOPILOT_REASONING",
        getattr(parsed, "autopilot_reasoning", None),
        _effective(parser, "autopilot_reasoning"),
    ).strip().lower()
    autopilot_max_tokens_raw = _environment_override(
        environment,
        "CRAPSH_AUTOPILOT_MAX_TOKENS",
        getattr(parsed, "autopilot_max_tokens", None),
        _effective(parser, "autopilot_max_tokens"),
    ).strip()
    autopilot_reasoning_stream_raw = _environment_override(
        environment,
        "CRAPSH_AUTOPILOT_REASONING_STREAM",
        getattr(parsed, "autopilot_reasoning_stream", None),
        _effective(parser, "autopilot_reasoning_stream"),
    ).strip().lower()
    autopilot_backup_raw = _environment_override(
        environment,
        "CRAPSH_AUTOPILOT_BACKUP",
        getattr(parsed, "autopilot_backup", None),
        _effective(parser, "autopilot_backup"),
    ).strip().lower()
    autopilot_backup_dir = Path(
        _environment_override(
            environment,
            "CRAPSH_AUTOPILOT_BACKUP_DIR",
            getattr(parsed, "autopilot_backup_dir", None),
            _effective(parser, "autopilot_backup_dir"),
        )
    ).expanduser().resolve()
    autopilot_allowlist = Path(
        _environment_override(
            environment,
            "CRAPSH_AUTOPILOT_ALLOWLIST",
            getattr(parsed, "autopilot_allowlist", None),
            _effective(parser, "autopilot_allowlist"),
        )
    ).expanduser().resolve()
    autopilot_key = _environment_override(
        environment,
        "CRAPSH_AUTOPILOT_KEY",
        getattr(parsed, "autopilot_key", None),
        _effective(parser, "autopilot_key"),
    ).strip()

    timeout_raw = _environment_override(
        environment,
        "CRAPSH_TIMEOUT",
        getattr(parsed, "timeout", None),
        _effective(parser, "timeout"),
    )
    try:
        timeout = float(timeout_raw)
    except ValueError as error:
        raise LauncherError(f"invalid timeout: {error}") from error

    if timeout <= 0:
        raise LauncherError("timeouts must be positive")
    if api_mode not in {"ollama", "openai", "auto", "google"}:
        raise LauncherError(f"invalid CRAPSH_API_MODE: {api_mode}")
    if not url or not model:
        raise LauncherError("Local URL and model must not be empty")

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

    if plan_after_command_raw not in {"1", "true", "yes", "on", "0", "false", "no", "off"}:
        raise LauncherError(
            f"invalid CRAPSH_PLAN_AFTER_COMMAND: {plan_after_command_raw}"
        )
    if sf_after_command_raw not in {"1", "true", "yes", "on", "0", "false", "no", "off"}:
        raise LauncherError(
            f"invalid CRAPSH_SF_AFTER_COMMAND: {sf_after_command_raw}"
        )
    if idle_plan_raw not in {"1", "true", "yes", "on", "0", "false", "no", "off"}:
        raise LauncherError(
            f"invalid CRAPSH_IDLE_PLAN: {idle_plan_raw}"
        )
    try:
        idle_timeout = int(idle_timeout_raw)
    except ValueError as error:
        raise LauncherError(
            f"invalid CRAPSH_IDLE_TIMEOUT: {error}"
        ) from error
    if idle_timeout <= 0:
        raise LauncherError("idle timeout must be positive")
    if context_gauge_raw not in {"1", "true", "yes", "on", "0", "false", "no", "off"}:
        raise LauncherError(
            f"invalid CRAPSH_CONTEXT_GAUGE: {context_gauge_raw}"
        )
    try:
        context_timeout = float(context_timeout_raw)
        context_max = int(context_max_raw)
    except ValueError as error:
        raise LauncherError(
            f"invalid context gauge configuration: {error}"
        ) from error
    try:
        menu_max_tokens = int(menu_max_tokens_raw)
    except ValueError as error:
        raise LauncherError(
            "invalid menu max tokens configuration"
        ) from error
    if context_timeout <= 0:
        raise LauncherError("context timeout must be positive")
    if context_max <= 0:
        raise LauncherError("context max must be positive")
    if not 16 <= menu_max_tokens <= 512:
        raise LauncherError(
            "menu max tokens must be between 16 and 512"
        )
    if warm_on_start_raw not in {
        "1",
        "true",
        "yes",
        "on",
        "0",
        "false",
        "no",
        "off",
    }:
        raise LauncherError(
            f"invalid CRAPSH_WARM_ON_START: {warm_on_start_raw}"
        )
    try:
        warm_timeout = int(warm_timeout_raw)
    except ValueError as error:
        raise LauncherError(
            "invalid warm timeout configuration"
        ) from error
    if warm_timeout <= 0:
        raise LauncherError("warm timeout must be positive")
    if memory_raw not in {
        "1",
        "true",
        "yes",
        "on",
        "0",
        "false",
        "no",
        "off",
    }:
        raise LauncherError(f"invalid CRAPSH_MEMORY: {memory_raw}")
    try:
        memory_max_results = int(memory_max_results_raw)
        memory_max_chars = int(memory_max_chars_raw)
    except ValueError as error:
        raise LauncherError("invalid memory retrieval bounds") from error
    if not 1 <= memory_max_results <= 10:
        raise LauncherError("memory max results must be between 1 and 10")
    if not 100 <= memory_max_chars <= 10000:
        raise LauncherError("memory max chars must be between 100 and 10000")
    try:
        autopilot_delay = int(autopilot_delay_raw)
        autopilot_max_steps = int(autopilot_max_steps_raw)
        autopilot_timeout = int(autopilot_timeout_raw)
        autopilot_max_failures = int(autopilot_max_failures_raw)
        autopilot_risk_threshold = float(
            autopilot_risk_threshold_raw
        )
        autopilot_max_tokens = int(autopilot_max_tokens_raw)
    except ValueError as error:
        raise LauncherError(
            "invalid autopilot safety configuration"
        ) from error
    if autopilot_delay < 0:
        raise LauncherError("autopilot delay must not be negative")
    if autopilot_max_steps <= 0:
        raise LauncherError("autopilot max steps must be positive")
    if autopilot_timeout <= 0:
        raise LauncherError("autopilot timeout must be positive")
    if autopilot_max_failures <= 0:
        raise LauncherError("autopilot max failures must be positive")
    if not 0.5 < autopilot_risk_threshold <= 1.0:
        raise LauncherError(
            "autopilot risk threshold must be greater than 0.5 and at most 1"
        )
    if autopilot_reasoning_raw not in {
        "1",
        "true",
        "yes",
        "on",
        "0",
        "false",
        "no",
        "off",
    }:
        raise LauncherError(
            f"invalid CRAPSH_AUTOPILOT_REASONING: "
            f"{autopilot_reasoning_raw}"
        )
    if autopilot_reasoning_stream_raw not in {
        "1",
        "true",
        "yes",
        "on",
        "0",
        "false",
        "no",
        "off",
    }:
        raise LauncherError(
            f"invalid CRAPSH_AUTOPILOT_REASONING_STREAM: "
            f"{autopilot_reasoning_stream_raw}"
        )
    if not 64 <= autopilot_max_tokens <= 8192:
        raise LauncherError(
            "autopilot max tokens must be between 64 and 8192"
        )
    if autopilot_backup_raw not in {
        "1",
        "true",
        "yes",
        "on",
        "0",
        "false",
        "no",
        "off",
    }:
        raise LauncherError(
            f"invalid CRAPSH_AUTOPILOT_BACKUP: {autopilot_backup_raw}"
        )
    if not autopilot_key:
        raise LauncherError("autopilot key must not be empty")
    plan_after_command = plan_after_command_raw in {"1", "true", "yes", "on"}
    sf_after_command = sf_after_command_raw in {"1", "true", "yes", "on"}
    idle_plan = idle_plan_raw in {"1", "true", "yes", "on"}

    return LauncherSettings(
        py=py,
        state_dir=state_dir,
        url=url,
        model=model,
        timeout=timeout,
        api_mode=api_mode,
        completion_model=completion_model,
        plan_model=plan_model,
        summarize_model=summarize_model,
        summarize_url=summarize_url,
        fix_model=fix_model,
        ask_model=ask_model,
        gen_model=gen_model,
        review_model=review_model,
        tag_model=tag_model,
        annotate_model=annotate_model,
        tqa_model=tqa_model,
        classify_model=classify_model,
        xlate_model=xlate_model,
        condense_model=condense_model,
        embed_model=embed_model,
        sim_model=sim_model,
        rerank_model=rerank_model,
        query_model=query_model,
        system1_url=system1_url,
        system1_model=system1_model,
        plugin=plugin,
        user_zshrc=user_zshrc,
        load_user_zshrc=load_user_zshrc,
        zsh=zsh,
        tui_key=tui_key,
        complete_key=complete_key,
        tui_chord=tui_chord,
        complete_chord=complete_chord,
        plan_after_command=plan_after_command,
        sf_after_command=sf_after_command,
        idle_plan=idle_plan,
        idle_timeout=idle_timeout,
        context_gauge=context_gauge_raw in {"1", "true", "yes", "on"},
        context_timeout=context_timeout,
        context_max=context_max,
        menu_max_tokens=menu_max_tokens,
        warm_on_start=warm_on_start_raw in {
            "1",
            "true",
            "yes",
            "on",
        },
        warm_timeout=warm_timeout,
        memory=memory_raw in {"1", "true", "yes", "on"},
        memory_db=memory_db,
        memory_max_results=memory_max_results,
        memory_max_chars=memory_max_chars,
        autopilot_delay=autopilot_delay,
        autopilot_max_steps=autopilot_max_steps,
        autopilot_timeout=autopilot_timeout,
        autopilot_max_failures=autopilot_max_failures,
        autopilot_risk_threshold=autopilot_risk_threshold,
        autopilot_reasoning=autopilot_reasoning_raw in {
            "1",
            "true",
            "yes",
            "on",
        },
        autopilot_max_tokens=autopilot_max_tokens,
        autopilot_reasoning_stream=autopilot_reasoning_stream_raw in {
            "1",
            "true",
            "yes",
            "on",
        },
        autopilot_backup=autopilot_backup_raw in {
            "1",
            "true",
            "yes",
            "on",
        },
        autopilot_backup_dir=autopilot_backup_dir,
        autopilot_allowlist=autopilot_allowlist,
        autopilot_key=autopilot_key,
    )


def build_environment(
    base_environment: Mapping[str, str] | None = None,
    settings: LauncherSettings | None = None,
) -> dict[str, str]:
    """Build one local crapsh environment and remove legacy cluster variables."""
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
            url=_effective(parser, "url"),
            model=_effective(parser, "model"),
            timeout=float(_effective(parser, "timeout")),
            api_mode=_effective(parser, "api_mode"),
            completion_model=_effective(parser, "completion_model"),
            plan_model=_effective(parser, "plan_model"),
            summarize_model=_effective(parser, "summarize_model"),
            summarize_url=_effective(parser, "summarize_url"),
            fix_model=_effective(parser, "fix_model"),
            ask_model=_effective(parser, "ask_model"),
            gen_model=_effective(parser, "gen_model"),
            review_model=_effective(parser, "review_model"),
            tag_model=_effective(parser, "tag_model"),
            annotate_model=_effective(parser, "annotate_model"),
            tqa_model=_effective(parser, "tqa_model"),
            classify_model=_effective(parser, "classify_model"),
            xlate_model=_effective(parser, "xlate_model"),
            condense_model=_effective(parser, "condense_model"),
            embed_model=_effective(parser, "embed_model"),
            sim_model=_effective(parser, "sim_model"),
            rerank_model=_effective(parser, "rerank_model"),
            query_model=_effective(parser, "query_model"),
            system1_url=_effective(parser, "system1_url"),
            system1_model=_effective(parser, "system1_model"),
            plugin=Path(_effective(parser, "plugin")).expanduser().resolve(),
            user_zshrc=Path(
                _effective(parser, "user_zshrc")
            ).expanduser().resolve(),
            load_user_zshrc=True,
            zsh=Path(_effective(parser, "zsh")).expanduser().resolve(),
            tui_key=_effective(parser, "tui_key"),
            complete_key=_effective(parser, "complete_key"),
            tui_chord=_effective(parser, "tui_chord"),
            complete_chord=_effective(parser, "complete_chord"),
            plan_after_command=_effective(
                parser,
                "plan_after_command",
            ).strip().lower() in {"1", "true", "yes", "on"},
            sf_after_command=_effective(
                parser,
                "sf_after_command",
            ).strip().lower() in {"1", "true", "yes", "on"},
            idle_plan=_effective(
                parser,
                "idle_plan",
            ).strip().lower() in {"1", "true", "yes", "on"},
            idle_timeout=int(_effective(parser, "idle_timeout")),
            context_gauge=_effective(
                parser,
                "context_gauge",
            ).strip().lower() in {"1", "true", "yes", "on"},
            context_timeout=float(_effective(parser, "context_timeout")),
            context_max=int(_effective(parser, "context_max")),
            menu_max_tokens=int(_effective(parser, "menu_max_tokens")),
            warm_on_start=_effective(
                parser,
                "warm_on_start",
            ).strip().lower() in {"1", "true", "yes", "on"},
            warm_timeout=int(_effective(parser, "warm_timeout")),
            memory=_effective(parser, "memory").strip().lower() in {
                "1",
                "true",
                "yes",
                "on",
            },
            memory_db=Path(
                _effective(parser, "memory_db")
            ).expanduser().resolve(),
            memory_max_results=int(
                _effective(parser, "memory_max_results")
            ),
            memory_max_chars=int(
                _effective(parser, "memory_max_chars")
            ),
            autopilot_delay=int(_effective(parser, "autopilot_delay")),
            autopilot_max_steps=int(
                _effective(parser, "autopilot_max_steps")
            ),
            autopilot_timeout=int(
                _effective(parser, "autopilot_timeout")
            ),
            autopilot_max_failures=int(
                _effective(parser, "autopilot_max_failures")
            ),
            autopilot_risk_threshold=float(
                _effective(parser, "autopilot_risk_threshold")
            ),
            autopilot_reasoning=_effective(
                parser,
                "autopilot_reasoning",
            ).strip().lower() in {"1", "true", "yes", "on"},
            autopilot_max_tokens=int(
                _effective(parser, "autopilot_max_tokens")
            ),
            autopilot_reasoning_stream=_effective(
                parser,
                "autopilot_reasoning_stream",
            ).strip().lower() in {"1", "true", "yes", "on"},
            autopilot_backup=_effective(
                parser,
                "autopilot_backup",
            ).strip().lower() in {"1", "true", "yes", "on"},
            autopilot_backup_dir=Path(
                _effective(parser, "autopilot_backup_dir")
            ).expanduser().resolve(),
            autopilot_allowlist=Path(
                _effective(parser, "autopilot_allowlist")
            ).expanduser().resolve(),
            autopilot_key=_effective(parser, "autopilot_key"),
        )
    else:
        environment = dict(base_environment or {})

    environment.update(
        {
            "CRAPSH_PY": str(settings.py),
            "CRAPSH_STATE_DIR": str(settings.state_dir),
            "CRAPSH_API_MODE": settings.api_mode,
            "CRAPSH_URL": settings.url,
            "CRAPSH_MODEL": settings.model,
            "CRAPSH_TIMEOUT": str(settings.timeout),
            "CRAPSH_COMPLETION_MODEL": settings.completion_model,
            "CRAPSH_PLAN_MODEL": settings.plan_model,
            "CRAPSH_SUMMARIZE_MODEL": settings.summarize_model,
            "CRAPSH_SUMMARIZE_URL": settings.summarize_url,
            "CRAPSH_FIX_MODEL": settings.fix_model,
            "CRAPSH_ASK_MODEL": settings.ask_model,
            "CRAPSH_GEN_MODEL": settings.gen_model,
            "CRAPSH_REVIEW_MODEL": settings.review_model,
            "CRAPSH_TAG_MODEL": settings.tag_model,
            "CRAPSH_ANNOTATE_MODEL": settings.annotate_model,
            "CRAPSH_TQA_MODEL": settings.tqa_model,
            "CRAPSH_CLASSIFY_MODEL": settings.classify_model,
            "CRAPSH_XLATE_MODEL": settings.xlate_model,
            "CRAPSH_CONDENSE_MODEL": settings.condense_model,
            "CRAPSH_EMBED_MODEL": settings.embed_model,
            "CRAPSH_SIM_MODEL": settings.sim_model,
            "CRAPSH_RERANK_MODEL": settings.rerank_model,
            "CRAPSH_QUERY_MODEL": settings.query_model,
            "CRAPSH_SYSTEM1_URL": settings.system1_url,
            "CRAPSH_SYSTEM1_MODEL": settings.system1_model,
            "CRAPSH_TUI_KEY": settings.tui_key,
            "CRAPSH_COMPLETE_KEY": settings.complete_key,
            "CRAPSH_TUI_CHORD": settings.tui_chord,
            "CRAPSH_COMPLETE_CHORD": settings.complete_chord,
            "CRAPSH_PLAN_AFTER_COMMAND": (
                "1" if settings.plan_after_command else "0"
            ),
            "CRAPSH_SF_AFTER_COMMAND": (
                "1" if settings.sf_after_command else "0"
            ),
            "CRAPSH_IDLE_PLAN": (
                "1" if settings.idle_plan else "0"
            ),
            "CRAPSH_IDLE_TIMEOUT": str(settings.idle_timeout),
            "CRAPSH_CONTEXT_GAUGE": (
                "1" if settings.context_gauge else "0"
            ),
            "CRAPSH_CONTEXT_TIMEOUT": str(settings.context_timeout),
            "CRAPSH_CONTEXT_MAX": str(settings.context_max),
            "CRAPSH_MENU_MAX_TOKENS": str(settings.menu_max_tokens),
            "CRAPSH_WARM_ON_START": (
                "1" if settings.warm_on_start else "0"
            ),
            "CRAPSH_WARM_TIMEOUT": str(settings.warm_timeout),
            "CRAPSH_MEMORY": "1" if settings.memory else "0",
            "CRAPSH_MEMORY_DB": str(settings.memory_db),
            "CRAPSH_MEMORY_MAX_RESULTS": str(
                settings.memory_max_results
            ),
            "CRAPSH_MEMORY_MAX_CHARS": str(settings.memory_max_chars),
            "CRAPSH_AUTOPILOT_DELAY": str(settings.autopilot_delay),
            "CRAPSH_AUTOPILOT_MAX_STEPS": str(
                settings.autopilot_max_steps
            ),
            "CRAPSH_AUTOPILOT_TIMEOUT": str(
                settings.autopilot_timeout
            ),
            "CRAPSH_AUTOPILOT_MAX_FAILURES": str(
                settings.autopilot_max_failures
            ),
            "CRAPSH_AUTOPILOT_RISK_THRESHOLD": str(
                settings.autopilot_risk_threshold
            ),
            "CRAPSH_AUTOPILOT_REASONING": (
                "1" if settings.autopilot_reasoning else "0"
            ),
            "CRAPSH_AUTOPILOT_MAX_TOKENS": str(
                settings.autopilot_max_tokens
            ),
            "CRAPSH_AUTOPILOT_REASONING_STREAM": (
                "1" if settings.autopilot_reasoning_stream else "0"
            ),
            "CRAPSH_AUTOPILOT_BACKUP": (
                "1" if settings.autopilot_backup else "0"
            ),
            "CRAPSH_AUTOPILOT_BACKUP_DIR": str(
                settings.autopilot_backup_dir
            ),
            "CRAPSH_AUTOPILOT_ALLOWLIST": str(
                settings.autopilot_allowlist
            ),
            "CRAPSH_AUTOPILOT_KEY": settings.autopilot_key,
        }
    )
    return environment


def build_zshrc(settings: LauncherSettings) -> str:
    """Build the temporary Zsh startup content."""
    lines: list[str] = []
    if settings.load_user_zshrc and settings.user_zshrc.is_file():
        lines.append(f"source {shlex.quote(str(settings.user_zshrc))}")
    lines.append(f"source {shlex.quote(str(settings.plugin))}")
    if settings.warm_on_start:
        lines.append("_crapsh_warm_model")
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
        "-c",
        "--command",
        help="run one shell command in the crapsh environment and exit (no warm-up)",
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
    parser.add_argument("--url")
    parser.add_argument("--model")
    parser.add_argument("--api-mode")
    parser.add_argument("--timeout", type=float)
    parser.add_argument("--completion-model")
    parser.add_argument("--plan-model")
    parser.add_argument("--summarize-model")
    parser.add_argument("--summarize-url")
    parser.add_argument("--fix-model")
    parser.add_argument("--ask-model")
    parser.add_argument("--gen-model")
    parser.add_argument("--review-model")
    parser.add_argument("--tag-model")
    parser.add_argument("--annotate-model")
    parser.add_argument("--tqa-model")
    parser.add_argument("--classify-model")
    parser.add_argument("--xlate-model")
    parser.add_argument("--condense-model")
    parser.add_argument("--embed-model")
    parser.add_argument("--sim-model")
    parser.add_argument("--rerank-model")
    parser.add_argument("--query-model")
    parser.add_argument("--system1-url")
    parser.add_argument("--system1-model")
    parser.add_argument("--py", type=Path)
    parser.add_argument("--tui-key")
    parser.add_argument("--complete-key")
    parser.add_argument("--tui-chord")
    parser.add_argument("--complete-chord")
    planner_group = parser.add_mutually_exclusive_group()
    planner_group.add_argument(
        "--plan-after-command",
        dest="plan_after_command",
        action="store_true",
    )
    planner_group.add_argument(
        "--no-plan-after-command",
        dest="plan_after_command",
        action="store_false",
    )
    parser.set_defaults(plan_after_command=None)
    sf_group = parser.add_mutually_exclusive_group()
    sf_group.add_argument(
        "--sf-after-command",
        dest="sf_after_command",
        action="store_true",
    )
    sf_group.add_argument(
        "--no-sf-after-command",
        dest="sf_after_command",
        action="store_false",
    )
    parser.set_defaults(sf_after_command=None)
    idle_group = parser.add_mutually_exclusive_group()
    idle_group.add_argument(
        "--idle-plan",
        dest="idle_plan",
        action="store_true",
    )
    idle_group.add_argument(
        "--no-idle-plan",
        dest="idle_plan",
        action="store_false",
    )
    parser.set_defaults(idle_plan=None)
    parser.add_argument("--idle-timeout", type=int)
    parser.add_argument("--context-gauge-on", dest="context_gauge", action="store_true")
    parser.add_argument("--no-context-gauge", dest="context_gauge", action="store_false")
    parser.set_defaults(context_gauge=None)
    parser.add_argument("--context-timeout", type=float)
    parser.add_argument("--context-max", type=int)
    parser.add_argument("--menu-max-tokens", type=int)
    warm_group = parser.add_mutually_exclusive_group()
    warm_group.add_argument(
        "--warm-on-start",
        dest="warm_on_start",
        action="store_true",
    )
    warm_group.add_argument(
        "--no-warm-on-start",
        dest="warm_on_start",
        action="store_false",
    )
    parser.set_defaults(warm_on_start=None)
    parser.add_argument("--warm-timeout", type=int)
    memory_group = parser.add_mutually_exclusive_group()
    memory_group.add_argument(
        "--memory",
        dest="memory",
        action="store_true",
    )
    memory_group.add_argument(
        "--no-memory",
        dest="memory",
        action="store_false",
    )
    parser.set_defaults(memory=None)
    parser.add_argument("--memory-db", type=Path)
    parser.add_argument("--memory-max-results", type=int)
    parser.add_argument("--memory-max-chars", type=int)
    parser.add_argument("--autopilot-delay", type=int)
    parser.add_argument("--autopilot-max-steps", type=int)
    parser.add_argument("--autopilot-timeout", type=int)
    parser.add_argument("--autopilot-max-failures", type=int)
    parser.add_argument("--autopilot-risk-threshold", type=float)
    reasoning_group = parser.add_mutually_exclusive_group()
    reasoning_group.add_argument(
        "--autopilot-reasoning",
        dest="autopilot_reasoning",
        action="store_true",
    )
    reasoning_group.add_argument(
        "--no-autopilot-reasoning",
        dest="autopilot_reasoning",
        action="store_false",
    )
    parser.set_defaults(autopilot_reasoning=None)
    parser.add_argument("--autopilot-max-tokens", type=int)
    reasoning_stream_group = parser.add_mutually_exclusive_group()
    reasoning_stream_group.add_argument(
        "--stream-autopilot-reasoning",
        dest="autopilot_reasoning_stream",
        action="store_true",
    )
    reasoning_stream_group.add_argument(
        "--no-stream-autopilot-reasoning",
        dest="autopilot_reasoning_stream",
        action="store_false",
    )
    parser.set_defaults(autopilot_reasoning_stream=None)
    backup_group = parser.add_mutually_exclusive_group()
    backup_group.add_argument(
        "--autopilot-backup",
        dest="autopilot_backup",
        action="store_true",
    )
    backup_group.add_argument(
        "--no-autopilot-backup",
        dest="autopilot_backup",
        action="store_false",
    )
    parser.set_defaults(autopilot_backup=None)
    parser.add_argument("--autopilot-backup-dir", type=Path)
    parser.add_argument("--autopilot-allowlist", type=Path)
    parser.add_argument("--autopilot-key")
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

        if parsed.command is not None:
            environment["CRAPSH_WARM_ON_START"] = "0"
            if parsed.dry_run:
                print(f"ZSH={settings.zsh}")
                for key in sorted(
                    key
                    for key in environment
                    if key.startswith("CRAPSH_")
                ):
                    print(f"{key}={shlex.quote(environment[key])}")
                print(f"COMMAND={shlex.quote(parsed.command)}")
                return 0
            if not settings.zsh.is_file():
                raise LauncherError(f"Zsh executable not found: {settings.zsh}")
            result = subprocess.run(
                [str(settings.zsh), "-c", parsed.command],
                env=environment,
                check=False,
            )
            return result.returncode

        if parsed.dry_run:
            print(f"ZSH={settings.zsh}")
            for key in sorted(
                key
                for key in environment
                if key.startswith("CRAPSH_")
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
                [str(settings.zsh), "-i"],
                env=environment,
                check=False,
            )
        return result.returncode
    except (LauncherError, OSError, subprocess.SubprocessError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
