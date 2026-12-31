#!/usr/bin/env python3
"""Local Lemur inference client and Zsh shell assistant."""

from __future__ import annotations

import argparse
import configparser
import dataclasses
import io
import json
import math
import os
import pathlib
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tomllib
import typing
import urllib.error
import urllib.request
from contextlib import contextmanager, redirect_stdout


STATE_DIR = pathlib.Path(os.environ.get("CRAPSH_STATE_DIR", "/tmp/crapsh"))
LAST_LOG = STATE_DIR / "last.log"
LAST_DIGEST = STATE_DIR / "last.digest"
ASK_HISTORY_LIMIT = 4
ASK_HISTORY_MAX_CHARS = 8000
ASK_PIPED_CONTEXT_MAX_CHARS = 24000
MAYBE_HISTORY_LIMIT = 4
MAYBE_HISTORY_MAX_CHARS = 4000
GEN_HISTORY_LIMIT = 4
GEN_HISTORY_MAX_CHARS = 8000
RISK_HISTORY_LIMIT = 4
RISK_HISTORY_MAX_CHARS = 4000
TRIAGE_HISTORY_LIMIT = 4
TRIAGE_HISTORY_MAX_CHARS = 4000
QA_FILE_MAX_BYTES = 200000
QA_FILE_CONTEXT_MAX_CHARS = 30000
QA_PIPED_CONTEXT_MAX_CHARS = 24000
QA_MAX_FILES = 20
CHANGE_REVIEW_DIFF_MAX_BYTES = 300000
CHANGE_REVIEW_CONTEXT_MAX_CHARS = 60000
MENU_CANDIDATE_LIMIT = 4
MENU_DEFAULT_MAX_TOKENS = 512
AUTOPILOT_SCRIPT_MAX_BYTES = 200000
AUTOPILOT_DEFAULT_MAX_TOKENS = 1024
AUTOPILOT_DEFAULT_BACKUP_DIR = (
    pathlib.Path.home() / ".local/state/crapsh/autopilot-backups"
)

# Documented fallback HuggingFace model IDs for the local media commands.
# Operators override any entry through the [crapsh] INI section, the matching
# CRAPSH_<COMMAND>_MODEL environment variable, or the command's --model flag.
MEDIA_MODEL_DEFAULTS: dict[str, str] = {
    "tag": "distilbert-base-uncased-finetuned-sst-2-english",
    "annotate": "dslim/bert-base-NER",
    "tqa": "google/tapas-base-finetuned-wtq",
    "classify": "facebook/bart-large-mnli",
    "xlate": "facebook/nllb-200-distilled-600M",
    "condense": "facebook/bart-large-cnn",
    "embed": "sentence-transformers/all-MiniLM-L6-v2",
    "sim": "sentence-transformers/all-MiniLM-L6-v2",
    "rerank": "cross-encoder/ms-marco-MiniLM-L-6-v2",
    "query": "deepset/minilm-uncased-squad2",
}


@dataclasses.dataclass(frozen=True)
class Node:
    """One local inference endpoint."""

    name: str
    url: str
    model: str
    timeout: float
    api_mode: str = "openai"
    feature_models: dict[str, str] = dataclasses.field(default_factory=dict)
    system1_url: str = "http://127.0.0.1:8083"
    system1_model: str = ""
    feature_urls: dict[str, str] = dataclasses.field(default_factory=dict)
    menu_max_tokens: int = MENU_DEFAULT_MAX_TOKENS
    autopilot_reasoning: bool = True
    autopilot_max_tokens: int = AUTOPILOT_DEFAULT_MAX_TOKENS
    media_models: dict[str, str] = dataclasses.field(default_factory=dict)
    api_key: str = dataclasses.field(default="", repr=False)


@dataclasses.dataclass(frozen=True)
class ModelProfile:
    """One verified local ik_llama lifecycle profile."""

    alias: str
    model: pathlib.Path
    config: pathlib.Path
    active: bool
    available: bool
    restart_command: str


def _emit_ndjson(event: dict[str, typing.Any]) -> None:
    """Write one flush-immediate NDJSON event to stdout."""
    sys.stdout.write(json.dumps(event, ensure_ascii=True) + "\n")
    sys.stdout.flush()


def _read_model_profile_values(
    config: pathlib.Path,
    defaults: dict[str, str] | None = None,
) -> dict[str, str]:
    """Read one profile's model and alias, inheriting default values."""
    parser = configparser.ConfigParser(interpolation=None)
    try:
        with config.open("r", encoding="utf-8") as stream:
            parser.read_file(stream, source=str(config))
    except configparser.Error as error:
        raise ValueError(f"invalid model profile {config}: {error}") from error
    values = dict(defaults or {})
    if parser.has_section("ikllama"):
        for key in ("model", "alias"):
            if parser.has_option("ikllama", key):
                values[key] = parser.get("ikllama", key, raw=True).strip()
    return values


def discover_model_profiles(
    config_dir: pathlib.Path,
    active_ids: set[str],
    lifecycle_script: str,
) -> list[ModelProfile]:
    """Discover restartable ik_llama profiles from verified local INI files."""
    default_config = config_dir / "ikllama-lifecycle.ini"
    if not default_config.is_file():
        raise ValueError(f"default ik_llama config not found: {default_config}")
    defaults = _read_model_profile_values(default_config)
    profiles: list[ModelProfile] = []
    configs = [default_config]
    configs.extend(
        config
        for config in sorted(config_dir.glob("ikllama-lifecycle*.ini"))
        if config != default_config
    )
    for config in configs:
        values = _read_model_profile_values(
            config,
            defaults if config != default_config else None,
        )
        alias = values.get("alias", "").strip()
        model_text = values.get("model", "").strip()
        if not alias or not model_text:
            raise ValueError(f"model profile missing alias/model: {config}")
        model = pathlib.Path(model_text).expanduser()
        if not model.is_absolute():
            model = (config.parent / model).resolve()
        command = (
            "/usr/local/sbin/ikllamaactivate"
            f" --profile {shlex.quote(alias)} --execute"
        )
        profiles.append(
            ModelProfile(
                alias=alias,
                model=model,
                config=config,
                active=alias in active_ids,
                available=model.is_file(),
                restart_command=command,
            )
        )
    return profiles


def active_model_ids(base_url: str, timeout: float) -> set[str]:
    """Return model aliases currently loaded by the local ik_llama server."""
    with urllib.request.urlopen(
        f"{base_url.rstrip('/')}/v1/models",
        timeout=timeout,
    ) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("model list is not a JSON object")
    models = payload.get("data")
    if not isinstance(models, list):
        raise ValueError("model list has no data array")
    active: set[str] = set()
    for model in models:
        if not isinstance(model, dict):
            continue
        model_id = model.get("id")
        if isinstance(model_id, str) and model_id:
            active.add(model_id)
    return active


def cmd_models(node: Node, args: argparse.Namespace) -> int:
    """List verified local model profiles and the active server model."""
    config_dir = pathlib.Path(args.config_dir).expanduser().resolve()
    error = ""
    try:
        active_ids = active_model_ids(node.url, node.timeout)
    except (
        urllib.error.URLError,
        TimeoutError,
        json.JSONDecodeError,
        OSError,
        ValueError,
    ) as exc:
        active_ids = set()
        error = str(exc)
    try:
        profiles = discover_model_profiles(
            config_dir,
            active_ids,
            args.lifecycle_script,
        )
    except ValueError as exc:
        print(
            json.dumps(
                {
                    "active_ids": sorted(active_ids),
                    "error": str(exc),
                    "profiles": [],
                }
            )
        )
        return 1
    print(
        json.dumps(
            {
                "active_ids": sorted(active_ids),
                "error": error,
                "profiles": [
                    {
                        "alias": profile.alias,
                        "model": str(profile.model),
                        "config": str(profile.config),
                        "active": profile.active,
                        "available": profile.available,
                        "restart_command": (
                            profile.restart_command
                            if profile.available and not profile.active
                            else ""
                        ),
                    }
                    for profile in profiles
                ],
            }
        )
    )
    return 0


COMMAND_GROUPS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "Shell assistance",
        (
            ("ask", "Answer a shell/repository question"),
            ("gen", "Generate source or a clarifying question"),
            ("fill", "Fill in the blank in a snippet"),
            ("maybe", "Yes/no decision from the System One model"),
            ("fix", "Suggest a fix for a failed command"),
            ("complete", "Complete the current ZLE buffer"),
            ("summarize", "Summarize command output or a log"),
        ),
    ),
    (
        "Text and language",
        (
            ("tag", "Classify text (sentiment) per input or line"),
            ("annotate", "Named-entity recognition over text"),
            ("tqa", "Answer a question over a table"),
            ("classify", "Zero-shot classification against labels"),
            ("xlate", "Translate text to another language"),
            ("condense", "Summarize long text"),
            ("embed", "Emit sentence embeddings"),
            ("sim", "Cosine similarity between texts or lines"),
            ("rerank", "Rerank candidates against a query"),
            ("query", "Extractive question answering over context"),
        ),
    ),
    (
        "Review and planning",
        (
            ("change-review", "Review staged/working/commit changes"),
            ("qa", "Run local quality checks over files"),
            ("plan", "3-stage plan: requirements -> spec -> plan"),
            ("plan-sh", "Generate next shell actions (legacy)"),
            ("planedit", "Edit a plan from structured input"),
            ("planline", "Translate one plan line into a command"),
            ("risk", "Classify an operation's risk level"),
            ("triage", "Classify request intent"),
        ),
    ),
    (
        "Environment and service",
        (
            ("context", "Show the live context-window gauge"),
            ("warm", "Warm the configured chat model"),
            ("models", "List verified local model profiles"),
            ("memory", "Search and manage persistent memory"),
            ("tui", "Open the interactive menu"),
        ),
    ),
    (
        "Autopilot",
        (
            ("autopilot-run", "Run one scripted autopilot turn"),
            ("autopilot-next", "Plan the next autopilot step"),
            ("autopilot-allow", "Manage the autopilot allowlist"),
            ("autopilot-backup", "Back up a workspace before a turn"),
            ("autopilot-report", "Report changes from an autopilot turn"),
        ),
    ),
)


def cmd_help(args: argparse.Namespace) -> int:
    """List available commands, or show one command's detailed usage."""
    parser = build_parser()
    topic = getattr(args, "topic", "") or ""
    if topic:
        subparsers = next(
            (
                action
                for action in parser._actions
                if isinstance(action, argparse._SubParsersAction)
            ),
            None,
        )
        if subparsers is None or topic not in subparsers.choices:
            print(f"crapsh help: unknown command: {topic}", file=sys.stderr)
            return 2
        subparsers.choices[topic].print_help()
        return 0
    print("usage: crapsh <command> [options]")
    print()
    print("Run 'crapsh help <command>' for detailed usage.")
    print()
    for group, commands in COMMAND_GROUPS:
        print(f"{group}:")
        width = max(len(name) for name, _ in commands)
        for name, summary in commands:
            print(f"  {name.ljust(width)}  {summary}")
        print()
    return 0


def _auth_headers(api_key: str) -> dict[str, str]:
    """Return an Authorization: Bearer header when an API key is set."""
    if not api_key:
        return {}
    return {"Authorization": f"Bearer {api_key}"}


def load_config() -> Node:
    """Load the local Lemur endpoints and feature-model overrides."""
    feature_models = {
        "shell_fix": os.environ.get("CRAPSH_FIX_MODEL", "").strip(),
        "shell_completion": os.environ.get(
            "CRAPSH_COMPLETION_MODEL",
            "",
        ).strip(),
        "next_actions": os.environ.get("CRAPSH_PLAN_MODEL", "").strip(),
        "script_translation": os.environ.get(
            "CRAPSH_PLAN_MODEL",
            "",
        ).strip(),
        "log_summary": os.environ.get("CRAPSH_SUMMARIZE_MODEL", "").strip(),
        "shell_question": os.environ.get("CRAPSH_ASK_MODEL", "").strip(),
        "code_generation": os.environ.get("CRAPSH_GEN_MODEL", "").strip(),
        "code_review": os.environ.get("CRAPSH_REVIEW_MODEL", "").strip(),
        "fill_in_middle": os.environ.get("CRAPSH_FILL_MODEL", "").strip(),
    }
    menu_max_tokens_raw = os.environ.get(
        "CRAPSH_MENU_MAX_TOKENS",
        str(MENU_DEFAULT_MAX_TOKENS),
    ).strip()
    try:
        menu_max_tokens = int(menu_max_tokens_raw)
    except ValueError as error:
        raise ValueError(
            "CRAPSH_MENU_MAX_TOKENS must be an integer"
        ) from error
    if not 16 <= menu_max_tokens <= 512:
        raise ValueError(
            "CRAPSH_MENU_MAX_TOKENS must be between 16 and 512"
        )
    autopilot_reasoning_raw = os.environ.get(
        "CRAPSH_AUTOPILOT_REASONING",
        "1",
    ).strip().lower()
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
        raise ValueError(
            "CRAPSH_AUTOPILOT_REASONING must be a boolean"
        )
    autopilot_max_tokens_raw = os.environ.get(
        "CRAPSH_AUTOPILOT_MAX_TOKENS",
        str(AUTOPILOT_DEFAULT_MAX_TOKENS),
    ).strip()
    try:
        autopilot_max_tokens = int(autopilot_max_tokens_raw)
    except ValueError as error:
        raise ValueError(
            "CRAPSH_AUTOPILOT_MAX_TOKENS must be an integer"
        ) from error
    if not 64 <= autopilot_max_tokens <= 8192:
        raise ValueError(
            "CRAPSH_AUTOPILOT_MAX_TOKENS must be between 64 and 8192"
        )
    general_api = os.environ.get("CRAPSH_API_MODE", "openai").strip().lower()
    api_mode = os.environ.get("CRAPSH_API_MODE", general_api).strip().lower()
    if api_mode not in {"openai", "ollama", "auto", "google"}:
        api_mode = "openai"

    default_url = "http://127.0.0.1:8080"
    default_model = "qwen4-swift-iq4-xs"
    api_key = os.environ.get("CRAPSH_API_KEY", "").strip()
    if api_mode == "google":
        default_url = "https://generativelanguage.googleapis.com/v1beta/openai"
        default_model = os.environ.get("CRAPSH_MODEL", "").strip() or "gemini-flash-lite-latest"
        if not api_key:
            api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    else:
        default_model = os.environ.get("CRAPSH_MODEL", default_model).strip()

    summarize_model = feature_models["log_summary"]
    summarize_url = os.environ.get(
        "CRAPSH_SUMMARIZE_URL",
        "",
    ).strip().rstrip("/")
    feature_urls = {}
    if summarize_model and summarize_url and (api_mode != "google" or summarize_url not in {"http://127.0.0.1:8082", "http://localhost:8082"}):
        feature_urls["log_summary"] = summarize_url

    media_models = {
        command: os.environ.get(
            f"CRAPSH_{command.upper()}_MODEL",
            "",
        ).strip()
        for command in MEDIA_MODEL_DEFAULTS
    }

    system1_default = default_url if api_mode == "google" else "http://127.0.0.1:8083"
    system1_url = os.environ.get(
        "CRAPSH_SYSTEM1_URL",
        system1_default,
    ).rstrip("/")
    if api_mode == "google" and system1_url in {"http://127.0.0.1:8083", "http://localhost:8083"}:
        system1_url = default_url

    return Node(
        name="lemur",
        url=os.environ.get("CRAPSH_URL", default_url).rstrip("/"),
        model=default_model,
        timeout=float(os.environ.get("CRAPSH_TIMEOUT", "300.0")),
        api_mode=api_mode,
        feature_models={
            feature: model
            for feature, model in feature_models.items()
            if model
        },
        system1_url=system1_url,
        system1_model=os.environ.get(
            "CRAPSH_SYSTEM1_MODEL",
            "",
        ).strip(),
        feature_urls=feature_urls,
        media_models={
            command: model
            for command, model in media_models.items()
            if model
        },
        menu_max_tokens=menu_max_tokens,
        autopilot_reasoning=autopilot_reasoning_raw in {
            "1",
            "true",
            "yes",
            "on",
        },
        autopilot_max_tokens=autopilot_max_tokens,
        api_key=api_key,
    )


def ensure_state_dir() -> None:
    """Create the local capture directory with owner-only permissions."""
    STATE_DIR.mkdir(parents=True, mode=0o700, exist_ok=True)
    if STATE_DIR.is_dir():
        STATE_DIR.chmod(0o700)


def memory_enabled() -> bool:
    """Return whether persistent local memory is enabled for this session."""
    return os.environ.get("CRAPSH_MEMORY", "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def capture_memory(
    *,
    source: str,
    feature: str,
    kind: str,
    workspace: str,
    summary: str,
    tags: tuple[str, ...],
    files: tuple[str, ...],
    outcome: str,
    model: str,
) -> int | None:
    """Capture one bounded event without affecting the primary AI operation."""
    if not memory_enabled():
        return None
    import memory

    session_id = (
        os.environ.get("CRAPSH_MEMORY_SESSION_ID", "").strip()
        or f"process-{os.getpid()}"
    )
    try:
        store = memory.MemoryStore(memory.default_database_path())
        event = memory.MemoryEvent(
            source=source,
            feature=feature,
            kind=kind,
            workspace=workspace or os.getcwd(),
            summary=summary,
            tags=tags,
            files=files,
            outcome=outcome,
            session_id=session_id,
            model=model,
        )
        return store.capture(event)
    except (memory.MemoryError, OSError, subprocess.SubprocessError, ValueError) as error:
        print(f"[crapsh memory] Capture failed: {error}", file=sys.stderr)
        return None


def retrieve_memory(query: str, cwd: str | pathlib.Path) -> str:
    """Retrieve bounded, provenance-labeled memory for one local request."""
    if not memory_enabled():
        return ""
    import memory

    database = memory.default_database_path()
    if not database.exists():
        return ""
    try:
        max_results = int(
            os.environ.get(
                "CRAPSH_MEMORY_MAX_RESULTS",
                str(memory.DEFAULT_LIMIT),
            )
        )
        max_chars = int(
            os.environ.get(
                "CRAPSH_MEMORY_MAX_CHARS",
                str(memory.DEFAULT_RETRIEVAL_CHARS),
            )
        )
        hits = memory.MemoryStore(database).search(
            query,
            workspace=str(cwd),
            limit=max_results,
        )
        return memory.format_retrieval(hits, max_chars=max_chars)
    except (
        memory.MemoryError,
        OSError,
        subprocess.SubprocessError,
        ValueError,
    ) as error:
        print(f"[crapsh memory] Retrieval failed: {error}", file=sys.stderr)
        return ""


def append_retrieved_memory(
    prompt: str,
    query: str,
    cwd: str | pathlib.Path,
) -> str:
    """Append retrieved history to a prompt without making it authoritative."""
    context = retrieve_memory(query, cwd)
    return f"{prompt}\n\n{context}" if context else prompt


def model_for_feature(node: Node, task: str) -> str:
    """Return the feature model or the local endpoint default."""
    return node.feature_models.get(task, node.model)


def media_model_for(
    node: Node,
    command: str,
    cli_value: str | None,
) -> str:
    """Resolve one media-command model from CLI, config, then built-in."""
    if cli_value:
        return cli_value
    configured = node.media_models.get(command, "").strip()
    if configured:
        return configured
    return MEDIA_MODEL_DEFAULTS[command]


def url_for_feature(node: Node, task: str) -> str:
    """Return the feature endpoint or the Lemur default endpoint."""
    return node.feature_urls.get(task, node.url).rstrip("/")


def routing_hints(
    node: Node,
    task: str,
    routing_context: dict[str, typing.Any] | None,
) -> dict[str, typing.Any]:
    """Build future-proxy routing metadata for one local request."""
    return {
        "feature": task,
        "preferred_target": node.name,
        "preferred_model": model_for_feature(node, task),
        "local_only": True,
        "context": routing_context or {},
    }


def parse_kv_cache_tokens(metrics: str) -> int | None:
    """Parse the llama.cpp KV-cache token gauge."""
    for line in metrics.splitlines():
        fields = line.strip().split()
        if not fields or not fields[0].startswith("llamacpp:kv_cache_tokens"):
            continue
        try:
            used = float(fields[-1])
        except ValueError:
            continue
        if used >= 0:
            return int(used)
    return None


def cmd_context(node: Node, args: argparse.Namespace) -> int:
    """Print a compact live Lemur context gauge."""
    max_context = int(args.max_context)
    timeout = float(args.timeout)
    if max_context <= 0:
        print("ctx=--/--", file=sys.stderr)
        return 2

    used: int | None = None
    healthy = False
    try:
        health_url = f"{node.url}/health"
        with urllib.request.urlopen(health_url, timeout=timeout) as response:
            health = json.loads(response.read().decode("utf-8"))
        metrics_url = f"{node.url}/metrics"
        with urllib.request.urlopen(metrics_url, timeout=timeout) as response:
            metrics = response.read().decode("utf-8", errors="replace")
        used = parse_kv_cache_tokens(metrics)
        healthy = isinstance(health, dict) and health.get("status") == "ok"
    except (
        urllib.error.URLError,
        TimeoutError,
        json.JSONDecodeError,
        OSError,
        ValueError,
    ):
        healthy = False

    if not healthy:
        print(f"ctx=off/{max_context}")
        return 1
    if used is None:
        print(f"ctx=--/{max_context}")
        return 1
    used = min(max(used, 0), max_context)
    print(f"ctx={used}/{max_context}")
    return 0


def cmd_warm(node: Node, args: argparse.Namespace) -> int:
    """Warm the configured chat model with one tiny background-safe probe."""
    timeout = float(args.timeout)
    if timeout <= 0:
        raise ValueError("warm timeout must be positive")
    warm_node = dataclasses.replace(node, timeout=timeout)
    try:
        generate_local(
            warm_node,
            "Reply with one short word.",
            "Warm-up probe. Reply only OK.",
            json_mode=False,
            task="model_warmup",
            routing_context={"purpose": "shell_start_warmup"},
        )
    except (RuntimeError, OSError, ValueError):
        return 1
    return 0


def call_ollama_api(
    node: Node,
    prompt: str,
    system: str,
    json_mode: bool = False,
    task: str = "general",
    routing_context: dict[str, typing.Any] | None = None,
    reasoning: bool = False,
    max_tokens: int | None = None,
    temperature: float = 0.7,
    top_p: float = 0.9,
    stop: list[str] | None = None,
    seed: int | None = None,
) -> str:
    """Call the local Ollama-compatible /api/generate endpoint."""
    hints = routing_hints(node, task, routing_context)
    model = model_for_feature(node, task)
    base_url = url_for_feature(node, task)
    payload: dict[str, typing.Any] = {
        "model": model,
        "prompt": prompt,
        "system": system,
        "stream": False,
        "options": {"temperature": temperature, "top_p": top_p},
        "routing_hints": hints,
    }
    if stop:
        payload["options"]["stop"] = stop
    if seed is not None:
        payload["options"]["seed"] = seed
    if reasoning:
        payload["think"] = True
    if max_tokens is not None:
        payload["options"]["num_predict"] = max_tokens
    elif task in {"next_actions", "shell_question"}:
        payload["options"]["num_predict"] = node.menu_max_tokens
    if task == "model_warmup":
        payload["options"]["num_predict"] = 1
    if json_mode:
        payload["format"] = "json"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}/api/generate",
        data=data,
        headers={
            "Content-Type": "application/json",
            "X-Crapsh-Feature": task,
            "X-Crapsh-Preferred-Target": node.name,
            "X-Crapsh-Preferred-Model": model,
            "X-Crapsh-Local-Only": "true",
            **_auth_headers(node.api_key),
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=node.timeout) as response:
        body = json.loads(response.read().decode("utf-8"))
    if not isinstance(body, dict):
        raise ValueError("Local Ollama response is not a JSON object")
    return str(body.get("response", "")).strip()


_REASONING_STREAM_STARTED = False


def _open_reasoning_tty() -> typing.TextIO | None:
    """Open the controlling terminal for live reasoning display."""
    try:
        return open("/dev/tty", "w", encoding="utf-8")
    except OSError:
        return None


@contextmanager
def _reasoning_output(
    stream: typing.TextIO | None = None,
) -> typing.Iterator[typing.TextIO | None]:
    """Yield caller stream or a temporary controlling-tty handle."""
    opened = stream is None
    output = _open_reasoning_tty() if opened else stream
    try:
        yield output
    finally:
        if opened and output is not None:
            try:
                output.close()
            except OSError:
                pass


def stream_reasoning_start(stream: typing.TextIO | None = None) -> None:
    """Start one visible reasoning block."""
    global _REASONING_STREAM_STARTED
    if _REASONING_STREAM_STARTED:
        return
    _REASONING_STREAM_STARTED = True
    try:
        with _reasoning_output(stream) as output:
            if output is not None:
                output.write("\n[crapsh reasoning]\n")
                output.flush()
    except (OSError, UnicodeError):
        pass


def stream_reasoning_chunk(
    text: str,
    *,
    stream: typing.TextIO | None = None,
) -> None:
    """Write one bounded reasoning chunk to a visible stream."""
    chunk = text
    if not chunk or not chunk.strip():
        return
    marker = os.environ.get(
        "CRAPSH_AUTOPILOT_REASONING_MARKER",
        "",
    ).strip()
    if marker:
        marker_path = pathlib.Path(marker)
        try:
            marker_path.parent.mkdir(
                parents=True,
                mode=0o700,
                exist_ok=True,
            )
            marker_path.write_text(
                "started\n",
                encoding="utf-8",
            )
            marker_path.chmod(0o600)
        except OSError:
            pass
    if len(chunk) > 400:
        chunk = chunk[:397] + "..."
    try:
        with _reasoning_output(stream) as output:
            if output is not None:
                if not _REASONING_STREAM_STARTED:
                    stream_reasoning_start(output)
                output.write(chunk)
                output.flush()
    except (OSError, UnicodeError):
        pass


def stream_reasoning_end(stream: typing.TextIO | None = None) -> None:
    """Finish one visible reasoning block."""
    global _REASONING_STREAM_STARTED
    if not _REASONING_STREAM_STARTED:
        return
    try:
        with _reasoning_output(stream) as output:
            if output is not None:
                output.write("\n[crapsh reasoning complete]\n")
                output.flush()
    except (OSError, UnicodeError):
        pass
    _REASONING_STREAM_STARTED = False


def call_openai(
    node: Node,
    prompt: str,
    system: str,
    json_mode: bool = False,
    task: str = "general",
    routing_context: dict[str, typing.Any] | None = None,
    reasoning: bool = False,
    max_tokens: int | None = None,
    temperature: float = 0.7,
    top_p: float = 0.9,
    stop: list[str] | None = None,
    seed: int | None = None,
    reasoning_stream: typing.TextIO | None = None,
    on_reasoning: typing.Callable[[str], None] | None = None,
    on_content: typing.Callable[[str], None] | None = None,
    force_stream: bool = False,
) -> str:
    """Call the local OpenAI-compatible chat-completions endpoint."""
    del json_mode
    hints = routing_hints(node, task, routing_context)
    model = model_for_feature(node, task)
    base_url = url_for_feature(node, task)
    endpoint = (
        f"{base_url}/chat/completions"
        if base_url.endswith("/v1")
        else f"{base_url}/v1/chat/completions"
    )
    payload: dict[str, typing.Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ],
        "stream": False,
        "temperature": temperature,
        "top_p": top_p,
        "routing_hints": hints,
    }
    if stop:
        payload["stop"] = stop
    if seed is not None:
        payload["seed"] = seed
    callback_stream = on_reasoning is not None or on_content is not None
    if reasoning:
        payload["chat_template_kwargs"] = {"enable_thinking": True}
        stream_enabled = (
            callback_stream
            or force_stream
            or reasoning_stream is not None
            or os.environ.get(
                "CRAPSH_AUTOPILOT_REASONING_STREAM",
                "1",
            ).strip().lower()
            in {"1", "true", "yes", "on"}
        )
        if stream_enabled:
            payload["stream"] = True
    elif force_stream or callback_stream:
        payload["stream"] = True
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    elif task in {"next_actions", "shell_question"}:
        payload["max_tokens"] = node.menu_max_tokens
    if task == "model_warmup":
        payload["max_tokens"] = 1
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=data,
        headers={
            "Content-Type": "application/json",
            "X-Crapsh-Feature": task,
            "X-Crapsh-Preferred-Target": node.name,
            "X-Crapsh-Preferred-Model": model,
            "X-Crapsh-Local-Only": "true",
            **_auth_headers(node.api_key),
        },
        method="POST",
    )
    content_parts: list[str] = []
    stream_active = bool(payload.get("stream"))
    use_tty_reasoning = stream_active and not callback_stream
    if use_tty_reasoning:
        stream_reasoning_start(reasoning_stream)
    try:
        with urllib.request.urlopen(req, timeout=node.timeout) as response:
            if not stream_active:
                body = json.loads(response.read().decode("utf-8"))
            else:
                body = None
                raw_sse_text_parts: list[str] = []
                streamed_reasoning_parts: list[str] = []
                if reasoning_stream is not None and not callback_stream:
                    raw_lines = response.read().splitlines()
                else:
                    raw_lines = response
                for raw_line in raw_lines:
                    line = raw_line.decode(
                        "utf-8",
                        errors="replace",
                    )
                    raw_sse_text_parts.append(line)
                    if not line:
                        continue
                    for record in line.splitlines():
                        record = record.strip()
                        if not record:
                            continue
                        if record.startswith("{"):
                            body = json.loads(record)
                            break
                        if not record.startswith("data:"):
                            continue
                        data_text = record[5:].strip()
                        if data_text == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data_text)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(chunk, dict):
                            continue
                        choices = chunk.get("choices")
                        if not isinstance(choices, list) or not choices:
                            continue
                        first = choices[0]
                        if not isinstance(first, dict):
                            continue
                        delta = first.get("delta")
                        if not isinstance(delta, dict):
                            continue
                        reasoning_text = (
                            delta.get("reasoning_content")
                            or delta.get("reasoning")
                        )
                        if isinstance(reasoning_text, str) and reasoning_text:
                            streamed_reasoning_parts.append(reasoning_text)
                            if on_reasoning is not None:
                                on_reasoning(reasoning_text)
                            elif use_tty_reasoning:
                                stream_reasoning_chunk(
                                    reasoning_text,
                                    stream=reasoning_stream,
                                )
                        content_text = delta.get("content")
                        if isinstance(content_text, str) and content_text:
                            content_parts.append(content_text)
                            if on_content is not None:
                                on_content(content_text)
                        if not isinstance(content_text, str) or not content_text:
                            delta_text = delta.get("text")
                            if isinstance(delta_text, str) and delta_text:
                                content_parts.append(delta_text)
                                if on_content is not None:
                                    on_content(delta_text)
                            elif isinstance(first.get("text"), str):
                                content_parts.append(first["text"])
                                if on_content is not None:
                                    on_content(first["text"])
            if body is None and not content_parts:
                raw_sse_text = "\n".join(raw_sse_text_parts)
                streamed_reasoning = "".join(streamed_reasoning_parts)
                for raw_reasoning in re.findall(
                    r'"(?:reasoning_content|reasoning)"\s*:\s*"'
                    r'((?:[^"\\]|\\.)*)"',
                    raw_sse_text,
                ):
                    try:
                        decoded_reasoning = json.loads(
                            f'"{raw_reasoning}"'
                        )
                    except json.JSONDecodeError:
                        continue
                    if (
                        isinstance(decoded_reasoning, str)
                        and decoded_reasoning
                        and decoded_reasoning not in streamed_reasoning
                    ):
                        if on_reasoning is not None:
                            on_reasoning(decoded_reasoning)
                        elif use_tty_reasoning:
                            stream_reasoning_chunk(
                                decoded_reasoning,
                                stream=reasoning_stream,
                            )
                for raw_content in re.findall(
                    r'"content"\s*:\s*"((?:[^"\\]|\\.)*)"',
                    raw_sse_text,
                ):
                    try:
                        decoded = json.loads(f'"{raw_content}"')
                    except json.JSONDecodeError:
                        continue
                    if isinstance(decoded, str) and decoded:
                        content_parts.append(decoded)
                        if on_content is not None:
                            on_content(decoded)
    finally:
        if use_tty_reasoning:
            stream_reasoning_end(reasoning_stream)
    if body is not None:
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ValueError("Local OpenAI response has no choices")
        first = choices[0]
        if not isinstance(first, dict):
            raise ValueError("Local OpenAI choice is not an object")
        message = first.get("message")
        if not isinstance(message, dict):
            raise ValueError("Local OpenAI choice has no message")
        content = message.get("content")
        if not isinstance(content, str):
            raise ValueError("Local OpenAI message content is not text")
        return content.strip()
    content = "".join(content_parts).strip()
    if not content:
        raise ValueError("Local OpenAI stream has no content")
    return content


def call_local(
    node: Node,
    prompt: str,
    system: str,
    json_mode: bool = False,
    task: str = "general",
    routing_context: dict[str, typing.Any] | None = None,
    reasoning: bool = False,
    max_tokens: int | None = None,
    temperature: float = 0.7,
    top_p: float = 0.9,
    stop: list[str] | None = None,
    seed: int | None = None,
    reasoning_stream: typing.TextIO | None = None,
    on_reasoning: typing.Callable[[str], None] | None = None,
    on_content: typing.Callable[[str], None] | None = None,
    force_stream: bool = False,
) -> str:
    """Call the configured local API only."""
    api_mode = node.api_mode.strip().lower()
    if api_mode == "google":
        headers = {
            "Content-Type": "application/json",
            **_auth_headers(node.api_key),
        }
        base_url = url_for_feature(node, task)
        endpoint = (
            f"{base_url}/chat/completions"
            if base_url.endswith("/v1") or "/openai" in base_url
            else f"{base_url}/v1/chat/completions"
        )
        payload: dict[str, typing.Any] = {
            "model": model_for_feature(node, task),
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            "temperature": temperature,
            "top_p": top_p,
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if stop:
            payload["stop"] = stop
        if seed is not None:
            payload["seed"] = seed
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(endpoint, data=data, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=node.timeout) as response:
            body = json.loads(response.read().decode("utf-8"))
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ValueError("Google API response has no choices")
        message = choices[0].get("message")
        if not isinstance(message, dict):
            raise ValueError("Google API choice has no message")
        content = message.get("content")
        if not isinstance(content, str):
            raise ValueError("Google API message content is not text")
        return content.strip()

    if api_mode == "ollama":
        return call_ollama_api(
            node,
            prompt,
            system,
            json_mode=json_mode,
            task=task,
            routing_context=routing_context,
            reasoning=reasoning,
            max_tokens=max_tokens,
            temperature=temperature,
            top_p=top_p,
            stop=stop,
            seed=seed,
        )
    if api_mode == "openai":
        return call_openai(
            node,
            prompt,
            system,
            json_mode=json_mode,
            task=task,
            routing_context=routing_context,
            reasoning=reasoning,
            max_tokens=max_tokens,
            reasoning_stream=reasoning_stream,
            on_reasoning=on_reasoning,
            on_content=on_content,
            force_stream=force_stream,
        )
    try:
        return call_ollama_api(
            node,
            prompt,
            system,
            json_mode=json_mode,
            task=task,
            routing_context=routing_context,
            reasoning=reasoning,
            max_tokens=max_tokens,
        )
    except urllib.error.HTTPError as exc:
        if exc.code not in {404, 405}:
            raise
        return call_openai(
            node,
            prompt,
            system,
            json_mode=json_mode,
            task=task,
            routing_context=routing_context,
            reasoning=reasoning,
            max_tokens=max_tokens,
            temperature=temperature,
            top_p=top_p,
            stop=stop,
            seed=seed,
            reasoning_stream=reasoning_stream,
            on_reasoning=on_reasoning,
            on_content=on_content,
            force_stream=force_stream,
        )


def generate_local(
    node: Node,
    prompt: str,
    system: str,
    json_mode: bool = False,
    task: str = "general",
    routing_context: dict[str, typing.Any] | None = None,
    reasoning: bool = False,
    max_tokens: int | None = None,
    temperature: float = 0.7,
    top_p: float = 0.9,
    stop: list[str] | None = None,
    seed: int | None = None,
    reasoning_stream: typing.TextIO | None = None,
    on_reasoning: typing.Callable[[str], None] | None = None,
    on_content: typing.Callable[[str], None] | None = None,
    force_stream: bool = False,
) -> tuple[str, str]:
    """Generate once from the local Lemur endpoint."""
    try:
        result = call_local(
            node,
            prompt,
            system,
            json_mode=json_mode,
            task=task,
            routing_context=routing_context,
            reasoning=reasoning,
            max_tokens=max_tokens,
            temperature=temperature,
            top_p=top_p,
            stop=stop,
            seed=seed,
            reasoning_stream=reasoning_stream,
            on_reasoning=on_reasoning,
            on_content=on_content,
            force_stream=force_stream,
        )
        return result, node.name
    except (
        urllib.error.URLError,
        TimeoutError,
        json.JSONDecodeError,
        OSError,
        ValueError,
    ) as exc:
        raise RuntimeError(
            f"Local Lemur inference failed: {exc}"
        ) from exc


def parse_json_object(raw: str) -> dict[str, typing.Any]:
    text = raw.strip()
    if text.startswith("```"):
        lines = [
            line
            for line in text.splitlines()
            if not line.strip().startswith("```")
        ]
        text = "\n".join(lines).strip()
    obj = json.loads(text)
    if not isinstance(obj, dict):
        raise ValueError("Expected JSON object")
    return obj


def is_destructive(cmd: str) -> bool:
    """Return whether a command contains a known destructive operation."""
    lowered = cmd.lower()
    if re.search(r"\bdrop\s+(?:table|database)\b", lowered):
        return True
    for separator in re.split(r"(?:&&|\|\||;|\|)", cmd):
        try:
            tokens = shlex.split(separator.strip(), comments=False, posix=True)
        except ValueError:
            continue
        if not tokens:
            continue
        executable = pathlib.PurePosixPath(tokens[0]).name.lower()
        arguments = tokens[1:]
        if executable == "rm":
            option_text = "".join(
                argument[1:].lower()
                for argument in arguments
                if argument.startswith("-") and argument != "--"
            )
            if "r" in option_text or "f" in option_text:
                return True
        if executable == "git":
            if "reset" in arguments and "--hard" in arguments:
                return True
            if "clean" in arguments:
                if any(
                    argument.startswith("-")
                    and "f" in argument.lstrip("-").lower()
                    for argument in arguments
                ):
                    return True
        if executable == "find" and "-delete" in arguments:
            return True
        if executable == "chmod":
            if any(
                argument in {"-r", "--recursive"}
                or argument.startswith("--recursive")
                or (
                    argument.startswith("-")
                    and "r" in argument.lstrip("-").lower()
                )
                for argument in arguments
            ):
                return True
        if executable == "dd":
            return True
        if executable.startswith("mkfs"):
            return True
    return False


def chunk_lines(lines: list[str], chunk_size: int = 80) -> list[str]:
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    return [
        "\n".join(lines[index : index + chunk_size])
        for index in range(0, len(lines), chunk_size)
    ]


def bound_summary_prompt(text: str, max_chars: int = 24000) -> str:
    """Limit one summarization prompt while preserving the newest tail."""
    if max_chars <= 0:
        raise ValueError("max_chars must be positive")
    if len(text) <= max_chars:
        return text
    marker = "[... earlier content omitted ...]\n"
    available = max_chars - len(marker)
    if available <= 0:
        return marker[:max_chars]
    return marker + text[-available:]


def deterministic_summary_status(exit_code: int | None) -> str:
    """Return the authoritative status implied by one Unix exit code."""
    if exit_code is None:
        return "unknown"
    if exit_code == 0:
        return "pass"
    return "fail"


def summary_has_failure_text(summary: str, raw_evidence: str) -> bool:
    """Return whether text contains failure markers worth classification."""
    evidence = f"{summary}\n{raw_evidence}"
    evidence = re.sub(
        r"\b0\s+(?:errors?|failures?)\b",
        "",
        evidence,
        flags=re.IGNORECASE,
    )
    evidence = re.sub(
        r"\bno\s+(?:errors?|failures?)\b",
        "",
        evidence,
        flags=re.IGNORECASE,
    )
    return re.search(
        (
            r"\b(?:fail(?:ed|ure|ures|ing)?|fatal|exception|panic|"
            r"errors?|not\s+ok)\b"
        ),
        evidence,
        flags=re.IGNORECASE,
    ) is not None


def summary_needs_outcome_classification(
    exit_code: int | None,
    summary: str,
    raw_evidence: str,
) -> bool:
    """Return whether one summary needs a small-model outcome check."""
    if exit_code is not None:
        return (
            exit_code == 0
            and summary_has_failure_text(summary, raw_evidence)
        )
    return bool(summary.strip() or raw_evidence.strip())


def maybe_probability_to_outcome(probability: float) -> str:
    """Map a System One yes/no probability to a pass/fail/unclear outcome."""
    if not math.isfinite(probability):
        return "unclear"
    if probability >= 0.75:
        return "pass"
    if probability <= 0.25:
        return "fail"
    return "unclear"


def classify_summary_outcome(
    node: Node,
    *,
    summary: str,
    raw_evidence: str,
    exit_code: int | None,
    cmd: str,
    cwd: str,
) -> str:
    """Classify ambiguous evidence through the purpose-built System One."""
    piped_context = (
        "summary:\n"
        f"{bound_summary_prompt(summary, 4000)}\n"
        "raw_evidence:\n"
        f"{bound_summary_prompt(raw_evidence, 4000)}"
    )
    payload = build_maybe_payload(
        question="Does the evidence support a successful command result?",
        cwd=cwd,
        piped_context=piped_context,
        last_cmd=cmd,
        exit_code=exit_code,
    )
    probability = call_maybe(node, payload)
    return maybe_probability_to_outcome(probability)


def cmd_fix(node: Node, args: argparse.Namespace) -> int:
    stderr_text = ""
    if args.stderr_file and pathlib.Path(args.stderr_file).exists():
        raw_lines = pathlib.Path(args.stderr_file).read_text(
            encoding="utf-8",
            errors="replace",
        ).splitlines()
        stderr_text = "\n".join(raw_lines[-args.max_lines :])

    system = (
        "You are a Unix shell diagnostician. Return ONLY JSON: "
        '{"cmd": "fixed command", "reason": "short reason"}.'
    )
    prompt = (
        f"Failed command: {args.cmd}\n"
        f"Exit code: {args.exit_code}\n"
        f"Stderr:\n{stderr_text}"
    )
    prompt = append_retrieved_memory(
        prompt,
        f"repair failed shell command {args.cmd}",
        os.getcwd(),
    )
    try:
        raw, node_name = generate_local(
            node,
            prompt,
            system,
            json_mode=True,
            task="shell_fix",
            routing_context={
                "cwd": os.getcwd(),
                "exit_code": args.exit_code,
                "output_tail": stderr_text,
            },
        )
        parsed = parse_json_object(raw)
        suggestion = str(parsed.get("cmd", "")).strip()
        reason = str(parsed.get("reason", "")).strip()
    except Exception as exc:
        print(
            json.dumps(
                {
                    "cmd": "",
                    "reason": str(exc),
                    "node": "none",
                    "destructive": False,
                }
            )
        )
        return 1

    result = {
        "cmd": suggestion,
        "reason": reason,
        "node": node_name,
        "destructive": is_destructive(suggestion),
    }
    capture_memory(
        source="crapsh",
        feature="fix",
        kind="outcome",
        workspace=os.getcwd(),
        summary=(
            f"Failed shell command with exit {args.exit_code}; "
            f"suggested a repair. Reason: {reason or 'none'}"
        ),
        tags=("shell", "repair"),
        files=(),
        outcome="success" if suggestion else "unknown",
        model=node.model,
    )
    print(json.dumps(result))
    return 0


def _completion_placeholder_matches(
    command: str,
) -> list[tuple[int, int, str]]:
    """Return non-overlapping placeholder spans in source order."""
    matches: list[tuple[int, int, str]] = []
    for regex_match in re.finditer(r"\{\{([^{}]+)\}\}", command):
        matches.append(
            (
                regex_match.start(),
                regex_match.end(),
                regex_match.group(1).strip(),
            )
        )
    for quote in re.finditer(r"""(["'])(.*?)\1""", command):
        quoted = quote.group(2)
        for regex_match in re.finditer(r"<([^<>]+)>", quoted):
            name = regex_match.group(1).strip()
            start = quote.start(2) + regex_match.start()
            end = quote.start(2) + regex_match.end()
            matches.append((start, end, name))

    spans: list[tuple[int, int, str]] = []
    previous_end = -1
    for match in sorted(matches):
        start, end, name = match
        if start >= previous_end and name:
            spans.append(match)
            previous_end = end
    return spans


def completion_placeholders(command: str) -> list[str]:
    """Return unique placeholder labels in one command, in source order."""
    placeholders: list[str] = []
    for _, _, name in _completion_placeholder_matches(command):
        if name not in placeholders:
            placeholders.append(name)
    return placeholders


def completion_preserves_template(original: str, completed: str) -> bool:
    """Return whether a completion changed only placeholder spans."""
    parts: list[str] = []
    cursor = 0
    for start, end, _ in _completion_placeholder_matches(original):
        parts.append(re.escape(original[cursor:start]))
        parts.append(r"[^\n]+?")
        cursor = end
    parts.append(re.escape(original[cursor:]))
    return re.fullmatch("".join(parts), completed) is not None


def cmd_complete(node: Node, args: argparse.Namespace) -> int:
    placeholders = completion_placeholders(args.buffer)
    system = (
        "Complete the partial Unix shell command. "
        "Output ONLY the completed command line, nothing else."
    )
    if placeholders:
        system += (
            " Placeholder-aware mode: replace only the blank placeholder "
            f"fields {', '.join(placeholders)} using the cwd and command "
            "context. Preserve every other token, option, quote, pipe, and "
            "redirection. Do not invent a value when none can be inferred; "
            "leave that field unchanged."
        )
    prompt = f"cwd: {args.cwd}\npartial: {args.buffer}"
    try:
        raw, _ = generate_local(
            node,
            prompt,
            system,
            json_mode=False,
            task="shell_completion",
            routing_context={
                "cwd": args.cwd,
                "partial_command": args.buffer,
                "placeholders": placeholders,
            },
        )
    except Exception:
        print(args.buffer)
        return 1

    completed = raw.splitlines()[0].strip() if raw else args.buffer
    unresolved = completion_placeholders(completed) if placeholders else []
    if unresolved:
        reason = "Unresolved placeholder(s): " + ", ".join(unresolved)
        print(f"[crapsh] {reason}", file=sys.stderr)
        return 1
    if placeholders and not completion_preserves_template(
        args.buffer,
        completed,
    ):
        reason = "Completion changed non-placeholder text"
        print(f"[crapsh] {reason}", file=sys.stderr)
        return 1
    print(completed)
    return 0


def cmd_summarize(node: Node, args: argparse.Namespace) -> int:
    ensure_state_dir()

    if args.log_file:
        log_path = pathlib.Path(args.log_file)
        if not log_path.exists():
            print(f"Log file not found: {log_path}", file=sys.stderr)
            return 1
        lines = log_path.read_text(
            encoding="utf-8",
            errors="replace",
        ).splitlines()
    else:
        log_path = None
        lines = sys.stdin.read().splitlines()

    raw_text = "\n".join(lines)
    exit_code = getattr(args, "exit_code", None)
    if exit_code is not None:
        try:
            exit_code = int(exit_code)
        except (TypeError, ValueError):
            exit_code = None
    cmd = str(getattr(args, "cmd", "")).strip()
    cwd = str(getattr(args, "cwd", "")).strip()
    exit_label = (
        str(exit_code) if exit_code is not None else "unknown"
    )

    guide = str(getattr(args, "guide", "")).strip()

    if len(lines) <= args.threshold and not guide:
        status = deterministic_summary_status(exit_code)
        if summary_needs_outcome_classification(
            exit_code,
            "",
            raw_text,
        ):
            try:
                status = classify_summary_outcome(
                    node,
                    summary="",
                    raw_evidence=raw_text,
                    exit_code=exit_code,
                    cmd=cmd,
                    cwd=cwd or ".",
                )
            except (RuntimeError, ValueError):
                status = "unclear"
        digest = raw_text
        LAST_DIGEST.write_text(digest, encoding="utf-8")
        capture_memory(
            source="crapsh",
            feature="summarize",
            kind="outcome",
            workspace=cwd or ".",
            summary=(
                f"Command output summarized as {status}; "
                f"exit_code={exit_label}; lines={len(lines)}"
            ),
            tags=("shell", "summary"),
            files=(),
            outcome=(
                "success" if status == "pass" else
                "failure" if status == "fail" else
                "unknown"
            ),
            model=node.model,
        )
        print(f"status={status} exit_code={exit_label}")
        print(digest)
        return 0


    system = (
        "Summarize the following content. Produce a crisp 5-10 line "
        "digest. State key findings, evidence, and important details. "
        "Follow any user guidance provided."
    )
    content_to_summarize = "\n".join(lines[-5000:])
    if guide:
        content_to_summarize = f"{guide}\n\n---\n\n{content_to_summarize}"
    prompt = bound_summary_prompt(content_to_summarize)
    try:
        digest, node_name = generate_local(
            node,
            prompt,
            system,
            json_mode=False,
            task="log_summary",
            routing_context={
                "cwd": cwd or ".",
                "line_count": len(lines),
                "log_file": str(log_path) if log_path else "stdin",
                "cmd": cmd,
                "exit_code": exit_code,
            },
        )
    except Exception as exc:
        status = deterministic_summary_status(exit_code)
        print(f"status={status} exit_code={exit_label}")
        print(f"[crapsh] Summarization failed: {exc}", file=sys.stderr)
        return 1

    status = deterministic_summary_status(exit_code)
    if summary_needs_outcome_classification(
        exit_code,
        digest,
        raw_text,
    ):
        try:
            status = classify_summary_outcome(
                node,
                summary=digest,
                raw_evidence=raw_text,
                exit_code=exit_code,
                cmd=cmd,
                cwd=cwd or ".",
            )
        except (RuntimeError, ValueError):
            status = "unclear"

    raw_label = str(log_path) if log_path else "stdin"
    header = (
        f"[crapsh firewall: {len(lines)} lines -> "
        f"status={status} exit_code={exit_label} digest via "
        f"{node_name} | raw: {raw_label}]"
    )
    output = f"{header}\n{digest}"
    LAST_DIGEST.write_text(output, encoding="utf-8")
    capture_memory(
        source="crapsh",
        feature="summarize",
        kind="outcome",
        workspace=cwd or ".",
        summary=(
            f"Command output summarized as {status}; "
            f"exit_code={exit_label}; lines={len(lines)}"
        ),
        tags=("shell", "summary"),
        files=(),
        outcome=(
            "success" if status == "pass" else
            "failure" if status == "fail" else
            "unknown"
        ),
        model=node.model,
    )
    print(output)
    return 0


def clean_plan_actions(actions: object) -> list[dict[str, str]]:
    if not isinstance(actions, list):
        return []
    cleaned: list[dict[str, str]] = []
    for action in actions:
        if not isinstance(action, dict):
            continue
        label = str(action.get("label", "")).strip()
        command = str(action.get("cmd", "")).strip()
        if command:
            cleaned.append({"label": label or "Run command", "cmd": command})
    return cleaned


def clean_menu_candidates(actions: object) -> list[dict[str, str]]:
    """Normalize bounded, one-line menu candidates without executing them."""
    cleaned: list[dict[str, str]] = []
    seen: set[str] = set()
    for action in clean_plan_actions(actions):
        label = " ".join(action["label"].split())
        command = action["cmd"].strip()
        if (
            not label
            or not command
            or "\n" in command
            or "\r" in command
            or is_destructive(command)
            or command in seen
        ):
            continue
        seen.add(command)
        cleaned.append({"label": label, "cmd": command})
        if len(cleaned) == MENU_CANDIDATE_LIMIT:
            break
    return cleaned


def clean_ask_actions(parsed: object) -> list[dict[str, str]]:
    """Normalize command actions and alternative command choices."""
    if not isinstance(parsed, dict):
        return []
    actions = clean_plan_actions(parsed.get("actions"))
    choices = parsed.get("choices")
    if not isinstance(choices, list):
        return actions

    for choice in choices:
        if isinstance(choice, str):
            label = choice.strip()
            command = label
        elif isinstance(choice, dict):
            label = str(
                choice.get(
                    "label",
                    choice.get("command", choice.get("cmd", "")),
                )
            ).strip()
            command = str(
                choice.get(
                    "cmd",
                    choice.get("command", choice.get("value", "")),
                )
            ).strip()
        else:
            continue
        if command:
            actions.append({"label": label or command, "cmd": command})
    return clean_menu_candidates(actions)


def load_ask_history(path: pathlib.Path | None) -> list[dict[str, str]]:
    """Read one validated, bounded per-shell ask transcript."""
    if path is None or not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8", errors="strict"))
    if not isinstance(raw, list):
        raise ValueError("Ask history is not a JSON list")
    history: list[dict[str, str]] = []
    for item in raw:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("question"), str)
            or not isinstance(item.get("answer"), str)
            or not isinstance(item.get("commands"), str)
        ):
            raise ValueError("Ask history contains an invalid turn")
        piped_context = item.get("piped_context", "")
        if not isinstance(piped_context, str):
            raise ValueError("Ask history contains an invalid piped context")
        history.append(
            {
                "question": item["question"],
                "answer": item["answer"],
                "commands": item["commands"],
                "piped_context": piped_context,
            }
        )
    return history[-ASK_HISTORY_LIMIT:]


def format_ask_history(history: list[dict[str, str]]) -> str:
    """Format recent ask turns within the model context cap."""
    turns = [
        (
            f"Q: {turn['question']}\n"
            f"A: {turn['answer']}"
            + (
                f"\nPiped context:\n{turn.get('piped_context', '')}"
                if turn.get("piped_context", "")
                else ""
            )
            + (
                f"\nCommands: {turn['commands']}"
                if turn["commands"]
                else ""
            )
        )
        for turn in history
    ]
    text = "\n\n".join(turns)
    if len(text) <= ASK_HISTORY_MAX_CHARS:
        return text
    marker = "[... earlier ask turns omitted ...]\n"
    return marker + text[-(ASK_HISTORY_MAX_CHARS - len(marker)) :]


def load_maybe_history(path: pathlib.Path | None) -> list[dict[str, str]]:
    """Read one validated per-Zsh maybe transcript."""
    if path is None or not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8", errors="strict"))
    if not isinstance(raw, list):
        raise ValueError("Maybe history is not a JSON list")
    history: list[dict[str, str]] = []
    for item in raw:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("question"), str)
            or not isinstance(item.get("answer"), str)
        ):
            raise ValueError("Maybe history contains an invalid turn")
        piped_context = item.get("piped_context", "")
        if not isinstance(piped_context, str):
            raise ValueError(
                "Maybe history contains an invalid piped context"
            )
        history.append(
            {
                "question": item["question"],
                "answer": item["answer"],
                "piped_context": piped_context,
            }
        )
    return history[-MAYBE_HISTORY_LIMIT:]


def format_maybe_history(history: list[dict[str, str]]) -> str:
    """Format recent maybe turns within the model context cap."""
    turns = [
        (
            f"Q: {turn['question']}\n"
            f"A: {turn['answer']}"
            + (
                f"\nPiped context:\n{turn.get('piped_context', '')}"
                if turn.get("piped_context", "")
                else ""
            )
        )
        for turn in history
    ]
    text = "\n\n".join(turns)
    if len(text) <= MAYBE_HISTORY_MAX_CHARS:
        return text
    marker = "[... earlier maybe turns omitted ...]\n"
    return marker + text[-(MAYBE_HISTORY_MAX_CHARS - len(marker)) :]


def save_maybe_turn(
    path: pathlib.Path | None,
    question: str,
    answer: str,
    piped_context: str = "",
) -> None:
    """Atomically append one bounded maybe turn with private permissions."""
    if path is None:
        return
    history = load_maybe_history(path)
    history.append(
        {
            "question": question,
            "answer": answer,
            "piped_context": piped_context,
        }
    )
    history = history[-MAYBE_HISTORY_LIMIT:]
    ensure_state_dir()
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    path.parent.chmod(0o700)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps(history, ensure_ascii=True),
        encoding="utf-8",
    )
    temporary.chmod(0o600)
    temporary.replace(path)
    path.chmod(0o600)


def load_risk_history(path: pathlib.Path | None) -> list[dict[str, str]]:
    """Read one validated per-Zsh risk transcript."""
    if path is None or not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8", errors="strict"))
    if not isinstance(raw, list):
        raise ValueError("Risk history is not a JSON list")
    history: list[dict[str, str]] = []
    for item in raw:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("operation"), str)
            or not isinstance(item.get("answer"), str)
        ):
            raise ValueError("Risk history contains an invalid turn")
        piped_context = item.get("piped_context", "")
        if not isinstance(piped_context, str):
            raise ValueError(
                "Risk history contains an invalid piped context"
            )
        history.append(
            {
                "operation": item["operation"],
                "answer": item["answer"],
                "piped_context": piped_context,
            }
        )
    return history[-RISK_HISTORY_LIMIT:]


def format_risk_history(history: list[dict[str, str]]) -> str:
    """Format recent risk turns within the model context cap."""
    turns = [
        (
            f"Q: {turn['operation']}\n"
            f"A: {turn['answer']}"
            + (
                f"\nPiped context:\n{turn.get('piped_context', '')}"
                if turn.get("piped_context", "")
                else ""
            )
        )
        for turn in history
    ]
    text = "\n\n".join(turns)
    if len(text) <= RISK_HISTORY_MAX_CHARS:
        return text
    marker = "[... earlier risk turns omitted ...]\n"
    return marker + text[-(RISK_HISTORY_MAX_CHARS - len(marker)) :]


def save_risk_turn(
    path: pathlib.Path | None,
    operation: str,
    answer: str,
    piped_context: str = "",
) -> None:
    """Atomically append one bounded risk turn with private permissions."""
    if path is None:
        return
    history = load_risk_history(path)
    history.append(
        {
            "operation": operation,
            "answer": answer,
            "piped_context": piped_context,
        }
    )
    history = history[-RISK_HISTORY_LIMIT:]
    ensure_state_dir()
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    path.parent.chmod(0o700)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps(history, ensure_ascii=True),
        encoding="utf-8",
    )
    temporary.chmod(0o600)
    temporary.replace(path)
    path.chmod(0o600)


def load_triage_history(path: pathlib.Path | None) -> list[dict[str, str]]:
    """Read one validated per-Zsh triage transcript."""
    if path is None or not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8", errors="strict"))
    if not isinstance(raw, list):
        raise ValueError("Triage history is not a JSON list")
    history: list[dict[str, str]] = []
    for item in raw:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("request"), str)
            or not isinstance(item.get("answer"), str)
        ):
            raise ValueError("Triage history contains an invalid turn")
        piped_context = item.get("piped_context", "")
        if not isinstance(piped_context, str):
            raise ValueError(
                "Triage history contains an invalid piped context"
            )
        history.append(
            {
                "request": item["request"],
                "answer": item["answer"],
                "piped_context": piped_context,
            }
        )
    return history[-TRIAGE_HISTORY_LIMIT:]


def format_triage_history(history: list[dict[str, str]]) -> str:
    """Format recent triage turns within the model context cap."""
    turns = [
        (
            f"Q: {turn['request']}\n"
            f"A: {turn['answer']}"
            + (
                f"\nPiped context:\n{turn.get('piped_context', '')}"
                if turn.get("piped_context", "")
                else ""
            )
        )
        for turn in history
    ]
    text = "\n\n".join(turns)
    if len(text) <= TRIAGE_HISTORY_MAX_CHARS:
        return text
    marker = "[... earlier triage turns omitted ...]\n"
    return marker + text[-(TRIAGE_HISTORY_MAX_CHARS - len(marker)) :]


def save_triage_turn(
    path: pathlib.Path | None,
    request: str,
    answer: str,
    piped_context: str = "",
) -> None:
    """Atomically append one bounded triage turn with private permissions."""
    if path is None:
        return
    history = load_triage_history(path)
    history.append(
        {
            "request": request,
            "answer": answer,
            "piped_context": piped_context,
        }
    )
    history = history[-TRIAGE_HISTORY_LIMIT:]
    ensure_state_dir()
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    path.parent.chmod(0o700)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps(history, ensure_ascii=True),
        encoding="utf-8",
    )
    temporary.chmod(0o600)
    temporary.replace(path)
    path.chmod(0o600)


def load_gen_history(path: pathlib.Path | None) -> list[dict[str, str]]:
    """Read one validated per-Zsh generation transcript."""
    if path is None or not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8", errors="strict"))
    if not isinstance(raw, list):
        raise ValueError("Gen history is not a JSON list")
    history: list[dict[str, str]] = []
    for item in raw:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("prompt"), str)
            or not isinstance(item.get("answer"), str)
        ):
            raise ValueError("Gen history contains an invalid turn")
        piped_context = item.get("piped_context", "")
        if not isinstance(piped_context, str):
            raise ValueError(
                "Gen history contains an invalid piped context"
            )
        history.append(
            {
                "prompt": item["prompt"],
                "answer": item["answer"],
                "piped_context": piped_context,
            }
        )
    return history[-GEN_HISTORY_LIMIT:]


def format_gen_history(history: list[dict[str, str]]) -> str:
    """Format recent generation turns within the model context cap."""
    turns = [
        (
            f"Q: {turn['prompt']}\n"
            f"A: {turn['answer']}"
            + (
                f"\nPiped context:\n{turn.get('piped_context', '')}"
                if turn.get("piped_context", "")
                else ""
            )
        )
        for turn in history
    ]
    text = "\n\n".join(turns)
    if len(text) <= GEN_HISTORY_MAX_CHARS:
        return text
    marker = "[... earlier generation turns omitted ...]\n"
    return marker + text[-(GEN_HISTORY_MAX_CHARS - len(marker)) :]


def save_gen_turn(
    path: pathlib.Path | None,
    prompt: str,
    answer: str,
    piped_context: str = "",
) -> None:
    """Atomically append one bounded generation turn with private permissions."""
    if path is None:
        return
    history = load_gen_history(path)
    history.append(
        {
            "prompt": prompt,
            "answer": answer,
            "piped_context": piped_context,
        }
    )
    history = history[-GEN_HISTORY_LIMIT:]
    ensure_state_dir()
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    path.parent.chmod(0o700)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps(history, ensure_ascii=True),
        encoding="utf-8",
    )
    temporary.chmod(0o600)
    temporary.replace(path)
    path.chmod(0o600)


def bound_ask_piped_context(text: str) -> str:
    """Bound piped context while retaining both head and tail evidence."""
    text = text.strip()
    if len(text) <= ASK_PIPED_CONTEXT_MAX_CHARS:
        return text
    marker = "\n[... piped content omitted ...]\n"
    available = ASK_PIPED_CONTEXT_MAX_CHARS - len(marker)
    head_size = available // 2
    tail_size = available - head_size
    return text[:head_size] + marker + text[-tail_size:]


def read_piped_context(args: argparse.Namespace) -> str:
    """Read piped context from an explicit file or non-TTY stdin."""
    stdin_file = getattr(args, "stdin_file", None)
    text = ""
    if stdin_file is not None:
        try:
            text = pathlib.Path(stdin_file).read_text(
                encoding="utf-8",
                errors="replace",
            )
        except OSError as error:
            raise ValueError(f"Piped context unavailable: {error}") from error
    elif not sys.stdin.isatty():
        try:
            text = sys.stdin.read()
        except (OSError, UnicodeError) as error:
            raise ValueError(f"Piped context unavailable: {error}") from error
    return bound_ask_piped_context(text)


def bound_qa_text(text: str) -> str:
    """Bound QA file text while preserving head and tail evidence."""
    if len(text) <= QA_FILE_CONTEXT_MAX_CHARS:
        return text
    marker = "\n[... file content omitted ...]\n"
    available = QA_FILE_CONTEXT_MAX_CHARS - len(marker)
    head_size = available // 2
    tail_size = available - head_size
    return text[:head_size] + marker + text[-tail_size:]


def qa_finding(
    severity: str,
    file: str,
    line: int,
    message: str,
    fix: str = "",
) -> dict[str, object]:
    """Create one normalized deterministic QA finding."""
    return {
        "severity": severity,
        "file": file,
        "line": max(line, 0),
        "message": message,
        "fix": fix,
    }


def run_builtin_qa(
    path: pathlib.Path,
    text: str,
) -> list[dict[str, object]]:
    """Run bounded local syntax and format checks for one text file."""
    findings: list[dict[str, object]] = []
    suffix = path.suffix.lower()

    if suffix == ".py":
        try:
            compile(text, str(path), "exec")
        except SyntaxError as error:
            findings.append(
                qa_finding(
                    "high",
                    str(path),
                    error.lineno or 0,
                    f"Python SyntaxError: {error.msg}",
                    "Correct the Python syntax before QA is complete.",
                )
            )
    elif suffix == ".json":
        try:
            json.loads(text)
        except json.JSONDecodeError as error:
            findings.append(
                qa_finding(
                    "high",
                    str(path),
                    error.lineno,
                    f"JSON decode error: {error.msg}",
                    "Correct the JSON syntax.",
                )
            )
    elif suffix == ".toml":
        try:
            tomllib.loads(text)
        except tomllib.TOMLDecodeError as error:
            findings.append(
                qa_finding(
                    "high",
                    str(path),
                    0,
                    f"TOML decode error: {error}",
                    "Correct the TOML syntax.",
                )
            )
    elif suffix in {".ini", ".cfg"}:
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read_string(text, source=str(path))
        except configparser.Error as error:
            findings.append(
                qa_finding(
                    "high",
                    str(path),
                    0,
                    f"INI parse error: {error}",
                    "Correct the INI syntax.",
                )
            )

    if suffix in {".sh", ".bash"}:
        shellcheck = shutil.which("shellcheck")
        if shellcheck:
            result = subprocess.run(
                [
                    shellcheck,
                    "-S",
                    "style",
                    "-f",
                    "gcc",
                    "-s",
                    "bash",
                    "--",
                    str(path),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            for raw_line in result.stdout.splitlines():
                parts = raw_line.split(":", 4)
                if len(parts) < 5:
                    continue
                try:
                    line = int(parts[1])
                except ValueError:
                    line = 0
                severity_text = parts[3].strip().lower()
                severity = (
                    "high"
                    if severity_text == "error"
                    else "medium"
                    if severity_text == "warning"
                    else "low"
                )
                message = parts[4].strip()
                findings.append(
                    qa_finding(
                        severity,
                        str(path),
                        line,
                        f"ShellCheck: {message}",
                        "Correct the shell script diagnostic.",
                    )
                )

    if suffix == ".zsh":
        zsh = shutil.which("zsh")
        if zsh:
            result = subprocess.run(
                [zsh, "-n", "--", str(path)],
                capture_output=True,
                text=True,
                check=False,
            )
            if result.returncode != 0:
                findings.append(
                    qa_finding(
                        "high",
                        str(path),
                        0,
                        "Zsh syntax check failed: "
                        + (result.stderr.strip() or "invalid Zsh syntax"),
                        "Correct the Zsh syntax.",
                    )
                )

    return findings


def choose_change_review_scope(cwd: str) -> tuple[str, str] | None:
    """Choose dirty/staged/commit scope using fzf or a terminal fallback."""
    git = shutil.which("git")
    fzf = shutil.which("fzf")
    if git is None:
        raise ValueError("Git is unavailable")
    log_result = subprocess.run(
        [
            git,
            "-C",
            cwd,
            "log",
            "-30",
            "--format=%h %ad %s",
            "--date=short",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if log_result.returncode != 0:
        raise ValueError(
            log_result.stderr.strip() or "git log failed"
        )
    menu_lines = [
        "Working tree (dirty) :: working",
        "Staged changes :: staged",
        "Latest commit :: commit:HEAD",
    ]
    for line in log_result.stdout.splitlines():
        text = line.strip()
        if not text:
            continue
        commit = text.split(" ", 1)[0]
        menu_lines.append(f"{text} :: commit:{commit}")
    if fzf:
        try:
            selected = subprocess.run(
                [
                    fzf,
                    "--prompt=change-review> ",
                    "--height=40%",
                    "--reverse",
                    "--select-1",
                    "--exit-0",
                ],
                input="\n".join(menu_lines),
                text=True,
                capture_output=True,
                check=False,
            )
        except OSError as error:
            raise ValueError(f"fzf unavailable: {error}") from error
        if selected.returncode not in {0}:
            return None
        line = selected.stdout.strip()
    else:
        try:
            tty = open("/dev/tty", "r+", encoding="utf-8")
        except OSError as error:
            raise ValueError(
                f"No fzf and no controlling terminal: {error}"
            ) from error
        with tty:
            for index, menu_line in enumerate(menu_lines, 1):
                print(f"[{index}] {menu_line}", file=tty)
            print(
                "Select number (Enter to cancel): ",
                end="",
                file=tty,
                flush=True,
            )
            choice = tty.readline().strip()
        if not choice.isdigit():
            return None
        index = int(choice) - 1
        if not 0 <= index < len(menu_lines):
            return None
        line = menu_lines[index]
    if ":: " not in line:
        return None
    scope = line.split(":: ", 1)[1].strip()
    if scope == "working":
        return ("working", "")
    if scope == "staged":
        return ("staged", "")
    if scope.startswith("commit:"):
        return ("commits", scope.split(":", 1)[1])
    return None


def bound_change_review_diff(diff_text: str) -> str:
    """Bound diff context while preserving enough patch structure for review."""
    text = diff_text.strip()
    if len(text) <= CHANGE_REVIEW_DIFF_MAX_BYTES:
        return text
    marker = "[... change-review diff truncated ...]\n"
    suffix = text[-(
        CHANGE_REVIEW_DIFF_MAX_BYTES - len(marker)
    ):]
    return marker + suffix


def build_change_review_diff(
    cwd: str,
    *,
    staged: bool,
    working: bool,
    named_files: list[str],
    from_commit: str = "",
    menu: bool = False,
) -> tuple[str, str]:
    """Build a bounded staged, working, or named-file review context."""
    root = pathlib.Path(cwd).resolve()
    if menu:
        choice = choose_change_review_scope(str(root))
        if choice is None:
            return ("", "cancelled")
        scope_choice, menu_commit = choice
        if scope_choice == "working":
            working = True
            staged = False
            from_commit = ""
        elif scope_choice == "staged":
            staged = True
            working = False
            from_commit = ""
        else:
            staged = False
            working = False
            from_commit = menu_commit
    if named_files:
        file_context, _ = build_qa_file_context(named_files, str(root))
        return (
            bound_change_review_diff(file_context),
            "files",
        )

    git = shutil.which("git")
    if git is None:
        raise ValueError("Git is unavailable")
    if from_commit:
        commit = from_commit.strip()
        if not commit:
            raise ValueError("Starting commit must not be empty")
        result = subprocess.run(
            [
                git,
                "-C",
                str(root),
                "diff",
                f"{commit}^",
                "HEAD",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        if result.returncode != 0:
            detail = result.stderr.strip() or "commit diff failed"
            raise ValueError(detail)
        return (
            bound_change_review_diff(result.stdout),
            f"commits:{commit}..HEAD",
        )
    if staged:
        scope = ["diff", "--cached"]
        label = "staged"
    elif working:
        scope = ["diff"]
        label = "working"
    else:
        check = subprocess.run(
            [git, "-C", str(root), "diff", "--cached", "--quiet"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        if check.returncode == 1:
            scope = ["diff", "--cached"]
            label = "staged"
        else:
            scope = ["diff"]
            label = "working"
    result = subprocess.run(
        [git, "-C", str(root), *scope],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or "git diff failed"
        raise ValueError(detail)
    return (
        bound_change_review_diff(result.stdout),
        label,
    )


def build_qa_file_context(
    files: list[str],
    cwd: str,
) -> tuple[str, list[dict[str, object]]]:
    """Read arbitrary text files and add format-specific local findings."""
    if len(files) > QA_MAX_FILES:
        raise ValueError(
            f"QA accepts at most {QA_MAX_FILES} file arguments"
        )

    root = pathlib.Path(cwd).resolve()
    sections: list[str] = []
    findings: list[dict[str, object]] = []
    for file_arg in files:
        candidate = pathlib.Path(file_arg).expanduser()
        if not candidate.is_absolute():
            candidate = root / candidate
        try:
            path = candidate.resolve(strict=True)
        except FileNotFoundError as error:
            raise ValueError(f"File not found: {candidate}") from error
        except OSError as error:
            raise ValueError(
                f"File could not be resolved: {candidate}: {error}"
            ) from error
        if not path.is_file():
            raise ValueError(f"QA input is not a regular file: {path}")

        raw = path.read_bytes()
        if b"\0" in raw:
            findings.append(
                qa_finding(
                    "medium",
                    str(path),
                    0,
                    "Binary or NUL-containing file cannot be reviewed as text.",
                    "Pass a text representation or omit this file.",
                )
            )
            sections.append(
                f"[file: {path}]\n"
                "[binary or NUL-containing file omitted]"
            )
            continue

        text = raw.decode("utf-8", errors="replace")
        if len(raw) > QA_FILE_MAX_BYTES:
            findings.append(
                qa_finding(
                    "low",
                    str(path),
                    0,
                    f"File exceeds {QA_FILE_MAX_BYTES} bytes; "
                    "QA context was bounded.",
                    "Pass a smaller file or split the review.",
                )
            )
        text = bound_qa_text(text)
        sections.append(f"[file: {path}]\n{text}")
        findings.extend(run_builtin_qa(path, text))

    context = "\n\n".join(sections)
    if len(context) > QA_FILE_CONTEXT_MAX_CHARS:
        context = bound_qa_text(context)
    return context, findings


def clean_qa_findings(findings: object) -> list[dict[str, object]]:
    """Normalize model-generated QA findings."""
    if not isinstance(findings, list):
        return []
    allowed = {"critical", "high", "medium", "low", "info"}
    cleaned: list[dict[str, object]] = []
    seen: set[tuple[str, str, int, str]] = set()
    for finding in findings:
        if not isinstance(finding, dict):
            continue
        severity = str(finding.get("severity", "medium")).strip().lower()
        if severity not in allowed:
            severity = "medium"
        file_name = str(finding.get("file", "(piped context)").strip())
        line_raw = finding.get("line", 0)
        try:
            line = max(int(line_raw), 0)
        except (TypeError, ValueError):
            line = 0
        message = str(finding.get("message", "")).strip()
        fix = str(finding.get("fix", "")).strip()
        if not message:
            continue
        key = (severity, file_name, line, message)
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(
            qa_finding(severity, file_name, line, message, fix)
        )
    return cleaned[:100]


def save_ask_turn(
    path: pathlib.Path | None,
    question: str,
    answer: str,
    actions: list[dict[str, str]],
    piped_context: str = "",
) -> None:
    """Atomically append one bounded ask turn with private permissions."""
    if path is None:
        return
    history = load_ask_history(path)
    history.append(
        {
            "question": question,
            "answer": answer,
            "commands": "\n".join(
                action["cmd"]
                for action in actions
            ),
            "piped_context": piped_context,
        }
    )
    history = history[-ASK_HISTORY_LIMIT:]
    ensure_state_dir()
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    path.parent.chmod(0o700)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps(history, ensure_ascii=True),
        encoding="utf-8",
    )
    temporary.chmod(0o600)
    temporary.replace(path)
    path.chmod(0o600)


def translate_plan_line(
    node: Node,
    natural_line: str,
    cwd: str,
    script_context: str = "",
) -> str:
    """Translate one natural-language plan line into a shell command."""
    system = (
        "You are a shell line translator. Convert one natural-language plan "
        "line into exactly one safe, correct Unix shell command. Output ONLY "
        "the command, without fences or explanation. Preserve the user's "
        "intent, use the supplied current directory, and use the preceding "
        "script title/natural lines/translated commands to keep the script "
        "coherent. Do not repeat an earlier command."
    )
    context = script_context.strip() or "(none)"
    prompt = (
        f"cwd: {cwd}\n"
        f"script_context:\n{context}\n"
        f"natural_line: {natural_line}"
    )
    prompt = append_retrieved_memory(
        prompt,
        natural_line,
        cwd,
    )
    raw, _ = generate_local(
        node,
        prompt,
        system,
        task="script_translation",
        routing_context={
            "cwd": cwd,
            "natural_line": natural_line,
            "script_context": context,
        },
    )
    lines = [
        line.strip()
        for line in raw.splitlines()
        if line.strip() and not line.strip().startswith("```")
    ]
    command = lines[0] if lines else ""
    if not command:
        raise RuntimeError("Translator returned an empty command")
    return command


def cmd_ask(node: Node, args: argparse.Namespace) -> int:
    """Answer one shell-context question and return optional menu actions."""
    conversation_file = getattr(args, "conversation_file", None)
    if getattr(args, "reset", False):
        if conversation_file is not None:
            conversation_file.unlink(missing_ok=True)
        print(json.dumps({"reset": True}))
        return 0
    try:
        piped_context = read_piped_context(args)
    except ValueError as exc:
        print(
            json.dumps(
                {
                    "node": "none",
                    "answer": "",
                    "actions": [],
                    "reason": str(exc),
                }
            )
        )
        return 1
    digest = ""
    if LAST_DIGEST.exists():
        digest = LAST_DIGEST.read_text(
            encoding="utf-8",
            errors="replace",
        )[:1500]
    system = (
        "You are a natural-language Unix shell command and shell question "
        "assistant. Treat the question as an intent to produce a safe, "
        "accurate command when that is possible, while still answering "
        "explanatory questions. For questions about the system, files, "
        "services, or repository state that cannot be answered from the "
        "provided context, suggest commands that obtain that information "
        "instead of inventing details. For file/text searches, prefer a safe "
        "rg, grep, or find command with correct quoting and scope. "
        "Return ONLY JSON in this "
        'shape: {"answer": "short useful answer", "actions": '
        '[{"label": "short label", "cmd": "shell command"}], "choices": '
        '["alternative shell command"]}. Put executable shell commands in '
        "actions or choices, with at most 4 total menu candidates. Keep "
        "explanatory alternatives in the answer instead of the menu. Omit "
        "fields that have no entries. Never execute a command."
    )
    history = str(getattr(args, "history", "")).strip() or "(none)"
    output_tail = str(getattr(args, "output_tail", "")).strip() or "(none)"
    try:
        conversation = format_ask_history(
            load_ask_history(conversation_file)
        )
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(
            json.dumps(
                {
                    "node": "none",
                    "answer": "",
                    "actions": [],
                    "reason": f"Ask history unavailable: {exc}",
                }
            )
        )
        return 1
    prompt = (
        f"question: {args.question}\n"
        f"recent_conversation:\n{conversation or '(none)'}\n"
        f"piped_context:\n{piped_context or '(none)'}\n"
        f"cwd: {args.cwd}\n"
        f"last_cmd: {args.last_cmd}\n"
        f"exit_code: {args.exit_code}\n"
        f"git_status: {args.git_status}\n"
        f"history:\n{history}\n"
        f"last_output_tail:\n{output_tail}\n"
        f"last_digest:\n{digest}"
    )
    prompt = append_retrieved_memory(
        prompt,
        str(args.question),
        args.cwd,
    )
    try:
        raw, node_name = generate_local(
            node,
            prompt,
            system,
            json_mode=True,
            task="shell_question",
            routing_context={
                "question": args.question,
                "recent_conversation": conversation,
                "piped_context": piped_context,
                "cwd": args.cwd,
                "last_exit_code": args.exit_code,
                "history": history,
                "output_tail": output_tail,
                "git_status": args.git_status,
            },
        )
        parsed = parse_json_object(raw)
        answer = str(parsed.get("answer", "")).strip()
        actions = clean_ask_actions(parsed)
    except Exception as exc:
        print(
            json.dumps(
                {
                    "node": "none",
                    "answer": "",
                    "actions": [],
                    "reason": str(exc),
                }
            )
        )
        return 1

    if not answer:
        answer = "No answer was returned."
    try:
        save_ask_turn(
            conversation_file,
            str(args.question),
            answer,
            actions,
            piped_context,
        )
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(
            json.dumps(
                {
                    "node": node_name,
                    "answer": answer,
                    "actions": actions,
                    "reason": f"Ask history could not be saved: {exc}",
                }
            )
        )
        return 1
    print(
        json.dumps(
            {
                "node": node_name,
                "answer": answer,
                "actions": actions,
            }
        )
    )
    capture_memory(
        source="crapsh",
        feature="ask",
        kind="decision",
        workspace=args.cwd,
        summary=f"Asked: {str(args.question).strip()}. Result: {answer}",
        tags=("ask", "shell"),
        files=(),
        outcome="complete",
        model=node.model,
    )
    return 0


def strip_generated_code(raw: str) -> str:
    """Remove one outer Markdown code fence from generated source."""
    if not raw:
        return ""
    text = raw.strip()
    match = re.search(r"^```[a-zA-Z]*\s*\n(.*?)\n\s*```$", text, flags=re.DOTALL)
    if match:
        return match.group(1).strip()
    fenced = re.findall(
        r"```[a-zA-Z]*\s*\n(.*?)```",
        text,
        flags=re.DOTALL,
    )
    if fenced:
        return "\n\n".join(
            block.strip()
            for block in fenced
            if block.strip()
        )
    lines = text.splitlines()
    if len(lines) >= 2:
        first = lines[0].strip()
        last = lines[-1].strip()
        if first.startswith("```") and last == "```":
            return "\n".join(lines[1:-1]).strip()
    return text


def build_maybe_payload(
    *,
    question: str,
    cwd: str,
    piped_context: str,
    recent_maybe: str = "",
    last_cmd: str = "",
    exit_code: int | None = 0,
    git_status: str = "",
    history: str = "",
    output_tail: str = "",
    last_digest: str = "",
    model: str = "",
) -> dict[str, typing.Any]:
    """Build one strict System One yes/no decision request."""
    state = (
        f"cwd: {cwd}\n"
        f"recent_maybe:\n{recent_maybe or '(none)'}\n"
        f"piped_context:\n{piped_context or '(none)'}\n"
        f"question:\n{question}\n"
        f"last_cmd: {last_cmd or '(none)'}\n"
        f"exit_code: {exit_code if exit_code is not None else 'unknown'}\n"
        f"git_status: {git_status or '(none)'}\n"
        f"history:\n{history or '(none)'}\n"
        f"last_output_tail:\n{output_tail or '(none)'}\n"
        f"last_digest:\n{last_digest or '(none)'}"
    )
    payload: dict[str, typing.Any] = {
        "state": state,
        "questions": {
            "answer": {
                "type": "noul",
                "instructions": question,
            }
        },
    }
    if model:
        payload["model"] = model
    return payload


def parse_maybe_response(payload: dict[str, typing.Any]) -> float:
    """Validate and return one System One yes/no probability."""
    answers = payload.get("answers")
    if not isinstance(answers, dict):
        raise ValueError("System One response has no answers object")
    answer = answers.get("answer")
    if not isinstance(answer, dict):
        raise ValueError("System One response has no answer result")
    if answer.get("type") != "noul":
        raise ValueError("System One answer is not a yes/no result")
    probability = answer.get("noul")
    if (
        isinstance(probability, bool)
        or not isinstance(probability, (int, float))
        or not math.isfinite(float(probability))
        or not 0.0 <= float(probability) <= 1.0
    ):
        raise ValueError("System One yes/no probability is invalid")
    return float(probability)


def call_maybe(node: Node, payload: dict[str, typing.Any]) -> float:
    """Call the Lemur System One endpoint and return one probability."""
    base_url = node.system1_url.rstrip("/")
    endpoint = (
        f"{base_url}/systemone"
        if base_url.endswith("/v1")
        else f"{base_url}/v1/systemone"
    )
    data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        endpoint,
        data=data,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Crapsh-Feature": "maybe",
            "X-Crapsh-Local-Only": "true",
            **_auth_headers(node.api_key),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=node.timeout) as response:
            body: object = json.loads(
                response.read().decode("utf-8")
            )
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail_payload: object = json.loads(
                exc.read().decode("utf-8")
            )
            if isinstance(detail_payload, dict):
                error = detail_payload.get("error")
                if isinstance(error, dict):
                    message = error.get("message")
                    if isinstance(message, str):
                        detail = f": {message}"
        except (
            json.JSONDecodeError,
            UnicodeDecodeError,
            OSError,
        ):
            pass
        raise RuntimeError(
            f"System One returned HTTP {exc.code}{detail}"
        ) from exc
    except (
        urllib.error.URLError,
        TimeoutError,
        json.JSONDecodeError,
        OSError,
        UnicodeDecodeError,
    ) as exc:
        raise RuntimeError(f"System One request failed: {exc}") from exc
    if not isinstance(body, dict):
        raise RuntimeError("System One response is not a JSON object")
    return parse_maybe_response(body)


def cmd_maybe(node: Node, args: argparse.Namespace) -> int:
    """Answer one yes/no question with a strict System One probability."""
    try:
        piped_context = read_piped_context(args)
    except ValueError as exc:
        print(f"[crapsh] {exc}", file=sys.stderr)
        return 1

    conversation_file = getattr(args, "conversation_file", None)
    try:
        recent_maybe = format_maybe_history(
            load_maybe_history(conversation_file)
        )
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(
            f"[crapsh] Maybe history unavailable: {exc}",
            file=sys.stderr,
        )
        return 1

    digest = ""
    if LAST_DIGEST.exists():
        digest = LAST_DIGEST.read_text(
            encoding="utf-8",
            errors="replace",
        )[:1500]

    payload = build_maybe_payload(
        question=args.question,
        cwd=args.cwd,
        piped_context=piped_context,
        recent_maybe=recent_maybe,
        last_cmd=str(getattr(args, "last_cmd", "")).strip(),
        exit_code=int(getattr(args, "exit_code", 0)),
        git_status=str(getattr(args, "git_status", "")).strip(),
        history=str(getattr(args, "history", "")).strip(),
        output_tail=str(getattr(args, "output_tail", "")).strip(),
        last_digest=digest,
        model=node.system1_model,
    )
    try:
        probability = call_maybe(node, payload)
    except (RuntimeError, ValueError) as exc:
        print(f"[crapsh] {exc}", file=sys.stderr)
        return 1

    yes_percent = min(
        100,
        max(0, int(probability * 100.0 + 0.5)),
    )
    no_percent = 100 - yes_percent
    answer = f"yes={yes_percent}% no={no_percent}%"
    try:
        save_maybe_turn(
            conversation_file,
            str(args.question),
            answer,
            piped_context,
        )
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(
            f"[crapsh] Maybe history could not be saved: {exc}",
            file=sys.stderr,
        )
        return 1
    print(f"maybe: {answer}")
    capture_memory(
        source="crapsh",
        feature="maybe",
        kind="decision",
        workspace=args.cwd,
        summary=f"Classified: {str(args.question).strip()}. Result: {answer}.",
        tags=("system1", "decision"),
        files=(),
        outcome="complete",
        model=node.system1_model or node.model,
    )
    return 0


def cmd_query(node: Node, args: argparse.Namespace) -> int:
    """Extractive ask: query a QA model for a span from context."""
    model_name = media_model_for(node, "query", args.model)
    if args.server:
        # Server mode - start the exask server (blocks until interrupted)
        import subprocess
        import sys
        import os
        
        env = os.environ.copy()
        
        sidecar = pathlib.Path(__file__).resolve().parent / "scripts" / "exask.py"
        try:
            subprocess.run([
                sys.executable, str(sidecar),
                "serve",
                "--host", args.host,
                "--port", str(args.port),
                "--model", model_name,
            ], env=env, check=True)
        except KeyboardInterrupt:
            print("[query] Server stopped.")
            return 0
        except subprocess.CalledProcessError as e:
            print(f"[query] Server failed: {e}", file=sys.stderr)
            return 1
        return 0
    
    # Query mode
    question = args.question.strip()
    if not question and getattr(args, "question_args", None):
        question = " ".join(args.question_args).strip()
    if not question:
        print("[query] --question is required in query mode (or pass question as positional args)", file=sys.stderr)
        return 1
    
    # Read context
    context = ""
    if args.context_file:
        try:
            context = args.context_file.read_text(encoding="utf-8")
        except Exception as e:
            print(f"[query] Failed to read context file: {e}", file=sys.stderr)
            return 1
    else:
        # Use piped context (like other commands)
        try:
            context = read_piped_context(args)
        except ValueError as exc:
            print(f"[query] {exc}", file=sys.stderr)
            return 1
    
    if not context:
        print("[query] No context provided (need --context-file or piped context)", file=sys.stderr)
        return 1
    
    # Query the server
    import urllib.request
    import json
    
    payload = {
        "question": question,
        "context": context,
    }
    
    url = f"http://{args.host_for_query}:{args.port_for_query}/query"
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        print(f"[query] Server returned HTTP {exc.code}: {detail}", file=sys.stderr)
        return 1
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        print(f"[query] Request failed: {exc}", file=sys.stderr)
        return 1
    
    if "error" in result:
        print(f"[query] Server error: {result['error']}", file=sys.stderr)
        return 1
    
    answer = result.get("answer", "")
    start = result.get("start", 0)
    end = result.get("end", 0)
    score = result.get("score", 0.0)
    
    if not answer:
        print("[query] No answer found", file=sys.stderr)
        return 1
    
    if args.json:
        import json
        out = {"answer": answer, "start": start, "end": end}
        if args.score or args.offsets:
            out["score"] = score
        print(json.dumps(out))
    else:
        if args.offsets:
            print(f"{start}:{end}: {answer}")
        else:
            print(answer)
        if args.score:
            import sys
            print(f"[query] score: {score:.4f}", file=sys.stderr)
    return 0


def cmd_tag(node: Node, args: argparse.Namespace) -> int:
    """Classify lines or documents from stdin/files with a text classification model."""
    # Read input lines
    lines = []
    if args.files:
        for f in args.files:
            try:
                content = f.read_text(encoding="utf-8", errors="replace")
                if args.line:
                    lines.extend(content.splitlines())
                else:
                    lines.append(content)
            except Exception as e:
                print(f"[tag] Failed to read {f}: {e}", file=sys.stderr)
                return 1
    else:
        # Read from stdin
        import sys
        content = sys.stdin.read()
        if args.line:
            lines = content.splitlines()
        else:
            lines = [content] if content else []
    
    if not lines:
        return 0
    
    # Load classification model
    model_name = media_model_for(node, "tag", args.model)
    threshold = args.threshold
    filter_label = args.filter
    
    try:
        import torch
        from transformers import AutoTokenizer, AutoModelForSequenceClassification
    except ImportError as e:
        print(f"[tag] Required dependency not installed: {e}", file=sys.stderr)
        print("[tag] Install with: pip install transformers torch", file=sys.stderr)
        return 1
    
    try:
        tokenizer = AutoTokenizer.from_pretrained(model_name)
        model = AutoModelForSequenceClassification.from_pretrained(model_name)
        model.eval()
    except Exception as e:
        print(f"[tag] Failed to load model {model_name}: {e}", file=sys.stderr)
        return 1
    
    # Get label names from model config
    id2label = model.config.id2label if hasattr(model.config, 'id2label') else {0: "NEGATIVE", 1: "POSITIVE"}
    
    # Process in batches for efficiency
    batch_size = 32
    for i in range(0, len(lines), batch_size):
        batch = lines[i:i+batch_size]
        inputs = tokenizer(
            batch,
            return_tensors="pt",
            truncation=True,
            padding=True,
            max_length=512,
        )
        with torch.no_grad():
            outputs = model(**inputs)
            probs = torch.softmax(outputs.logits, dim=-1)
            preds = torch.argmax(probs, dim=-1)
            scores = probs[torch.arange(len(batch)), preds]
        
        for line, pred, score in zip(batch, preds.tolist(), scores.tolist()):
            label = id2label.get(pred, str(pred))
            
            if filter_label and label != filter_label:
                continue
            if score < threshold:
                continue
            
            if args.json:
                import json
                out = {"label": label, "text": line}
                if args.scores:
                    out["score"] = float(score)
                print(json.dumps(out))
            else:
                if args.scores:
                    print(f"{float(score):.4f} {label}\t{line}")
                else:
                    print(f"{label}\t{line}")
    return 0


def cmd_annotate(node: Node, args: argparse.Namespace) -> int:
    """Label individual tokens or spans (NER, POS, etc.) in text."""
    # Read input text
    texts = []
    if args.files:
        for f in args.files:
            try:
                content = f.read_text(encoding="utf-8", errors="replace")
                texts.append(content)
            except Exception as e:
                print(f"[annotate] Failed to read {f}: {e}", file=sys.stderr)
                return 1
    else:
        # Read from stdin
        import sys
        content = sys.stdin.read()
        if content:
            texts.append(content)
    
    if not texts:
        return 0
    
    # Load NER model
    model_name = media_model_for(node, "annotate", args.model)
    filter_label = args.filter
    
    try:
        import torch
        from transformers import AutoTokenizer, AutoModelForTokenClassification
    except ImportError as e:
        print(f"[annotate] Required dependency not installed: {e}", file=sys.stderr)
        print("[annotate] Install with: pip install transformers torch", file=sys.stderr)
        return 1
    
    try:
        tokenizer = AutoTokenizer.from_pretrained(model_name)
        model = AutoModelForTokenClassification.from_pretrained(model_name)
        model.eval()
    except Exception as e:
        print(f"[annotate] Failed to load model {model_name}: {e}", file=sys.stderr)
        return 1
    
    # Get label names from model config
    id2label = model.config.id2label if hasattr(model.config, 'id2label') else {}
    
    all_spans = []
    for text in texts:
        # Tokenize with offset mapping
        inputs = tokenizer(
            text,
            return_tensors="pt",
            truncation=True,
            max_length=512,
            return_offsets_mapping=True,
        )
        offsets = inputs.pop("offset_mapping")[0]
        
        with torch.no_grad():
            outputs = model(**inputs)
            probs = torch.softmax(outputs.logits, dim=-1)
            preds = torch.argmax(probs, dim=-1)
            # scores: get probability for each predicted token
            scores = probs[0, torch.arange(preds.shape[1]), preds[0]]
        
        # Convert token-level predictions to spans
        current_label = None
        span_start = None
        span_score_sum = 0.0
        span_token_count = 0
        
        for i, (pred, score, offset) in enumerate(zip(preds[0].tolist(), scores.tolist(), offsets)):
            start_offset = int(offset[0].item()) if hasattr(offset[0], 'item') else int(offset[0])
            end_offset = int(offset[1].item()) if hasattr(offset[1], 'item') else int(offset[1])
            if start_offset == end_offset:  # Special tokens (CLS, SEP, PAD)
                continue
            label = id2label.get(pred, str(pred))
            score_val = float(score)
            
            # BIO scheme handling
            if label.startswith("B-"):
                # Begin new entity
                if current_label is not None:
                    # Emit previous span
                    if not filter_label or current_label == filter_label:
                        all_spans.append({
                            "start": int(span_start),
                            "end": int(start_offset),
                            "token": text[int(span_start):int(start_offset)],
                            "label": current_label,
                            "score": float(span_score_sum / span_token_count) if span_token_count > 0 else 0.0,
                        })
                current_label = label[2:]  # Remove B- prefix
                span_start = start_offset
                span_score_sum = score_val
                span_token_count = 1
            elif label.startswith("I-") and current_label == label[2:]:
                # Continue current entity
                span_score_sum += score_val
                span_token_count += 1
            else:
                # End current entity (O or different label)
                if current_label is not None:
                    if not filter_label or current_label == filter_label:
                        all_spans.append({
                            "start": int(span_start),
                            "end": int(start_offset),
                            "token": text[int(span_start):int(start_offset)],
                            "label": current_label,
                            "score": float(span_score_sum / span_token_count) if span_token_count > 0 else 0.0,
                        })
                current_label = None
                span_start = None
                span_score_sum = 0.0
                span_token_count = 0
        
        # Emit final span if any
        if current_label is not None:
            if not filter_label or current_label == filter_label:
                end_pos = int(offsets[-1][1].item()) if hasattr(offsets[-1][1], 'item') else int(offsets[-1][1])
                all_spans.append({
                    "start": int(span_start),
                    "end": end_pos,
                    "token": text[int(span_start):end_pos],
                    "label": current_label,
                    "score": float(span_score_sum / span_token_count) if span_token_count > 0 else 0.0,
                })
    
    # Output results
    if args.json:
        import json
        print(json.dumps(all_spans))
    elif args.inline:
        # Print text with inline [token/LABEL] tags
        for text in texts:
            # Re-tokenize for inline output
            inputs = tokenizer(text, return_tensors="pt", truncation=True, max_length=512, return_offsets_mapping=True)
            offsets = inputs.pop("offset_mapping")[0]
            with torch.no_grad():
                outputs = model(**inputs)
                probs = torch.softmax(outputs.logits, dim=-1)
                preds = torch.argmax(probs, dim=-1)
            
            output_parts = []
            last_end = 0
            for pred, offset in zip(preds[0].tolist(), offsets):
                if offset[0] == offset[1]:
                    continue
                label = id2label.get(pred, str(pred))
                token_text = text[offset[0]:offset[1]]
                # Add any text between last token and this token
                if offset[0] > last_end:
                    output_parts.append(text[last_end:offset[0]])
                if label.startswith("B-") or label.startswith("I-"):
                    entity_label = label[2:]
                    if not filter_label or entity_label == filter_label:
                        output_parts.append(f"[{token_text}/{entity_label}]")
                    else:
                        output_parts.append(token_text)
                else:
                    output_parts.append(token_text)
                last_end = offset[1]
            # Add remaining text
            if last_end < len(text):
                output_parts.append(text[last_end:])
            print("".join(output_parts))
    else:
        # TSV output: START\tEND\tTOKEN\tLABEL [\tSCORE]
        for span in all_spans:
            if args.scores:
                print(f"{span['start']}\t{span['end']}\t{span['token']}\t{span['label']}\t{span['score']:.4f}")
            else:
                print(f"{span['start']}\t{span['end']}\t{span['token']}\t{span['label']}")
    return 0


def cmd_tqa(node: Node, args: argparse.Namespace) -> int:
    """Answer a natural language question over structured tabular data."""
    query = args.query.strip()
    if not query:
        print("[tqa] query is required", file=sys.stderr)
        return 1
    
    # Read table data
    table_data = ""
    if args.file:
        try:
            table_data = args.file.read_text(encoding="utf-8", errors="replace")
        except Exception as e:
            print(f"[tqa] Failed to read file: {e}", file=sys.stderr)
            return 1
    else:
        import sys
        table_data = sys.stdin.read()
    
    if not table_data.strip():
        print("[tqa] No table data provided", file=sys.stderr)
        return 1
    
    # Parse table
    delimiter = args.delimiter
    if not delimiter:
        # Auto-detect delimiter
        first_line = table_data.splitlines()[0] if table_data.splitlines() else ""
        if '\t' in first_line:
            delimiter = '\t'
        elif ',' in first_line:
            delimiter = ','
        else:
            delimiter = '\t'
    
    import csv
    from io import StringIO
    
    reader = csv.reader(StringIO(table_data), delimiter=delimiter)
    rows = list(reader)
    
    if not rows:
        print("[tqa] Empty table", file=sys.stderr)
        return 1
    
    has_header = not args.no_header
    if has_header:
        header = rows[0]
        data_rows = rows[1:]
    else:
        header = [f"col_{i}" for i in range(len(rows[0]))]
        data_rows = rows
    
    # For now, use a simple text-based approach since TAPAS requires specific formatting
    # In a full implementation, we'd use the TAPAS model from transformers
    # Build a text representation of the table
    table_text = delimiter.join(header) + "\n" + "\n".join(delimiter.join(row) for row in data_rows)
    
    # Use a simple keyword-based approach as placeholder
    # Real implementation would use TAPAS model
    query_lower = query.lower()
    
    # Very simple heuristic answer
    answer = ""
    coordinates = []
    
    # Check for aggregation queries
    if any(word in query_lower for word in ["sum", "total", "add"]):
        # Try to find numeric columns
        for col_idx, col_name in enumerate(header):
            try:
                values = [float(row[col_idx]) for row in data_rows if row[col_idx].replace('.','',1).replace('-','',1).isdigit()]
                if values:
                    answer = str(sum(values))
                    coordinates = [(r+1, col_idx) for r in range(len(data_rows))]
                    break
            except (ValueError, IndexError):
                continue
    elif any(word in query_lower for word in ["count", "how many"]):
        answer = str(len(data_rows))
        coordinates = [(r+1, 0) for r in range(len(data_rows))]
    elif any(word in query_lower for word in ["average", "mean", "avg"]):
        for col_idx, col_name in enumerate(header):
            try:
                values = [float(row[col_idx]) for row in data_rows if row[col_idx].replace('.','',1).replace('-','',1).isdigit()]
                if values:
                    answer = str(sum(values) / len(values))
                    coordinates = [(r+1, col_idx) for r in range(len(data_rows))]
                    break
            except (ValueError, IndexError):
                continue
    else:
        # Default: show first few rows
        answer = f"Table has {len(data_rows)} rows and {len(header)} columns: {', '.join(header)}"
        coordinates = [(0, c) for c in range(len(header))]
    
    # Output
    if args.json:
        import json
        out = {"answer": answer, "query": query}
        if args.cells:
            out["cells"] = coordinates
        print(json.dumps(out))
    else:
        print(answer)
        if args.cells:
            print(f"[tqa] cells: {coordinates}", file=sys.stderr)
    return 0


def cmd_classify(node: Node, args: argparse.Namespace) -> int:
    """Score stdin against arbitrary candidate LABELs using NLI."""
    labels = args.labels
    if not labels:
        print("[classify] at least one label is required", file=sys.stderr)
        return 1

    # Read input text
    texts = []
    if args.file:
        try:
            content = args.file.read_text(encoding="utf-8", errors="replace")
            if args.line:
                texts = content.splitlines()
            else:
                texts = [content]
        except Exception as e:
            print(f"[classify] Failed to read file: {e}", file=sys.stderr)
            return 1
    else:
        import sys
        content = sys.stdin.read()
        if args.line:
            texts = content.splitlines()
        else:
            texts = [content] if content else []

    if not texts:
        return 0

    # Load NLI model
    model_name = media_model_for(node, "classify", args.model)

    try:
        import torch
        from transformers import AutoTokenizer, AutoModelForSequenceClassification
    except ImportError as e:
        print(f"[classify] Required dependency not installed: {e}", file=sys.stderr)
        print("[classify] Install with: pip install transformers torch", file=sys.stderr)
        return 1

    try:
        tokenizer = AutoTokenizer.from_pretrained(model_name)
        model = AutoModelForSequenceClassification.from_pretrained(model_name)
        model.eval()
    except Exception as e:
        print(f"[classify] Failed to load model {model_name}: {e}", file=sys.stderr)
        return 1

    # Get label names from model config
    id2label = model.config.id2label if hasattr(model.config, 'id2label') else {}

    # NLI: premise = text, hypothesis = "This text is about {label}"
    for text in texts:
        scores = {}
        for label in labels:
            hypothesis = f"This text is about {label}."
            inputs = tokenizer(text, hypothesis, return_tensors="pt", truncation=True, max_length=512)
            with torch.no_grad():
                outputs = model(**inputs)
                logits = outputs.logits

            # For MNLI: 0=contradiction, 1=neutral, 2=entailment
            probs = torch.softmax(logits, dim=-1)[0]
            entailment_score = probs[2].item()  # entailment class
            scores[label] = entailment_score

        # Sort by score descending
        sorted_labels = sorted(scores.items(), key=lambda x: -x[1])

        if args.multi_label:
            # Sigmoid-style: each label independent
            pass  # already independent scores
        else:
            # Softmax-style: normalize across labels
            total = sum(scores.values())
            if total > 0:
                scores = {k: v / total for k, v in scores.items()}
                sorted_labels = sorted(scores.items(), key=lambda x: -x[1])

        if args.json:
            import json
            out = {}
            if args.all:
                out = {label: float(score) for label, score in sorted_labels}
            else:
                out = {sorted_labels[0][0]: float(sorted_labels[0][1])}
            print(json.dumps(out))
        else:
            if args.all:
                for label, score in sorted_labels:
                    if args.scores:
                        print(f"{score:.4f} {label}")
                    else:
                        print(label)
            else:
                top_label, top_score = sorted_labels[0]
                if args.scores:
                    print(f"{top_score:.4f} {top_label}")
                else:
                    print(top_label)
    return 0


def cmd_xlate(node: Node, args: argparse.Namespace) -> int:
    """Translate text from stdin or FILE into a target language."""
    import sys
    target_lang = args.to
    if not target_lang:
        print("[xlate] --to target language is required", file=sys.stderr)
        return 1

    source_lang = args.from_lang if args.from_lang != "auto" else None

    # Read input text
    texts = []
    if args.file:
        try:
            content = args.file.read_text(encoding="utf-8", errors="replace")
            texts.append(content)
        except Exception as e:
            print(f"[xlate] Failed to read {args.file}: {e}", file=sys.stderr)
            return 1
    else:
        content = sys.stdin.read()
        if content:
            texts.append(content)

    if not texts:
        return 0

    # Load NLLB/M2M100 translation model
    model_name = media_model_for(node, "xlate", args.model)
    batch_size = args.batch or 1

    try:
        import torch
        from transformers import AutoTokenizer, M2M100ForConditionalGeneration
    except ImportError as e:
        print(f"[xlate] Required dependency not installed: {e}", file=sys.stderr)
        print("[xlate] Install with: pip install transformers torch", file=sys.stderr)
        return 1

    try:
        tokenizer = AutoTokenizer.from_pretrained(model_name)
        model = M2M100ForConditionalGeneration.from_pretrained(model_name)
        model.eval()
    except Exception as e:
        print(f"[xlate] Failed to load model {model_name}: {e}", file=sys.stderr)
        return 1

    # Map ISO 639-1 codes to NLLB language codes
    iso_to_nllb = {
        "en": "eng_Latn", "es": "spa_Latn", "fr": "fra_Latn",
        "de": "deu_Latn", "it": "ita_Latn", "pt": "por_Latn",
        "ru": "rus_Cyrl", "zh": "zho_Hans", "ja": "jpn_Jpan",
        "ko": "kor_Hang", "ar": "ara_Arab", "hi": "hin_Deva",
        "nl": "nld_Latn", "pl": "pol_Latn", "tr": "tur_Latn",
        "sv": "swe_Latn", "da": "dan_Latn", "no": "nob_Latn",
        "fi": "fin_Latn", "cs": "ces_Latn", "hu": "hun_Latn",
        "ro": "ron_Latn", "bg": "bul_Cyrl", "hr": "hrv_Latn",
        "sk": "slk_Latn", "sl": "slv_Latn", "et": "est_Latn",
        "lv": "lav_Latn", "lt": "lit_Latn", "mt": "mlt_Latn",
        "ga": "gle_Latn", "cy": "cym_Latn", "eu": "eus_Latn",
        "ca": "cat_Latn", "gl": "glg_Latn", "is": "isl_Latn",
        "mk": "mkd_Cyrl", "sq": "sqi_Latn", "sr": "srp_Cyrl",
        "bs": "bos_Latn", "me": "cnr_Latn", "hy": "hye_Armn",
        "ka": "kat_Geor", "be": "bel_Cyrl", "uk": "ukr_Cyrl",
        "kk": "kaz_Cyrl", "ky": "kir_Cyrl", "uz": "uzb_Latn",
        "tg": "tgk_Cyrl", "mn": "mon_Cyrl", "ka": "kat_Geor",
        "am": "amh_Ethi", "ti": "tir_Ethi", "om": "orm_Latn",
        "so": "som_Latn", "sw": "swh_Latn", "zu": "zul_Latn",
        "xh": "xho_Latn", "af": "afr_Latn", "st": "sot_Latn",
        "tn": "tsn_Latn", "ss": "ssw_Latn", "ve": "ven_Latn",
        "ts": "tso_Latn", "rw": "kin_Latn", "rn": "run_Latn",
        "lg": "lug_Latn", "ny": "nya_Latn", "sn": "sna_Latn",
        "bem": "bem_Latn", "lo": "lao_Laoo", "my": "mya_Mymr",
        "km": "khm_Khmr", "si": "sin_Sinh", "ne": "npi_Deva",
        "bn": "ben_Beng", "gu": "guj_Gujr", "pa": "pan_Guru",
        "ta": "tam_Taml", "te": "tel_Telu", "kn": "kan_Knda",
        "ml": "mal_Mlym", "ur": "urd_Arab", "fa": "pes_Arab",
        "ps": "pbt_Arab", "sd": "snd_Arab", "ku": "kmr_Latn",
        "he": "heb_Hebr", "yi": "yid_Hebr", "dv": "div_Thaa",
    }

    tgt_lang = iso_to_nllb.get(target_lang.lower(), target_lang)
    src_lang = iso_to_nllb.get(source_lang.lower(), source_lang) if source_lang else None

    results = []
    for i in range(0, len(texts), batch_size):
        batch = texts[i:i+batch_size]
        
        if src_lang:
            tokenizer.src_lang = src_lang
        else:
            # Auto-detect: use first text to guess
            # For simplicity, default to English if not specified
            tokenizer.src_lang = "eng_Latn"
        
        inputs = tokenizer(batch, return_tensors="pt", padding=True, truncation=True, max_length=512)
        
        with torch.no_grad():
            forced_bos = tokenizer.convert_tokens_to_ids(tgt_lang)
            generated_tokens = model.generate(
                **inputs,
                forced_bos_token_id=forced_bos,
                max_length=512,
            )
        
        translations = tokenizer.batch_decode(generated_tokens, skip_special_tokens=True)
        
        for text, translation in zip(batch, translations):
            if args.json:
                results.append({
                    "source": text,
                    "translation": translation,
                    "source_lang": source_lang or "auto",
                    "target_lang": target_lang,
                })
            else:
                print(translation)
    
    if args.json and results:
        import json
        print(json.dumps(results, ensure_ascii=False))
    return 0


def cmd_condense(node: Node, args: argparse.Namespace) -> int:
    """Summarize long text from stdin or FILE into a shorter version."""
    import sys
    
    # Read input text
    texts = []
    if args.files:
        for f in args.files:
            try:
                content = f.read_text(encoding="utf-8", errors="replace")
                texts.append(content)
            except Exception as e:
                print(f"[condense] Failed to read {f}: {e}", file=sys.stderr)
                return 1
    else:
        content = sys.stdin.read()
        if content:
            texts.append(content)
    
    if not texts:
        return 0
    
    # Join multiple files with double newline
    full_text = "\n\n".join(texts)
    
    # Load summarization model (BART, LED, Pegasus, etc.)
    model_name = media_model_for(node, "condense", args.model)
    
    try:
        import torch
        from transformers import AutoTokenizer, AutoModelForSeq2SeqLM
    except ImportError as e:
        print(f"[condense] Required dependency not installed: {e}", file=sys.stderr)
        print("[condense] Install with: pip install transformers torch", file=sys.stderr)
        return 1
    
    try:
        tokenizer = AutoTokenizer.from_pretrained(model_name)
        model = AutoModelForSeq2SeqLM.from_pretrained(model_name)
        model.eval()
    except Exception as e:
        print(f"[condense] Failed to load model {model_name}: {e}", file=sys.stderr)
        return 1
    
    # Tokenize input
    inputs = tokenizer(full_text, return_tensors="pt", truncation=False)
    input_ids = inputs["input_ids"][0]
    
    # Determine target length
    max_input_tokens = getattr(model.config, "max_position_embeddings", 1024)
    
    if args.max_tokens:
        max_output_tokens = min(args.max_tokens, max_input_tokens // 2)
    elif args.sentences:
        # Estimate ~15-20 tokens per sentence
        max_output_tokens = args.sentences * 20
    elif args.ratio:
        max_output_tokens = int(len(input_ids) * args.ratio)
    else:
        # Default: ~30% compression
        max_output_tokens = int(len(input_ids) * 0.3)
    
    max_output_tokens = min(max_output_tokens, max_input_tokens // 2)
    min_output_tokens = max(30, max_output_tokens // 4)
    
    # Truncate input if too long
    if len(input_ids) > max_input_tokens:
        input_ids = input_ids[:max_input_tokens]
        inputs = {"input_ids": input_ids.unsqueeze(0), "attention_mask": torch.ones_like(input_ids).unsqueeze(0)}
    
    with torch.no_grad():
        summary_ids = model.generate(
            input_ids=inputs["input_ids"],
            attention_mask=inputs["attention_mask"],
            max_length=max_output_tokens,
            min_length=min_output_tokens,
            length_penalty=2.0,
            num_beams=4,
            early_stopping=True,
        )
    
    summary = tokenizer.decode(summary_ids[0], skip_special_tokens=True)
    
    if args.bullets:
        # Split into sentences and format as bullets
        import re
        sentences = re.split(r'(?<=[.!?])\s+', summary.strip())
        sentences = [s.strip() for s in sentences if s.strip()]
        if args.sentences and len(sentences) > args.sentences:
            sentences = sentences[:args.sentences]
        for s in sentences:
            print(f"- {s}")
    else:
        print(summary)
    
    return 0


def cmd_embed(node: Node, args: argparse.Namespace) -> int:
    """Convert text into dense numerical embedding vectors."""
    import sys
    import json
    
    # Read input text
    texts = []
    if args.files:
        for f in args.files:
            try:
                content = f.read_text(encoding="utf-8", errors="replace")
                if args.line:
                    texts.extend([line for line in content.splitlines() if line.strip()])
                else:
                    texts.append(content)
            except Exception as e:
                print(f"[embed] Failed to read {f}: {e}", file=sys.stderr)
                return 1
    else:
        content = sys.stdin.read()
        if content:
            if args.line:
                texts.extend([line for line in content.splitlines() if line.strip()])
            else:
                texts.append(content)
    
    if not texts:
        return 0
    
    model_name = media_model_for(node, "embed", args.model)
    
    try:
        import torch
        from sentence_transformers import SentenceTransformer
    except ImportError as e:
        print(f"[embed] Required dependency not installed: {e}", file=sys.stderr)
        print("[embed] Install with: pip install sentence-transformers torch", file=sys.stderr)
        return 1
    
    try:
        model = SentenceTransformer(model_name)
    except Exception as e:
        print(f"[embed] Failed to load model {model_name}: {e}", file=sys.stderr)
        return 1
    
    # Generate embeddings
    embeddings = model.encode(texts, convert_to_tensor=True, show_progress_bar=False)
    
    # L2 normalize if requested
    if args.normalize:
        import torch.nn.functional as F
        embeddings = F.normalize(embeddings, p=2, dim=1)
    
    # Truncate dimensions if requested (Matryoshka)
    if args.dims and args.dims < embeddings.shape[1]:
        embeddings = embeddings[:, :args.dims]
    
    # Convert to numpy
    embeddings = embeddings.cpu().numpy()
    
    if args.binary:
        # Output raw float32 little-endian bytes
        import sys
        for emb in embeddings:
            sys.stdout.buffer.write(emb.astype("<f4").tobytes())
    else:
        # Default: JSON float array per line
        for emb in embeddings:
            print(json.dumps(emb.tolist()))
    
    return 0


RISK_CHOICES = (
    "read_only",
    "mutating",
    "destructive",
    "unclear",
)


def build_risk_payload(
    *,
    operation: str,
    cwd: str,
    piped_context: str,
    recent_risk: str = "",
    last_cmd: str = "",
    exit_code: int = 0,
    git_status: str = "",
    history: str = "",
    output_tail: str = "",
    last_digest: str = "",
    model: str = "",
) -> dict[str, typing.Any]:
    """Build one strict System One operation-risk choice request."""
    state = (
        f"cwd: {cwd}\n"
        f"recent_risk:\n{recent_risk or '(none)'}\n"
        f"piped_context:\n{piped_context or '(none)'}\n"
        f"operation:\n{operation}\n"
        f"last_cmd: {last_cmd or '(none)'}\n"
        f"exit_code: {exit_code}\n"
        f"git_status: {git_status or '(none)'}\n"
        f"history:\n{history or '(none)'}\n"
        f"last_output_tail:\n{output_tail or '(none)'}\n"
        f"last_digest:\n{last_digest or '(none)'}"
    )
    payload: dict[str, typing.Any] = {
        "state": state,
        "questions": {
            "risk": {
                "type": "choice",
                "instructions": operation,
                "criteria": {
                    "read_only": (
                        "only observes state and does not change files"
                    ),
                    "mutating": (
                        "changes state but is bounded or reversible"
                    ),
                    "destructive": (
                        "deletes, overwrites, reformats, or is hard to reverse"
                    ),
                    "unclear": (
                        "the operation cannot be determined safely"
                    ),
                },
            }
        },
    }
    if model:
        payload["model"] = model
    return payload


def parse_risk_response(
    payload: dict[str, typing.Any],
) -> tuple[str, dict[str, float]]:
    """Validate and return one risk choice and probability map."""
    answers = payload.get("answers")
    if not isinstance(answers, dict):
        raise ValueError("System One response has no answers object")
    risk = answers.get("risk")
    if not isinstance(risk, dict):
        raise ValueError("System One response has no risk result")
    if risk.get("type") != "choice":
        raise ValueError("System One risk answer is not a choice")
    choice = risk.get("choice")
    if not isinstance(choice, str) or choice not in RISK_CHOICES:
        raise ValueError("System One risk choice is invalid")
    raw_probabilities = risk.get("probabilities")
    if not isinstance(raw_probabilities, dict):
        raise ValueError("System One risk probabilities are missing")
    probabilities: dict[str, float] = {}
    for label in RISK_CHOICES:
        value = raw_probabilities.get(label)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
            or not 0.0 <= float(value) <= 1.0
        ):
            raise ValueError(
                f"System One risk probability is invalid: {label}"
            )
        probabilities[label] = float(value)
    if set(raw_probabilities) != set(RISK_CHOICES):
        raise ValueError("System One risk probability labels are invalid")
    probability_sum = sum(probabilities.values())
    if not 0.98 <= probability_sum <= 1.02:
        raise ValueError("System One risk probabilities do not sum to 1")
    if choice not in probabilities:
        raise ValueError("System One top risk choice is missing")
    return choice, probabilities


def call_risk(node: Node, payload: dict[str, typing.Any]) -> tuple[
    str,
    dict[str, float],
]:
    """Call the Lemur System One endpoint for operation risk."""
    base_url = node.system1_url.rstrip("/")
    endpoint = (
        f"{base_url}/systemone"
        if base_url.endswith("/v1")
        else f"{base_url}/v1/systemone"
    )
    data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        endpoint,
        data=data,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Crapsh-Feature": "risk",
            "X-Crapsh-Local-Only": "true",
            **_auth_headers(node.api_key),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=node.timeout) as response:
            body: object = json.loads(
                response.read().decode("utf-8")
            )
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail_payload: object = json.loads(
                exc.read().decode("utf-8")
            )
            if isinstance(detail_payload, dict):
                error = detail_payload.get("error")
                if isinstance(error, dict):
                    message = error.get("message")
                    if isinstance(message, str):
                        detail = f": {message}"
        except (
            json.JSONDecodeError,
            UnicodeDecodeError,
            OSError,
        ):
            pass
        raise RuntimeError(
            f"System One returned HTTP {exc.code}{detail}"
        ) from exc
    except (
        urllib.error.URLError,
        TimeoutError,
        json.JSONDecodeError,
        OSError,
        UnicodeDecodeError,
    ) as exc:
        raise RuntimeError(f"System One request failed: {exc}") from exc
    if not isinstance(body, dict):
        raise RuntimeError("System One response is not a JSON object")
    return parse_risk_response(body)


def format_risk_result(
    choice: str,
    probabilities: dict[str, float],
) -> str:
    """Format one compact, human-readable risk result."""
    ranked = sorted(
        probabilities.items(),
        key=lambda item: (-item[1], RISK_CHOICES.index(item[0])),
    )
    parts = [
        f"{label}={int(probability * 100.0 + 0.5)}%"
        for label, probability in ranked
    ]
    return f"risk: {choice}  " + "  ".join(parts)


def cmd_risk(node: Node, args: argparse.Namespace) -> int:
    """Classify one operation as read-only, mutating, destructive, or unclear."""
    try:
        piped_context = read_piped_context(args)
    except ValueError as exc:
        print(f"[crapsh] {exc}", file=sys.stderr)
        return 1

    conversation_file = getattr(args, "conversation_file", None)
    try:
        recent_risk = format_risk_history(
            load_risk_history(conversation_file)
        )
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(
            f"[crapsh] Risk history unavailable: {exc}",
            file=sys.stderr,
        )
        return 1

    digest = ""
    if LAST_DIGEST.exists():
        digest = LAST_DIGEST.read_text(
            encoding="utf-8",
            errors="replace",
        )[:1500]
    payload = build_risk_payload(
        operation=args.operation,
        cwd=args.cwd,
        piped_context=piped_context,
        recent_risk=recent_risk,
        last_cmd=str(getattr(args, "last_cmd", "")).strip(),
        exit_code=int(getattr(args, "exit_code", 0)),
        git_status=str(getattr(args, "git_status", "")).strip(),
        history=str(getattr(args, "history", "")).strip(),
        output_tail=str(getattr(args, "output_tail", "")).strip(),
        last_digest=digest,
        model=node.system1_model,
    )
    try:
        choice, probabilities = call_risk(node, payload)
    except (RuntimeError, ValueError) as exc:
        print(f"[crapsh] {exc}", file=sys.stderr)
        return 1

    answer = format_risk_result(choice, probabilities)
    try:
        save_risk_turn(
            conversation_file,
            str(args.operation),
            answer,
            piped_context,
        )
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(
            f"[crapsh] Risk history could not be saved: {exc}",
            file=sys.stderr,
        )
        return 1
    print(answer)
    capture_memory(
        source="crapsh",
        feature="risk",
        kind="classification",
        workspace=args.cwd,
        summary=(
            f"Classified operation risk for: {str(args.operation).strip()}. "
            f"Result: {choice}."
        ),
        tags=("system1", "risk"),
        files=(),
        outcome="complete",
        model=node.system1_model or node.model,
    )
    return 0


TRIAGE_CHOICES = (
    "file_search",
    "shell_command",
    "qa",
    "plan",
    "code_generation",
    "explanation",
)


def build_triage_payload(
    *,
    request: str,
    cwd: str,
    piped_context: str,
    recent_triage: str = "",
    last_cmd: str = "",
    exit_code: int = 0,
    git_status: str = "",
    history: str = "",
    output_tail: str = "",
    last_digest: str = "",
    model: str = "",
) -> dict[str, typing.Any]:
    """Build one strict System One request-intent choice."""
    state = (
        f"cwd: {cwd}\n"
        f"recent_triage:\n{recent_triage or '(none)'}\n"
        f"piped_context:\n{piped_context or '(none)'}\n"
        f"request:\n{request}\n"
        f"last_cmd: {last_cmd or '(none)'}\n"
        f"exit_code: {exit_code}\n"
        f"git_status: {git_status or '(none)'}\n"
        f"history:\n{history or '(none)'}\n"
        f"last_output_tail:\n{output_tail or '(none)'}\n"
        f"last_digest:\n{last_digest or '(none)'}"
    )
    payload: dict[str, typing.Any] = {
        "state": state,
        "questions": {
            "triage": {
                "type": "choice",
                "instructions": request,
                "criteria": {
                    "file_search": (
                        "find or inspect named files or text matches"
                    ),
                    "shell_command": (
                        "run or present a concrete Unix shell operation"
                    ),
                    "qa": (
                        "review source, files, output, or configuration"
                    ),
                    "plan": (
                        "break a task into ordered implementation steps"
                    ),
                    "code_generation": (
                        "generate source code or a code patch"
                    ),
                    "explanation": (
                        "answer a question without changing state"
                    ),
                },
            }
        },
    }
    if model:
        payload["model"] = model
    return payload


def parse_triage_response(
    payload: dict[str, typing.Any],
) -> tuple[str, dict[str, float]]:
    """Validate and return one triage choice and probability map."""
    answers = payload.get("answers")
    if not isinstance(answers, dict):
        raise ValueError("System One response has no answers object")
    triage = answers.get("triage")
    if not isinstance(triage, dict):
        raise ValueError("System One response has no triage result")
    if triage.get("type") != "choice":
        raise ValueError("System One triage answer is not a choice")
    choice = triage.get("choice")
    if not isinstance(choice, str) or choice not in TRIAGE_CHOICES:
        raise ValueError("System One triage choice is invalid")
    raw_probabilities = triage.get("probabilities")
    if not isinstance(raw_probabilities, dict):
        raise ValueError("System One triage probabilities are missing")
    probabilities: dict[str, float] = {}
    for label in TRIAGE_CHOICES:
        value = raw_probabilities.get(label)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
            or not 0.0 <= float(value) <= 1.0
        ):
            raise ValueError(
                f"System One triage probability is invalid: {label}"
            )
        probabilities[label] = float(value)
    if set(raw_probabilities) != set(TRIAGE_CHOICES):
        raise ValueError("System One triage probability labels are invalid")
    probability_sum = sum(probabilities.values())
    if not 0.98 <= probability_sum <= 1.02:
        raise ValueError("System One triage probabilities do not sum to 1")
    if choice not in probabilities:
        raise ValueError("System One top triage choice is missing")
    return choice, probabilities


def call_triage(
    node: Node,
    payload: dict[str, typing.Any],
) -> tuple[str, dict[str, float]]:
    """Call the Lemur System One endpoint for request triage."""
    base_url = node.system1_url.rstrip("/")
    endpoint = (
        f"{base_url}/systemone"
        if base_url.endswith("/v1")
        else f"{base_url}/v1/systemone"
    )
    data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        endpoint,
        data=data,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Crapsh-Feature": "triage",
            "X-Crapsh-Local-Only": "true",
            **_auth_headers(node.api_key),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=node.timeout) as response:
            body: object = json.loads(
                response.read().decode("utf-8")
            )
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail_payload: object = json.loads(
                exc.read().decode("utf-8")
            )
            if isinstance(detail_payload, dict):
                error = detail_payload.get("error")
                if isinstance(error, dict):
                    message = error.get("message")
                    if isinstance(message, str):
                        detail = f": {message}"
        except (
            json.JSONDecodeError,
            UnicodeDecodeError,
            OSError,
        ):
            pass
        raise RuntimeError(
            f"System One returned HTTP {exc.code}{detail}"
        ) from exc
    except (
        urllib.error.URLError,
        TimeoutError,
        json.JSONDecodeError,
        OSError,
        UnicodeDecodeError,
    ) as exc:
        raise RuntimeError(f"System One request failed: {exc}") from exc
    if not isinstance(body, dict):
        raise RuntimeError("System One response is not a JSON object")
    return parse_triage_response(body)


def format_triage_result(
    choice: str,
    probabilities: dict[str, float],
) -> str:
    """Format one compact, human-readable triage result."""
    ranked = sorted(
        probabilities.items(),
        key=lambda item: (-item[1], TRIAGE_CHOICES.index(item[0])),
    )
    parts = [
        f"{label}={int(probability * 100.0 + 0.5)}%"
        for label, probability in ranked
    ]
    return f"triage: {choice}  " + "  ".join(parts)


def cmd_triage(node: Node, args: argparse.Namespace) -> int:
    """Classify one request by primary intent."""
    try:
        piped_context = read_piped_context(args)
    except ValueError as exc:
        print(f"[crapsh] {exc}", file=sys.stderr)
        return 1

    conversation_file = getattr(args, "conversation_file", None)
    try:
        recent_triage = format_triage_history(
            load_triage_history(conversation_file)
        )
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(
            f"[crapsh] Triage history unavailable: {exc}",
            file=sys.stderr,
        )
        return 1

    digest = ""
    if LAST_DIGEST.exists():
        digest = LAST_DIGEST.read_text(
            encoding="utf-8",
            errors="replace",
        )[:1500]
    payload = build_triage_payload(
        request=args.request,
        cwd=args.cwd,
        piped_context=piped_context,
        recent_triage=recent_triage,
        last_cmd=str(getattr(args, "last_cmd", "")).strip(),
        exit_code=int(getattr(args, "exit_code", 0)),
        git_status=str(getattr(args, "git_status", "")).strip(),
        history=str(getattr(args, "history", "")).strip(),
        output_tail=str(getattr(args, "output_tail", "")).strip(),
        last_digest=digest,
        model=node.system1_model,
    )
    try:
        choice, probabilities = call_triage(node, payload)
    except (RuntimeError, ValueError) as exc:
        print(f"[crapsh] {exc}", file=sys.stderr)
        return 1

    answer = format_triage_result(choice, probabilities)
    try:
        save_triage_turn(
            conversation_file,
            str(args.request),
            answer,
            piped_context,
        )
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(
            f"[crapsh] Triage history could not be saved: {exc}",
            file=sys.stderr,
        )
        return 1
    print(answer)
    capture_memory(
        source="crapsh",
        feature="triage",
        kind="classification",
        workspace=args.cwd,
        summary=(
            f"Triaged request: {str(args.request).strip()}. "
            f"Result: {choice}."
        ),
        tags=("system1", "triage"),
        files=(),
        outcome="complete",
        model=node.system1_model or node.model,
    )
    return 0


def cmd_gen(node: Node, args: argparse.Namespace) -> int:
    """Generate code from one prompt and optional piped context."""
    try:
        piped_context = read_piped_context(args)
    except ValueError as exc:
        print(f"[crapsh] {exc}", file=sys.stderr)
        return 1

    conversation_file = getattr(args, "conversation_file", None)
    try:
        recent_generation = format_gen_history(
            load_gen_history(conversation_file)
        )
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(
            f"[crapsh] Generation history unavailable: {exc}",
            file=sys.stderr,
        )
        return 1

    digest = ""
    if LAST_DIGEST.exists():
        digest = LAST_DIGEST.read_text(
            encoding="utf-8",
            errors="replace",
        )[:1500]

    system = (
        "You are a code generation assistant. Return source code or a "
        "a concise clarification question when the prompt is genuinely "
        "ambiguous or missing required details. Return raw source code "
        "without Markdown fences or explanatory prose. Do not wrap code "
        "in JSON or shell-menu data. Do not include shell commands that "
        "install, compile, test, save, or run the code. Do not ask the "
        "user to execute or run the generated code. Ask for clarification "
        "only when it is needed to generate the correct result."
    )
    prompt = (
        f"prompt: {args.prompt}\n"
        f"recent_generation:\n{recent_generation or '(none)'}\n"
        f"piped_context:\n{piped_context or '(none)'}\n"
        f"cwd: {args.cwd}\n"
        f"last_cmd: {getattr(args, 'last_cmd', '') or '(none)'}\n"
        f"exit_code: {getattr(args, 'exit_code', 0)}\n"
        f"git_status: {getattr(args, 'git_status', '') or '(none)'}\n"
        f"history:\n{getattr(args, 'history', '') or '(none)'}\n"
        f"last_output_tail:\n{getattr(args, 'output_tail', '') or '(none)'}\n"
        f"last_digest:\n{digest or '(none)'}"
    )
    prompt = append_retrieved_memory(
        prompt,
        str(args.prompt),
        args.cwd,
    )
    try:
        raw, _ = generate_local(
            node,
            prompt,
            system,
            json_mode=False,
            task="code_generation",
            routing_context={
                "prompt": args.prompt,
                "recent_generation": recent_generation,
                "piped_context": piped_context,
                "cwd": args.cwd,
                "last_exit_code": getattr(args, "exit_code", 0),
                "git_status": getattr(args, "git_status", ""),
                "history": getattr(args, "history", ""),
                "output_tail": getattr(args, "output_tail", ""),
            },
            max_tokens=getattr(args, "max_tokens", 256),
            temperature=getattr(args, "temp", 0.7),
            top_p=getattr(args, "top_p", 0.9),
            stop=getattr(args, "stop", None),
            seed=getattr(args, "seed", None),
        )
    except Exception as exc:
        print(
            f"[crapsh] Code generation failed: {exc}",
            file=sys.stderr,
        )
        return 1

    generated = strip_generated_code(raw)
    if not generated:
        print(
            "[crapsh] Code generation returned no output.",
            file=sys.stderr,
        )
        return 1
    try:
        save_gen_turn(
            conversation_file,
            str(args.prompt),
            generated,
            piped_context,
        )
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(
            f"[crapsh] Generation history could not be saved: {exc}",
            file=sys.stderr,
        )
        return 1
    print(generated)
    capture_memory(
        source="crapsh",
        feature="gen",
        kind="outcome",
        workspace=args.cwd,
        summary=(
            f"Generated source for: {str(args.prompt).strip()}. "
            "No generated source or piped content was persisted in memory."
        ),
        tags=("generation",),
        files=(),
        outcome="complete",
        model=node.model,
    )
    return 0


def cmd_fill(node: Node, args: argparse.Namespace) -> int:
    """Predict missing [MASK] tokens in text from stdin or FILE."""
    import sys
    import json
    
    # Read input text
    texts = []
    if args.files:
        for f in args.files:
            try:
                content = f.read_text(encoding="utf-8", errors="replace")
                texts.append(content)
            except Exception as e:
                print(f"[fill] Failed to read {f}: {e}", file=sys.stderr)
                return 1
    else:
        content = sys.stdin.read()
        if content:
            texts.append(content)
    
    if not texts:
        return 0
    
    # Join multiple files with double newline
    full_text = "\n\n".join(texts)
    
    mask_token = args.token
    if mask_token not in full_text:
        print(f"[fill] No mask token '{mask_token}' found in input", file=sys.stderr)
        return 1
    
    # Use fill-in-middle task with default LLM
    system = f"You are a fill-in-the-middle completion model. Complete the text by replacing each '{mask_token}' with the most likely continuation. Return only the completed text."
    prompt = f"Complete the following text by filling in each '{mask_token}':\n\n{full_text}"
    
    try:
        raw, _ = generate_local(
            node,
            prompt,
            system,
            json_mode=False,
            task="fill_in_middle",
            routing_context={},
            max_tokens=256,
            temperature=0.3,
            top_p=0.9,
            stop=[mask_token],
        )
    except Exception as exc:
        print(f"[fill] Generation failed: {exc}", file=sys.stderr)
        return 1
    
    filled = raw.strip()
    
    if args.json:
        result = [{"input": t, "output": filled, "mask_token": mask_token} for t in texts]
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(filled)
    
    return 0


def cmd_sim(node: Node, args: argparse.Namespace) -> int:
    """Compute semantic cosine similarity between texts."""
    import sys
    import json
    
    try:
        import torch
        from sentence_transformers import SentenceTransformer
    except ImportError as e:
        print(f"[sim] Required dependency not installed: {e}", file=sys.stderr)
        print("[sim] Install with: pip install sentence-transformers torch", file=sys.stderr)
        return 1
    
    model_name = media_model_for(node, "sim", args.model)
    
    try:
        model = SentenceTransformer(model_name)
    except Exception as e:
        print(f"[sim] Failed to load model {model_name}: {e}", file=sys.stderr)
        return 1
    
    delimiter = args.delimiter
    if delimiter == "\\t":
        delimiter = "\t"
    
    threshold = args.threshold if args.threshold is not None else -1.0
    
    # Pipe mode: score each stdin line against --query
    if args.query:
        query_text = args.query
        query_emb = model.encode([query_text], convert_to_tensor=True, show_progress_bar=False)
        
        for line in sys.stdin:
            line = line.rstrip("\n\r")
            if not line:
                continue
            
            cand_emb = model.encode([line], convert_to_tensor=True, show_progress_bar=False)
            
            # Cosine similarity
            sim = torch.nn.functional.cosine_similarity(query_emb, cand_emb, dim=1).item()
            
            if sim >= threshold:
                print(f"{sim:.6f}{delimiter}{line}")
        return 0
    
    # Direct mode: compare text_a and text_b (or stdin)
    text_a = args.text_a
    if not text_a:
        print("[sim] TEXT_A required when not using --query", file=sys.stderr)
        return 1
    
    text_b = args.text_b
    if not text_b:
        text_b = sys.stdin.read().strip()
        if not text_b:
            print("[sim] TEXT_B required (or pipe to stdin)", file=sys.stderr)
            return 1
    
    emb_a = model.encode([text_a], convert_to_tensor=True, show_progress_bar=False)
    emb_b = model.encode([text_b], convert_to_tensor=True, show_progress_bar=False)
    
    sim = torch.nn.functional.cosine_similarity(emb_a, emb_b, dim=1).item()
    print(f"{sim:.6f}")
    return 0


def cmd_rerank(node: Node, args: argparse.Namespace) -> int:
    """Reorder candidate passages from stdin by relevance to QUERY using a cross-encoder."""
    import sys
    import json
    
    try:
        import torch
        from sentence_transformers import CrossEncoder
    except ImportError as e:
        print(f"[rerank] Required dependency not installed: {e}", file=sys.stderr)
        print("[rerank] Install with: pip install sentence-transformers torch", file=sys.stderr)
        return 1
    
    model_name = media_model_for(node, "rerank", args.model)
    
    try:
        model = CrossEncoder(model_name)
    except Exception as e:
        print(f"[rerank] Failed to load model {model_name}: {e}", file=sys.stderr)
        return 1
    
    query = args.query
    
    # Read candidates from stdin
    candidates = []
    for line in sys.stdin:
        line = line.rstrip("\n\r")
        if line:
            candidates.append(line)
    
    if not candidates:
        return 0
    
    # Read file contents if --files flag
    if args.files:
        file_contents = []
        for path in candidates:
            try:
                content = pathlib.Path(path).read_text(encoding="utf-8", errors="replace")
                file_contents.append(content)
            except Exception as e:
                print(f"[rerank] Failed to read {path}: {e}", file=sys.stderr)
                return 1
        candidates = file_contents
    
    # Score query-candidate pairs
    pairs = [[query, cand] for cand in candidates]
    scores = model.predict(pairs, show_progress_bar=False)
    
    # Sort by score descending
    ranked = sorted(zip(scores, candidates), key=lambda x: x[0], reverse=True)
    
    # Apply top-k
    if args.top_k:
        ranked = ranked[:args.top_k]
    
    # Output
    if args.json:
        result = [{"score": float(score), "text": text} for score, text in ranked]
        print(json.dumps(result, ensure_ascii=False))
    elif args.scores:
        for score, text in ranked:
            print(f"{score:.6f}\t{text}")
    else:
        for score, text in ranked:
            print(text)
    
    return 0


def cmd_change_review(node: Node, args: argparse.Namespace) -> int:
    """Review one bounded staged/working diff or named file set."""
    stream_mode = bool(getattr(args, "stream", False))

    def emit_error(scope: str, message: str) -> int:
        if stream_mode:
            _emit_ndjson({"type": "error", "scope": scope, "message": message})
        else:
            print(
                json.dumps(
                    {
                        "node": "none",
                        "summary": "",
                        "findings": [],
                        "scope": scope,
                        "reason": message,
                    }
                )
            )
        return 1

    try:
        piped_context = read_piped_context(args)
    except ValueError as error:
        return emit_error("(none)", str(error))

    named_files = list(getattr(args, "named_files", []))
    named_files.extend(
        list(getattr(args, "named_files_extra", []))
    )
    try:
        if piped_context:
            review_context = bound_change_review_diff(piped_context)
            scope = "piped"
        else:
            review_context, scope = build_change_review_diff(
                str(getattr(args, "cwd", ".")),
                staged=bool(getattr(args, "staged", False)),
                working=bool(getattr(args, "working", False)),
                named_files=named_files,
                from_commit=str(getattr(args, "from_commit", "")),
                menu=bool(getattr(args, "menu", False)),
            )
    except ValueError as error:
        return emit_error("(none)", str(error))

    if not review_context:
        if stream_mode:
            _emit_ndjson(
                {
                    "type": "done",
                    "node": "none",
                    "scope": scope,
                    "summary": "No changes found to review.",
                    "findings": [],
                }
            )
        else:
            print(
                json.dumps(
                    {
                        "node": "none",
                        "summary": "No changes found to review.",
                        "findings": [],
                        "scope": scope,
                    }
                )
            )
        return 0

    system = (
        "You are a senior code reviewer. Inspect only the supplied diff or "
        "named text files. Perform a read-only review for correctness, "
        "regressions, security, error handling, tests, API compatibility, "
        "concurrency, data loss, and shell safety. Prefer high-confidence "
        "findings grounded in the supplied context. Do not recommend or "
        "execute shell actions. Return ONLY JSON in this shape: "
        '{"summary": "short review summary", "findings": '
        '[{"severity": "critical|high|medium|low|info", '
        '"file": "path", "line": 1, "message": "specific defect", '
        '"fix": "safe corrective guidance"}]}.'
    )
    request = str(getattr(args, "request", "")).strip()
    prompt = (
        "Code change review scope\n"
        f"scope: {scope}\n"
        f"cwd: {getattr(args, 'cwd', '.')}\n"
        f"focus: {request or '(none)'}\n"
        f"review_context:\n{review_context or '(none)'}"
    )
    prompt = append_retrieved_memory(
        prompt,
        "code review " + (request or scope),
        str(getattr(args, "cwd", ".")),
    )
    on_reasoning = (
        (lambda delta: _emit_ndjson({"type": "think", "delta": delta}))
        if stream_mode
        else None
    )
    try:
        raw, node_name = generate_local(
            node,
            prompt,
            system,
            json_mode=True,
            task="code_review",
            routing_context={
                "cwd": getattr(args, "cwd", "."),
                "scope": scope,
                "request": request,
                "named_files": named_files,
                "diff": review_context,
            },
            reasoning=node.autopilot_reasoning,
            on_reasoning=on_reasoning,
            force_stream=stream_mode,
        )
        parsed = parse_json_object(raw)
        summary = str(parsed.get("summary", "")).strip()
        findings = clean_qa_findings(parsed.get("findings"))
    except Exception as error:
        return emit_error(scope, str(error))
    if not summary:
        summary = (
            "No high-confidence review findings were reported."
            if not findings
            else "Change review found issues requiring attention."
        )
    if stream_mode:
        for finding in findings:
            _emit_ndjson({"type": "finding", "data": finding})
        _emit_ndjson(
            {
                "type": "done",
                "node": node_name,
                "scope": scope,
                "summary": summary,
                "findings": findings,
            }
        )
    else:
        print(
            json.dumps(
                {
                    "node": node_name,
                    "summary": summary,
                    "findings": findings,
                    "scope": scope,
                }
            )
        )
    capture_memory(
        source="crapsh",
        feature="change_review",
        kind="outcome",
        workspace=str(getattr(args, "cwd", ".")),
        summary=(
            f"Reviewed {scope} changes. {summary} "
            f"Findings={len(findings)}."
        ),
        tags=("code_review", scope),
        files=tuple(named_files),
        outcome="complete",
        model=node.model,
    )
    return 0


def cmd_qa(node: Node, args: argparse.Namespace) -> int:
    """Run read-only QA review across files and piped context."""
    files = list(getattr(args, "files", []))
    named_files = list(getattr(args, "named_files", []))
    files.extend(named_files)
    try:
        piped_context = read_piped_context(args)
    except ValueError as error:
        print(
            json.dumps(
                {
                    "node": "none",
                    "summary": "",
                    "findings": [],
                    "actions": [],
                    "reason": str(error),
                }
            )
        )
        return 1

    if not files and not piped_context:
        print(
            json.dumps(
                {
                    "node": "none",
                    "summary": "",
                    "findings": [],
                    "actions": [],
                    "reason": (
                        "QA requires at least one file argument or piped context"
                    ),
                }
            )
        )
        return 1

    try:
        file_context, builtin_findings = build_qa_file_context(
            files,
            str(getattr(args, "cwd", ".")),
        )
    except ValueError as error:
        print(
            json.dumps(
                {
                    "node": "none",
                    "summary": "",
                    "findings": [],
                    "actions": [],
                    "reason": str(error),
                }
            )
        )
        return 1

    system = (
            """
            You are a senior QA reviewer finding defects that line-by-line code review misses. Use only the supplied text, diffs, and any explicitly provided tool output; treat unknown extensions as plain text, do not assume unprovided tool results exist, and do not edit files or run commands. Focus on cross-file contract/schema/flag drift, state/lifecycle/cache/concurrency hazards, environment/config/boundary assumptions, spec/doc/test mismatches, security issues, and silent failures. Only cite file/line numbers directly present in the input; omit or null unverified lines. Optional actions must be read-only inspection commands; never suggest deleting files or exposing secrets.
            """
        "Return ONLY JSON in this shape: "
        '{"summary": "short QA summary", "findings": '
        '[{"severity": "high|medium|low", "file": "path", "line": 1, '
        '"message": "specific defect", "fix": "safe corrective guidance"}], '
        '"actions": [{"label": "short label", "cmd": "read-only command"}]}. '
        "Actions are optional and must be read-only inspection commands. "
        "Never recommend deleting files or exposing secrets."
    )
    prompt = (
        "Quality-assurance scope\n"
        f"cwd: {getattr(args, 'cwd', '.')}\n"
        f"piped_context:\n{piped_context or '(none)'}\n"
        f"file_context:\n{file_context or '(none)'}\n"
        "deterministic_findings:\n"
        f"{json.dumps(builtin_findings, ensure_ascii=True)}"
    )
    prompt = append_retrieved_memory(
        prompt,
        "quality assurance " + " ".join(str(path) for path in files),
        str(getattr(args, "cwd", ".")),
    )
    try:
        raw, node_name = generate_local(
            node,
            prompt,
            system,
            json_mode=True,
            task="quality_assurance",
            routing_context={
                "cwd": getattr(args, "cwd", "."),
                "files": files,
                "piped_context": piped_context,
                "deterministic_findings": builtin_findings,
            },
        )
        parsed = parse_json_object(raw)
        summary = str(parsed.get("summary", "")).strip()
        model_findings = clean_qa_findings(parsed.get("findings"))
    except Exception as error:
        print(
            json.dumps(
                {
                    "node": "none",
                    "summary": "",
                    "findings": builtin_findings,
                    "actions": [],
                    "reason": str(error),
                }
            )
        )
        return 1

    findings = clean_qa_findings([*builtin_findings, *model_findings])
    actions = [
        action
        for action in clean_plan_actions(parsed.get("actions", []))
        if not is_destructive(action["cmd"])
    ]
    if not summary:
        summary = (
            "No high-confidence QA findings were reported."
            if not findings
            else "QA review found issues requiring attention."
        )
    print(
        json.dumps(
            {
                "node": node_name,
                "summary": summary,
                "findings": findings,
                "actions": actions,
            }
        )
    )
    capture_memory(
        source="crapsh",
        feature="qa",
        kind="outcome",
        workspace=str(getattr(args, "cwd", ".")),
        summary=(
            f"QA reviewed {len(files)} input file(s). {summary} "
            f"Findings={len(findings)}."
        ),
        tags=("qa",),
        files=tuple(str(path) for path in files),
        outcome="complete",
        model=node.model,
    )
    return 0


def clean_natural_plan_steps(steps: object) -> list[str]:
    """Normalize model-generated natural-language plan steps."""
    if not isinstance(steps, list):
        return []
    cleaned: list[str] = []
    for step in steps:
        if not isinstance(step, str):
            continue
        text = step.strip()
        if not text or text.startswith("#"):
            continue
        text = re.sub(r"^\d+[.)]\s*", "", text)
        text = re.sub(r"^[-*]\s+", "", text)
        if text:
            cleaned.append(text)
    return cleaned[:20]


def generate_natural_plan(
    node: Node,
    cwd: str,
    title: str,
    piped_context: str,
) -> tuple[str, list[str]]:
    """Generate natural-language plan title and steps from piped context."""
    system = (
        "You are a shell planning assistant. Convert the supplied piped "
        "context and optional title into a short, actionable natural-language "
        "plan. Return ONLY JSON in this shape: "
        '{"title": "short plan title", "steps": '
        '["natural-language step", "natural-language step"]}. '
        "Use one imperative or investigative step per line. Do not output "
        "shell commands, comments, fences, or explanations."
    )
    prompt = (
        f"cwd: {cwd}\n"
        f"title: {title or '(none)'}\n"
        f"piped_context:\n{piped_context}"
    )
    prompt = append_retrieved_memory(
        prompt,
        title or "shell plan",
        cwd,
    )
    raw, _ = generate_local(
        node,
        prompt,
        system,
        json_mode=True,
        task="plan_generation",
        routing_context={
            "cwd": cwd,
            "title": title,
            "piped_context": piped_context,
        },
    )
    parsed = parse_json_object(raw)
    generated_title = str(parsed.get("title", "")).strip()
    steps = clean_natural_plan_steps(parsed.get("steps"))
    if not steps:
        raise RuntimeError("Plan generation returned no natural-language steps")
    if not generated_title:
        generated_title = title or "Piped context plan"
    return generated_title, steps


def cmd_plan_editor(node: Node, args: argparse.Namespace) -> int:
    """Open Neovim for the natural-language shell plan editor."""
    import planui

    cwd = pathlib.Path(args.cwd).resolve()
    state_dir = STATE_DIR / "plans"
    shell = pathlib.Path("/usr/bin/zsh")
    try:
        piped_context = read_piped_context(args)
    except ValueError as error:
        print(
            f"[crapsh] Plan editor unavailable: {error}",
            file=sys.stderr,
        )
        return 1

    initial_text = str(getattr(args, "initial", "")).strip()
    initial_title = re.sub(r"^#\s*", "", initial_text).strip()
    plan_title = initial_title
    initial = initial_text.splitlines() if initial_text else [""]
    pipe_seed = bool(piped_context)
    if piped_context:
        try:
            generated_title, steps = generate_natural_plan(
                node,
                str(cwd),
                initial_title,
                piped_context,
            )
            plan_title = generated_title
        except Exception as error:
            print(
                f"[crapsh] Plan generation failed: {error}",
                file=sys.stderr,
            )
            return 1
        initial = [
            f"# {generated_title}",
            *steps,
        ]
    try:
        rc = planui.run_editor(
            cwd=cwd,
            state_dir=state_dir,
            shell=shell,
            initial=initial,
            pipe_seed=pipe_seed,
        )
        capture_memory(
            source="crapsh",
            feature="plan_editor",
            kind="outcome",
            workspace=str(cwd),
            summary=(
                f"Planner editor closed for: {plan_title or 'untitled plan'}. "
                f"Generated steps={len(initial) - 1}."
            ),
            tags=("plan", "neovim"),
            files=(),
            outcome="complete" if rc == 0 else "failure",
            model=node.model,
        )
        return rc
    except (OSError, RuntimeError) as error:
        print(f"[crapsh] Plan editor unavailable: {error}", file=sys.stderr)
        return 1


def cmd_translate_plan_line(node: Node, args: argparse.Namespace) -> int:
    """Print one shell command translated by the plan-line worker."""
    try:
        command = translate_plan_line(
            node,
            args.natural_line,
            args.cwd,
            getattr(args, "script_context", ""),
        )
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        return 1
    print(command)
    capture_memory(
        source="crapsh",
        feature="planline",
        kind="outcome",
        workspace=args.cwd,
        summary=(
            f"Translated plan step: {str(args.natural_line).strip()}. "
            "The generated shell command was not stored in memory."
        ),
        tags=("plan", "translation"),
        files=(),
        outcome="complete",
        model=node.model,
    )
    return 0



    digest = ""
    if LAST_DIGEST.exists():
        digest = LAST_DIGEST.read_text(
            encoding="utf-8",
            errors="replace",
        )[:1500]
    request = str(getattr(args, "request", "")).strip()
    system = (
        "You are a concise Unix shell planner. Return ONLY JSON: "
        '{"actions": [{"label": "short label", "cmd": "shell command"}]}. '
        "Include at most 3 likely next actions, with no duplicates, fences, "
        "prose, or explanatory fields. Keep each label to four words or fewer "
        "and each command to 120 characters or fewer. Prefer cwd-relative "
        "commands and do not include temporary-path experiments."
    )
    if request:
        system += (
            " The active request is primary: translate that concise command "
            "intent into one to three directly useful shell commands. Use the "
            "history and output only as supporting context. Do not turn "
            "ignore, list, show, inspect, or status requests into deletion "
            "commands; prefer safe configuration or read-only commands. "
            "Resolve ambiguous scope to the current repository/cwd and never "
            "choose global or system-wide options unless explicitly requested."
            " For `.gitignore` requests, append narrowly scoped entries to "
            "the current repository `.gitignore`; never replace the file with "
            "`>` or emit a multiline file-content block as a command. If the "
            "request contains `gitignore` or `git ignore`, prefer short "
            "`grep -qxF` plus `printf` append commands that avoid duplicate "
            "entries."
        )
    history = str(getattr(args, "history", "")).strip() or "(none)"
    output_tail = str(getattr(args, "output_tail", "")).strip() or "(none)"
    prompt = (
        f"active_request: {request or '(none)'}\n"
        f"cwd: {args.cwd}\n"
        f"last_cmd: {args.last_cmd}\n"
        f"exit_code: {args.exit_code}\n"
        f"git_status: {args.git_status}\n"
        f"history:\n{history}\n"
        f"last_output_tail:\n{output_tail}\n"
        f"last_digest:\n{digest}"
    )
    prompt = append_retrieved_memory(
        prompt,
        request or "next shell actions",
        args.cwd,
    )
    try:
        raw, node_name = generate_local(
            node,
            prompt,
            system,
            json_mode=True,
            task="next_actions",
            routing_context={
                "request": request,
                "cwd": args.cwd,
                "last_exit_code": args.exit_code,
                "history": history,
                "output_tail": output_tail,
                "git_status": args.git_status,
            },
        )
        parsed = parse_json_object(raw)
        actions = clean_menu_candidates(parsed.get("actions", []))
    except Exception as exc:
        print(
            json.dumps(
                {
                    "node": "none",
                    "actions": [],
                    "reason": str(exc),
                }
            )
        )
        return 1

    print(json.dumps({"node": node_name, "actions": actions}))
    capture_memory(
        source="crapsh",
        feature="plan",
        kind="outcome",
        workspace=args.cwd,
        summary=(
            f"Planned next actions for: {request or 'recent shell state'}. "
            f"Candidate_count={len(actions)}."
        ),
        tags=("plan", "shell"),
        files=(),
        outcome="complete",
        model=node.model,
    )
    return 0


def cmd_plan(node: Node, args: argparse.Namespace) -> int:
    """New 3-stage plan command: create/open .crapsh/plans/<slug>/ and launch crapvim."""
    cwd = pathlib.Path(args.cwd).resolve()
    plan_dir = cwd / ".crapsh" / "plans" / args.slug
    plan_dir.mkdir(parents=True, mode=0o700, exist_ok=True)

    state_file = plan_dir / "state.json"
    req_file = plan_dir / "01-requirements.md"

    # If stdin is piped or --stdin-file provided, write to 01-requirements.md
    stdin_content = ""
    if not sys.stdin.isatty():
        stdin_content = sys.stdin.read()
    elif args.stdin_file:
        stdin_content = args.stdin_file.read_text(encoding="utf-8")

    if stdin_content:
        # Write as initial draft
        lines = stdin_content.strip().splitlines()
        if not lines or not lines[0].startswith("#"):
            lines = ["# Requirements draft", ""] + lines
        req_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Initialize state.json if missing
    if not state_file.exists():
        import json
        state = {
            "slug": args.slug,
            "active_stage": "requirements",
            "stages": {
                "requirements": {"file": "01-requirements.md", "input_sha256": None, "output_sha256": None, "gate": "pending"},
                "spec": {"file": "02-spec.md", "input_sha256": None, "output_sha256": None, "gate": "pending"},
                "plan": {"file": "03-plan.md", "input_sha256": None, "output_sha256": None, "gate": "pending"},
            },
        }
        state_file.write_text(json.dumps(state, indent=2), encoding="utf-8")

    # Launch crapvim in planning mode
    nvim = shutil.which("nvim")
    if not nvim:
        print("[crapsh] Neovim not found in PATH", file=sys.stderr)
        return 1

    # Use the vibe-plan module
    init_lua = f"lua require('vibe-plan').open('{plan_dir}')"
    result = subprocess.run([nvim, "-c", init_lua], cwd=cwd, check=False)
    return result.returncode


def cmd_plan_sh(node: Node, args: argparse.Namespace) -> int:
    """Old plan command (renamed to plan-sh): generate next shell actions."""
    digest = ""
    if LAST_DIGEST.exists():
        digest = LAST_DIGEST.read_text(
            encoding="utf-8",
            errors="replace",
        )[:1500]
    request = str(getattr(args, "request", "")).strip()
    system = (
        "You are a concise Unix shell planner. Return ONLY JSON: "
        '{"actions": [{"label": "short label", "cmd": "shell command"}]}. '
        "Include at most 3 likely next actions, with no duplicates, fences, "
        "prose, or explanatory fields. Keep each label to four words or fewer "
        "and each command to 120 characters or fewer. Prefer cwd-relative "
        "commands and do not include temporary-path experiments."
    )
    if request:
        system += (
            " The active request is primary: translate that concise command "
            "intent into one to three directly useful shell commands. Use the "
            "history and output only as supporting context. Do not turn "
            "ignore, list, show, inspect, or status requests into deletion "
            "commands; prefer safe configuration or read-only commands. "
            "Resolve ambiguous scope to the current repository/cwd and never "
            "choose global or system-wide options unless explicitly requested."
            " For `.gitignore` requests, append narrowly scoped entries to "
            "the current repository `.gitignore`; never replace the file with "
            "`>` or emit a multiline file-content block as a command. If the "
            "request contains `gitignore` or `git ignore`, prefer short "
            "`grep -qxF` plus `printf` append commands that avoid duplicate "
            "entries."
        )
    history = str(getattr(args, "history", "")).strip() or "(none)"
    output_tail = str(getattr(args, "output_tail", "")).strip() or "(none)"
    prompt = (
        f"active_request: {request or '(none)'}\n"
        f"cwd: {args.cwd}\n"
        f"last_cmd: {args.last_cmd}\n"
        f"exit_code: {args.exit_code}\n"
        f"git_status: {args.git_status}\n"
        f"history:\n{history}\n"
        f"last_output_tail:\n{output_tail}\n"
        f"last_digest:\n{digest}"
    )
    prompt = append_retrieved_memory(
        prompt,
        request or "next shell actions",
        args.cwd,
    )
    try:
        raw, node_name = generate_local(
            node,
            prompt,
            system,
            json_mode=True,
            task="next_actions",
            routing_context={
                "request": request,
                "cwd": args.cwd,
                "last_exit_code": args.exit_code,
                "history": history,
                "output_tail": output_tail,
                "git_status": args.git_status,
            },
        )
        parsed = parse_json_object(raw)
        actions = clean_menu_candidates(parsed.get("actions", []))
    except Exception as exc:
        print(
            json.dumps(
                {
                    "node": "none",
                    "actions": [],
                    "reason": str(exc),
                }
            )
        )
        return 1

    print(json.dumps({"node": node_name, "actions": actions}))
    capture_memory(
        source="crapsh",
        feature="plan",
        kind="outcome",
        workspace=args.cwd,
        summary=(
            f"Planned next actions for: {request or 'recent shell state'}. "
            f"Candidate_count={len(actions)}."
        ),
        tags=("plan", "shell"),
        files=(),
        outcome="complete",
        model=node.model,
    )
    return 0



def cmd_tui(node: Node, args: argparse.Namespace) -> int:
    if (
        not getattr(args, "force_tui", False)
        and not sys.stdin.isatty()
    ):
        return cmd_plan(node, args)

    ns = argparse.Namespace(**vars(args))
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        plan_rc = cmd_plan(node, ns)
    try:
        data = json.loads(buffer.getvalue())
    except json.JSONDecodeError as exc:
        print(f"[crapsh] Invalid planner response: {exc}", file=sys.stderr)
        return 1
    if plan_rc != 0:
        reason = str(data.get("reason", "Planning failed"))
        print(f"[crapsh] {reason}", file=sys.stderr)
        return 1

    actions = clean_menu_candidates(data.get("actions", []))
    lines = [
        f"{action['label']} :: {action['cmd']}"
        for action in actions
    ]
    lines.append("Return to prompt :: ")

    if shutil.which("fzf"):
        try:
            proc = subprocess.run(
                [
                    "fzf",
                    "--prompt=crapsh> ",
                    "--height=40%",
                    "--reverse",
                ],
                input="\n".join(lines),
                text=True,
                capture_output=True,
            )
        except OSError as exc:
            print(f"[crapsh] fzf unavailable: {exc}", file=sys.stderr)
            return 1
        chosen = proc.stdout.strip()
        if "::" in chosen:
            print(chosen.split("::", 1)[1].strip())
        return 0

    try:
        tty = open("/dev/tty", "r+", encoding="utf-8")
    except OSError as exc:
        print(f"[crapsh] No controlling terminal: {exc}", file=sys.stderr)
        return 1
    with tty:
        for idx, line in enumerate(lines, start=1):
            print(f"[{idx}] {line}", file=tty)
        print(
            "Select number (Enter to cancel): ",
            end="",
            file=tty,
            flush=True,
        )
        choice = tty.readline().strip()
    if choice.isdigit():
        num = int(choice) - 1
        if 0 <= num < len(lines) and "::" in lines[num]:
            print(lines[num].split("::", 1)[1].strip())
    return 0


def cmd_autopilot_run(args: argparse.Namespace) -> int:
    """Run one approved script through the Bubblewrap autopilot boundary."""
    import autopilot

    script_file = pathlib.Path(args.script_file).expanduser().resolve()
    workspace = pathlib.Path(args.cwd).expanduser().resolve()
    try:
        if script_file.stat().st_size > AUTOPILOT_SCRIPT_MAX_BYTES:
            raise ValueError("autopilot script is too large")
        script = script_file.read_text(encoding="utf-8", errors="strict")
    except (OSError, UnicodeError, ValueError) as error:
        print(f"[crapsh] Invalid autopilot script: {error}", file=sys.stderr)
        return 1
    try:
        return autopilot.run_sandboxed(
            script,
            workspace=workspace,
            bwrap=pathlib.Path(args.bwrap),
            shell=pathlib.Path(args.shell),
        )
    except autopilot.SandboxError as error:
        print(f"[crapsh] {error}", file=sys.stderr)
        return 1


def cmd_autopilot_backup(args: argparse.Namespace) -> int:
    """Create the owner-private pre-run workspace backup."""
    import autopilot

    try:
        result = autopilot.create_workspace_backup(
            workspace=pathlib.Path(args.cwd),
            backup_root=pathlib.Path(args.backup_dir),
        )
    except autopilot.BackupError as error:
        print(f"[crapsh] {error}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "path": str(result.path),
                "repository": result.repository,
                "incremental": result.incremental,
                "mode": "incremental" if result.incremental else "full",
            }
        )
    )
    return 0


def cmd_autopilot_allow(args: argparse.Namespace) -> int:
    """Manage one exact persistent autopilot allowlist."""
    import autopilot

    allowlist = pathlib.Path(
        getattr(
            args,
            "allowlist",
            os.environ.get(
                "CRAPSH_AUTOPILOT_ALLOWLIST",
                str(autopilot.default_allowlist_path()),
            ),
        )
    ).expanduser().resolve()
    try:
        if getattr(args, "clear", False):
            changed = autopilot.clear_allowlist(allowlist)
            print(
                json.dumps(
                    {
                        "changed": changed,
                        "commands": [],
                        "path": str(allowlist),
                    }
                )
            )
            return 0
        if getattr(args, "list", False):
            commands = autopilot.list_allowed_commands(allowlist)
            print(
                json.dumps(
                    {
                        "commands": list(commands),
                        "path": str(allowlist),
                    }
                )
            )
            return 0
        command = str(getattr(args, "cmd", "")).strip()
        if not command:
            raise autopilot.BackupError(
                "usage: autopilot allow COMMAND | "
                "autopilot deny COMMAND"
            )
        if getattr(args, "remove", False):
            changed = autopilot.deny_command(command, allowlist)
        else:
            changed = autopilot.allow_command(command, allowlist)
        print(
            json.dumps(
                {
                    "changed": changed,
                    "command": command,
                    "path": str(allowlist),
                }
            )
        )
        return 0
    except autopilot.BackupError as error:
        print(f"[crapsh] {error}", file=sys.stderr)
        return 1


def cmd_autopilot_report(args: argparse.Namespace) -> int:
    """Print and persist one post-run workspace change report."""
    import autopilot

    try:
        report = autopilot.create_change_report(
            workspace=pathlib.Path(args.cwd),
            backup=pathlib.Path(args.backup),
        )
    except autopilot.BackupError as error:
        print(f"[crapsh] {error}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "path": str(report.path),
                "added": list(report.added),
                "modified": list(report.modified),
                "removed": list(report.removed),
            }
        )
    )
    return 0


def cmd_autopilot_next(node: Node, args: argparse.Namespace) -> int:
    """Predict, validate, and risk-check one autopilot action."""
    import autopilot

    script_file = getattr(args, "script_file", None)
    script_path = (
        pathlib.Path(script_file).expanduser().resolve()
        if script_file is not None
        else None
    )
    script_text = ""
    display_command = ""
    system = (
        "You are the next-action planner for a cautious local shell autopilot. "
        "Return ONLY one JSON object with one of these exact shapes: "
        '{"status":"continue","reason":"why this is next","plan":'
        '["short current plan step","short next plan step"],'
        '"action":{"label":"short label","cmd":"one shell command"}}, '
        '{"status":"done","reason":"why the goal is complete"}, or '
        '{"status":"blocked","reason":"why progress is unsafe or impossible"}. '
        "Include up to 5 short, plain-language plan steps. Update the plan on "
        "every continue response. Keep completed steps and the next step in the "
        "list. Do not include shell commands in the plan."
        "Produce exactly one command and never multiple actions. The command "
        "must be one line, cwd-relative when possible, bounded, local, and "
        "suitable for a network-isolated writable workspace. Never propose "
        "privileged, remote, package-installing, disk, service-management, "
        "broad deletion, history-rewriting, or destructive commands. Use "
        "command output and exit status as evidence. Report done only when the "
        "goal has direct verification evidence."
    )
    prompt = (
        f"goal: {args.goal}\n"
        f"cwd: {args.cwd}\n"
        f"step: {args.step}\n"
        f"last_cmd: {args.last_cmd or '(none)'}\n"
        f"exit_code: {args.exit_code}\n"
        f"git_status: {args.git_status or '(none)'}\n"
        f"history:\n{args.history or '(none)'}\n"
        f"last_output_tail:\n{args.output_tail or '(none)'}"
    )
    prompt = append_retrieved_memory(
        prompt,
        str(args.goal),
        args.cwd,
    )
    node_name = "planner-script"
    if args.step == 0 and script_path is not None:
        try:
            if script_path.stat().st_size > AUTOPILOT_SCRIPT_MAX_BYTES:
                raise ValueError("autopilot script is too large")
            script_text = script_path.read_text(
                encoding="utf-8",
                errors="strict",
            )
        except (OSError, UnicodeError, ValueError) as error:
            print(
                json.dumps(
                    {
                        "node": node_name,
                        "status": "blocked",
                        "reason": f"Autopilot script is unavailable: {error}",
                    }
                )
            )
            return 1
        proposal = autopilot.Proposal(
            status="continue",
            reason="Run the approved planner script in the sandbox",
            command=script_text,
            label="Run planner script",
        )
        display_command = (
            f"autopilot-run --script-file {shlex.quote(str(script_path))}"
        )
    else:
        try:
            raw, node_name = generate_local(
                node,
                prompt,
                system,
                json_mode=True,
                task="next_actions",
                routing_context={
                    "goal": args.goal,
                    "cwd": args.cwd,
                    "step": args.step,
                    "last_exit_code": args.exit_code,
                    "history": args.history,
                    "output_tail": args.output_tail,
                    "git_status": args.git_status,
                },
                reasoning=node.autopilot_reasoning,
                max_tokens=node.autopilot_max_tokens,
            )
            proposal = autopilot.parse_proposal(parse_json_object(raw))
        except Exception as error:
            print(
                json.dumps(
                    {
                        "node": "none",
                        "status": "blocked",
                        "reason": f"Autopilot planning failed: {error}",
                    }
                )
            )
            return 1
        display_command = proposal.command

    if proposal.status != "continue":
        print(
            json.dumps(
                {
                    "node": node_name,
                    "status": proposal.status,
                    "reason": proposal.reason,
                    "plan": list(proposal.plan),
                }
            )
        )
        return 0

    risk_payload = build_risk_payload(
        operation=proposal.command,
        cwd=args.cwd,
        piped_context="",
        last_cmd=args.last_cmd,
        exit_code=args.exit_code,
        git_status=args.git_status,
        history=args.history,
        output_tail=args.output_tail,
        model=node.system1_model,
    )
    try:
        choice, probabilities = call_risk(node, risk_payload)
        risk = autopilot.RiskDecision(
            choice=choice,
            probabilities=probabilities,
        )
        threshold_raw = os.environ.get(
            "CRAPSH_AUTOPILOT_RISK_THRESHOLD",
            str(autopilot.DEFAULT_RISK_THRESHOLD),
        )
        try:
            allowed_commands = frozenset(
                autopilot.list_allowed_commands()
            )
        except autopilot.BackupError as error:
            print(
                json.dumps(
                    {
                        "node": node_name,
                        "status": "blocked",
                        "reason": f"Autopilot allowlist unavailable: {error}",
                        "action": {
                            "label": proposal.label,
                            "cmd": display_command,
                        },
                        "plan": list(proposal.plan),
                    }
                )
            )
            return 0
        policy = autopilot.AutopilotPolicy(
            risk_threshold=float(threshold_raw),
            allowlist=allowed_commands,
        )
        decision = policy.evaluate(proposal.command, risk)
    except (RuntimeError, ValueError) as error:
        print(
            json.dumps(
                {
                    "node": node_name,
                    "status": "blocked",
                    "reason": f"Autopilot risk check failed: {error}",
                    "action": {
                        "label": proposal.label,
                        "cmd": display_command,
                    },
                }
            )
        )
        return 0

    if not decision.allowed:
        print(
            json.dumps(
                {
                    "node": node_name,
                    "status": "blocked",
                    "reason": decision.reason,
                    "action": {
                        "label": proposal.label,
                        "cmd": display_command,
                    },
                    "risk": {
                        "choice": choice,
                        "probabilities": probabilities,
                    },
                    "plan": list(proposal.plan),
                }
            )
        )
        return 0

    result: dict[str, typing.Any] = {
        "node": node_name,
        "status": "ready",
        "reason": proposal.reason,
        "plan": list(proposal.plan),
        "action": {
            "label": proposal.label,
            "cmd": display_command,
        },
        "risk": {
            "choice": choice,
            "probabilities": probabilities,
        },
    }
    if script_text and script_path is not None:
        result["script_file"] = str(script_path)
    print(json.dumps(result))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="crapsh.py")
    parser.add_argument(
        "-c",
        "--command",
        help="Run one shell command in the crapsh environment and exit",
    )
    sub = parser.add_subparsers(dest="subcmd", required=False)

    p_fix = sub.add_parser("fix")
    p_fix.add_argument("--cmd", required=True)
    p_fix.add_argument("--exit-code", type=int, required=True)
    p_fix.add_argument("--stderr-file", default="")
    p_fix.add_argument("--max-lines", type=int, default=50)

    p_comp = sub.add_parser("complete")
    p_comp.add_argument("--cwd", default=".")
    p_comp.add_argument("--buffer", required=True)

    p_sum = sub.add_parser("summarize")
    p_sum.add_argument("--log-file", default=None, help="Path to log file; if omitted, reads stdin")
    p_sum.add_argument("--threshold", type=int, default=100)
    p_sum.add_argument("--exit-code", type=int)
    p_sum.add_argument("--cmd", default="")
    p_sum.add_argument("--cwd", default=".")
    p_sum.add_argument("--git-status", default="")
    p_sum.add_argument("--history", default="")
    p_sum.add_argument("--output-tail", default="")
    p_sum.add_argument("--guide", default="", help="User guidance to steer the summary")

    p_context = sub.add_parser("context")
    p_context.add_argument("--timeout", type=float, default=0.3)
    p_context.add_argument("--max-context", type=int, default=32768)
    p_warm = sub.add_parser("warm")
    p_warm.add_argument("--timeout", type=float, default=30)
    p_memory = sub.add_parser("memory")
    p_memory.add_argument(
        "memory_args",
        nargs=argparse.REMAINDER,
        help="arguments forwarded to the memory manager",
    )
    p_autopilot_run = sub.add_parser("autopilot-run")
    p_autopilot_run.add_argument(
        "--script-file",
        type=pathlib.Path,
        required=True,
    )
    p_autopilot_run.add_argument("--cwd", default=".")
    p_autopilot_run.add_argument(
        "--bwrap",
        type=pathlib.Path,
        default=pathlib.Path("/usr/bin/bwrap"),
    )
    p_autopilot_run.add_argument(
        "--shell",
        type=pathlib.Path,
        default=pathlib.Path("/usr/bin/zsh"),
    )
    p_autopilot_allow = sub.add_parser("autopilot-allow")
    p_autopilot_allow.add_argument(
        "--allowlist",
        type=pathlib.Path,
    )
    allow_action = p_autopilot_allow.add_mutually_exclusive_group()
    allow_action.add_argument("--remove", action="store_true")
    allow_action.add_argument("--list", action="store_true")
    allow_action.add_argument("--clear", action="store_true")
    p_autopilot_allow.add_argument("--cmd", default="")
    p_autopilot_backup = sub.add_parser("autopilot-backup")
    p_autopilot_backup.add_argument("--cwd", required=True)
    p_autopilot_backup.add_argument(
        "--backup-dir",
        type=pathlib.Path,
        default=AUTOPILOT_DEFAULT_BACKUP_DIR,
    )
    p_autopilot_report = sub.add_parser("autopilot-report")
    p_autopilot_report.add_argument("--cwd", required=True)
    p_autopilot_report.add_argument(
        "--backup",
        type=pathlib.Path,
        required=True,
    )
    p_autopilot_next = sub.add_parser("autopilot-next")
    p_autopilot_next.add_argument("--cwd", required=True)
    p_autopilot_next.add_argument("--goal", required=True)
    p_autopilot_next.add_argument("--last-cmd", default="")
    p_autopilot_next.add_argument("--exit-code", type=int, default=0)
    p_autopilot_next.add_argument("--git-status", default="")
    p_autopilot_next.add_argument("--history", default="")
    p_autopilot_next.add_argument("--output-tail", default="")
    p_autopilot_next.add_argument("--step", type=int, default=0)
    p_autopilot_next.add_argument("--script-file", type=pathlib.Path)
    p_help = sub.add_parser("help")
    p_help.add_argument(
        "topic",
        nargs="?",
        default="",
        help="Command to show detailed usage for",
    )
    p_models = sub.add_parser("models")
    p_models.add_argument(
        "--config-dir",
        default=str(pathlib.Path.home() / ".config/crapsh"),
    )
    p_models.add_argument(
        "--lifecycle-script",
        default="/usr/local/sbin/ikllamalifecycle",
    )

    # New 3-stage plan command (replaces old plan)
    p_plan = sub.add_parser("plan")
    p_plan.add_argument("slug", help="Plan slug/name (directory under .crapsh/plans/)")
    p_plan.add_argument("--cwd", default=".")
    p_plan.add_argument("--stdin-file", type=pathlib.Path, help="Optional file to seed 01-requirements.md")

    # Old plan command renamed to plan-sh
    p_plan_sh = sub.add_parser("plan-sh")
    p_plan_sh.add_argument("--cwd", default=".")
    p_plan_sh.add_argument("--request", default="")
    p_plan_sh.add_argument("--last-cmd", default="")
    p_plan_sh.add_argument("--exit-code", type=int, default=0)
    p_plan_sh.add_argument("--git-status", default="")
    p_plan_sh.add_argument("--history", default="")
    p_plan_sh.add_argument("--output-tail", default="")

    p_tui = sub.add_parser("tui")
    p_tui.add_argument("--cwd", default=".")
    p_tui.add_argument("--request", default="")
    p_tui.add_argument("--last-cmd", default="")
    p_tui.add_argument("--exit-code", type=int, default=0)
    p_tui.add_argument("--git-status", default="")
    p_tui.add_argument("--history", default="")
    p_tui.add_argument("--output-tail", default="")
    p_ask = sub.add_parser("ask")
    p_ask.add_argument("--cwd", default=".")
    p_ask.add_argument("--question", default="")
    p_ask.add_argument("--stdin-file", type=pathlib.Path)
    p_ask.add_argument("--conversation-file", type=pathlib.Path)
    p_ask.add_argument("--reset", action="store_true")
    p_ask.add_argument("--last-cmd", default="")
    p_ask.add_argument("--exit-code", type=int, default=0)
    p_ask.add_argument("--git-status", default="")
    p_ask.add_argument("--history", default="")
    p_ask.add_argument("--output-tail", default="")
    p_gen = sub.add_parser("gen")
    p_gen.add_argument("--cwd", default=".")
    p_gen.add_argument("--prompt", default="")
    p_gen.add_argument("--stdin-file", type=pathlib.Path)
    p_gen.add_argument("--conversation-file", type=pathlib.Path)
    p_gen.add_argument("--last-cmd", default="")
    p_gen.add_argument("--exit-code", type=int, default=0)
    p_gen.add_argument("--git-status", default="")
    p_gen.add_argument("--history", default="")
    p_gen.add_argument("--output-tail", default="")
    p_gen.add_argument("-n", "--max-tokens", type=int, default=256, help="Maximum tokens to generate (default: 256)")
    p_gen.add_argument("-T", "--temp", type=float, default=0.7, help="Sampling temperature (default: 0.7)")
    p_gen.add_argument("-p", "--top-p", type=float, default=0.9, help="Nucleus sampling threshold (default: 0.9)")
    p_gen.add_argument("-s", "--stop", action="append", help="Stop generation on STR (repeatable)")
    p_gen.add_argument("-S", "--seed", type=int, help="RNG seed for reproducible output")
    p_gen.add_argument("--no-stream", action="store_true", help="Buffer full output before writing to stdout")
    p_fill = sub.add_parser("fill")
    p_fill.add_argument("-k", "--top-k", type=int, default=1, help="Show top NUM candidate predictions (default: 1)")
    p_fill.add_argument("-t", "--token", default="[MASK]", help="Custom mask token string (default: [MASK])")
    p_fill.add_argument("-s", "--scores", action="store_true", help="Include probabilities (implied when -k > 1)")
    p_fill.add_argument("-j", "--json", action="store_true", help="Output JSON array of predictions")
    p_fill.add_argument("files", nargs="*", type=pathlib.Path, help="Files to fill (default: stdin)")
    p_sim = sub.add_parser("sim")
    p_sim.add_argument(
        "--model",
        default="",
        help="Embedding model (default: configured sim_model)",
    )
    p_sim.add_argument("-q", "--query", help="Score each line from stdin against TEXT")
    p_sim.add_argument("-t", "--threshold", type=float, help="Only print lines with similarity >= FLOAT")
    p_sim.add_argument("-d", "--delimiter", default="\t", help="Output delimiter between score and line (default: TAB)")
    p_sim.add_argument("text_a", nargs="?", help="First text to compare")
    p_sim.add_argument("text_b", nargs="?", help="Second text to compare (default: stdin)")
    p_rerank = sub.add_parser("rerank")
    p_rerank.add_argument(
        "--model",
        default="",
        help="Cross-encoder model (default: configured rerank_model)",
    )
    p_rerank.add_argument("-k", "--top-k", type=int, help="Only output the top NUM ranked results")
    p_rerank.add_argument("-f", "--files", action="store_true", help="Treat stdin lines as file paths and read their contents")
    p_rerank.add_argument("-s", "--scores", action="store_true", help="Prefix each output line with its relevance score")
    p_rerank.add_argument("-j", "--json", action="store_true", help="Output JSON array of {score, text} objects")
    p_rerank.add_argument("query", help="Query text to rank against")
    p_maybe = sub.add_parser("maybe")
    p_maybe.add_argument("--cwd", default=".")
    p_maybe.add_argument("--question", default="")
    p_maybe.add_argument("--stdin-file", type=pathlib.Path)
    p_maybe.add_argument("--conversation-file", type=pathlib.Path)
    p_maybe.add_argument("--last-cmd", default="")
    p_maybe.add_argument("--exit-code", type=int, default=0)
    p_maybe.add_argument("--git-status", default="")
    p_maybe.add_argument("--history", default="")
    p_maybe.add_argument("--output-tail", default="")
    p_query = sub.add_parser("query")
    p_query.add_argument("--question", default="")
    p_query.add_argument("question_args", nargs="*", help="Question as positional arguments (if --question not used)")
    p_query.add_argument("--context-file", type=pathlib.Path)
    p_query.add_argument("--server", action="store_true")
    p_query.add_argument("--host", default="127.0.0.1")
    p_query.add_argument("--port", type=int, default=8084)
    p_query.add_argument(
        "--model",
        default="",
        help="QA model (default: configured query_model)",
    )
    p_query.add_argument("--host-for-query", default="127.0.0.1")
    p_query.add_argument("--port-for-query", type=int, default=8084)
    p_query.add_argument("-o", "--offsets", action="store_true", help="Print START:END byte offsets alongside the answer")
    p_query.add_argument("-s", "--score", action="store_true", help="Print confidence score on stderr (or in JSON with -j)")
    p_query.add_argument("-j", "--json", action="store_true", help="Output JSON object with answer, score, and span")
    p_tag = sub.add_parser("tag")
    p_tag.add_argument(
        "--model",
        default="",
        help="Classification model (default: configured tag_model)",
    )
    p_tag.add_argument("-l", "--line", action="store_true", help="Classify each line independently instead of whole input")
    p_tag.add_argument("-s", "--scores", action="store_true", help="Prefix output with confidence score")
    p_tag.add_argument("-c", "--filter", default="", help="Only pass through inputs matching LABEL (like grep)")
    p_tag.add_argument("-t", "--threshold", type=float, default=0.0, help="Minimum confidence required to match (default: 0.0)")
    p_tag.add_argument("-j", "--json", action="store_true", help="Output newline-delimited JSON objects")
    p_tag.add_argument("files", nargs="*", type=pathlib.Path, help="Files to classify (default: stdin)")
    p_annotate = sub.add_parser("annotate")
    p_annotate.add_argument(
        "--model",
        default="",
        help="NER model (default: configured annotate_model)",
    )
    p_annotate.add_argument("-i", "--inline", action="store_true", help="Print text with inline [token/LABEL] tags instead of TSV")
    p_annotate.add_argument("-f", "--filter", default="", help="Only emit spans matching LABEL")
    p_annotate.add_argument("-s", "--scores", action="store_true", help="Include confidence score column in TSV output")
    p_annotate.add_argument("-j", "--json", action="store_true", help="Output JSON array of span objects")
    p_annotate.add_argument("files", nargs="*", type=pathlib.Path, help="Files to annotate (default: stdin)")
    p_tqa = sub.add_parser("tqa")
    p_tqa.add_argument(
        "--model",
        default="",
        help="Table QA model (default: configured tqa_model)",
    )
    p_tqa.add_argument("-d", "--delimiter", default="", help="Input field delimiter (default: auto-detect)")
    p_tqa.add_argument("-H", "--no-header", action="store_true", help="Treat the first row as data, not column names")
    p_tqa.add_argument("-c", "--cells", action="store_true", help="Include source cell coordinates in output")
    p_tqa.add_argument("-j", "--json", action="store_true", help="Output structured JSON with answer and coordinates")
    p_tqa.add_argument("query", help="Natural language question")
    p_tqa.add_argument("file", nargs="?", type=pathlib.Path, help="Input file (default: stdin)")
    p_classify = sub.add_parser("classify")
    p_classify.add_argument(
        "--model",
        default="",
        help="NLI model (default: configured classify_model)",
    )
    p_classify.add_argument("-a", "--all", action="store_true", help="Print all labels sorted by descending score")
    p_classify.add_argument("-M", "--multi-label", action="store_true", help="Treat labels as independent (sigmoid instead of softmax)")
    p_classify.add_argument("-s", "--scores", action="store_true", help="Include numeric probability scores")
    p_classify.add_argument("-l", "--line", action="store_true", help="Classify each line independently")
    p_classify.add_argument("-j", "--json", action="store_true", help="Output JSON object mapping labels to scores")
    p_classify.add_argument("labels", nargs="*", help="Candidate labels to score against")
    p_classify.add_argument("-f", "--file", type=pathlib.Path, help="Input file (default: stdin)")
    p_xlate = sub.add_parser("xlate")
    p_xlate.add_argument("-t", "--to", required=True, help="Target ISO 639-1 language code (required)")
    p_xlate.add_argument("--from", dest="from_lang", default="auto", help="Source ISO 639-1 code (default: auto-detect)")
    p_xlate.add_argument(
        "--model",
        default="",
        help="Translation model (default: configured xlate_model)",
    )
    p_xlate.add_argument("-b", "--batch", type=int, default=1, help="Batch size for line-by-line streaming (default: 1)")
    p_xlate.add_argument("-j", "--json", action="store_true", help="Output JSON with translation and metadata")
    p_xlate.add_argument("-f", "--file", type=pathlib.Path, help="Input file (default: stdin)")
    p_condense = sub.add_parser("condense")
    p_condense.add_argument(
        "--model",
        default="",
        help="Summarization model (default: configured condense_model)",
    )
    p_condense.add_argument("-n", "--sentences", type=int, help="Target number of sentences or bullet points")
    p_condense.add_argument("-r", "--ratio", type=float, help="Target length ratio relative to input (0.0 - 1.0)")
    p_condense.add_argument("-b", "--bullets", action="store_true", help="Format output as Markdown bullet points")
    p_condense.add_argument("-M", "--max-tokens", type=int, help="Hard cap on output tokens")
    p_condense.add_argument("files", nargs="*", type=pathlib.Path, help="Files to summarize (default: stdin)")
    p_embed = sub.add_parser("embed")
    p_embed.add_argument(
        "--model",
        default="",
        help="Embedding model (default: configured embed_model)",
    )
    p_embed.add_argument("-l", "--line", action="store_true", help="Emit one embedding per input line")
    p_embed.add_argument("-b", "--binary", action="store_true", help="Output raw little-endian float32 bytes")
    p_embed.add_argument("-N", "--normalize", action="store_true", help="L2-normalize output vectors")
    p_embed.add_argument("-d", "--dims", type=int, help="Truncate vector to NUM dimensions (Matryoshka models)")
    p_embed.add_argument("files", nargs="*", type=pathlib.Path, help="Files to embed (default: stdin)")
    p_risk = sub.add_parser("risk")
    p_risk.add_argument("--cwd", default=".")
    p_risk.add_argument("--operation", default="")
    p_risk.add_argument("--stdin-file", type=pathlib.Path)
    p_risk.add_argument("--conversation-file", type=pathlib.Path)
    p_risk.add_argument("--last-cmd", default="")
    p_risk.add_argument("--exit-code", type=int, default=0)
    p_risk.add_argument("--git-status", default="")
    p_risk.add_argument("--history", default="")
    p_risk.add_argument("--output-tail", default="")
    p_triage = sub.add_parser("triage")
    p_triage.add_argument("--cwd", default=".")
    p_triage.add_argument("--request", default="")
    p_triage.add_argument("--stdin-file", type=pathlib.Path)
    p_triage.add_argument("--conversation-file", type=pathlib.Path)
    p_triage.add_argument("--last-cmd", default="")
    p_triage.add_argument("--exit-code", type=int, default=0)
    p_triage.add_argument("--git-status", default="")
    p_triage.add_argument("--history", default="")
    p_triage.add_argument("--output-tail", default="")
    p_change_review = sub.add_parser("change-review")
    p_change_review.add_argument("--cwd", default=".")
    p_change_review.add_argument("--stdin-file", type=pathlib.Path)
    p_change_review.add_argument("--request", default="")
    p_change_review.add_argument("--staged", action="store_true")
    p_change_review.add_argument("--working", action="store_true")
    p_change_review.add_argument("--from", dest="from_commit", default="")
    p_change_review.add_argument("--menu", action="store_true")
    p_change_review.add_argument(
        "--stream",
        action="store_true",
        help="emit NDJSON reasoning, finding, and completion events",
    )
    p_change_review.add_argument(
        "--file",
        dest="named_files",
        action="append",
        default=[],
    )
    p_change_review.add_argument("named_files_extra", nargs="*")
    p_qa = sub.add_parser("qa")
    p_qa.add_argument("--cwd", default=".")
    p_qa.add_argument("--stdin-file", type=pathlib.Path)
    p_qa.add_argument(
        "--file",
        dest="named_files",
        action="append",
        default=[],
    )
    p_qa.add_argument("files", nargs="*")
    p_plan_edit = sub.add_parser("planedit")
    p_plan_edit.add_argument("--cwd", default=".")
    p_plan_edit.add_argument("--initial", default="")
    p_plan_edit.add_argument("--stdin-file", type=pathlib.Path)
    p_plan_line = sub.add_parser("planline")
    p_plan_line.add_argument("--cwd", default=".")
    p_plan_line.add_argument("--natural-line", required=True)
    p_plan_line.add_argument("--script-context", default="")
    sub.choices["tui"].add_argument(
        "--force-tui",
        action="store_true",
        help="open the menu even when stdin is not a TTY",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    """Run one crapsh command with cancellation-safe SIGINT handling."""
    signal.signal(signal.SIGINT, signal.default_int_handler)
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is not None:
        import start_crapsh

        return start_crapsh.main(["-c", args.command])
    if not args.subcmd:
        parser.print_help()
        return 1
    if args.subcmd == "memory":
        import memory

        return memory.main(args.memory_args)
    if args.subcmd == "autopilot-run":
        return cmd_autopilot_run(args)
    if args.subcmd == "autopilot-allow":
        return cmd_autopilot_allow(args)
    if args.subcmd == "autopilot-backup":
        return cmd_autopilot_backup(args)
    if args.subcmd == "autopilot-report":
        return cmd_autopilot_report(args)
    if args.subcmd == "help":
        return cmd_help(args)
    try:
        node = load_config()
    except ValueError as error:
        print(f"[crapsh] Invalid configuration: {error}", file=sys.stderr)
        return 2
    if args.subcmd == "fix":
        return cmd_fix(node, args)
    if args.subcmd == "complete":
        return cmd_complete(node, args)
    if args.subcmd == "summarize":
        return cmd_summarize(node, args)
    if args.subcmd == "warm":
        return cmd_warm(node, args)
    if args.subcmd == "autopilot-next":
        if not args.goal.strip():
            p = build_parser()
            p.error("autopilot-next requires --goal")
        return cmd_autopilot_next(node, args)
    if args.subcmd == "ask":
        if not args.reset and not args.question.strip():
            p = build_parser()
            p.error("ask requires --question unless --reset is used")
        return cmd_ask(node, args)
    if args.subcmd == "gen":
        if not args.prompt.strip():
            p = build_parser()
            p.error("gen requires --prompt")
        return cmd_gen(node, args)
    if args.subcmd == "fill":
        return cmd_fill(node, args)
    if args.subcmd == "sim":
        return cmd_sim(node, args)
    if args.subcmd == "rerank":
        return cmd_rerank(node, args)
    if args.subcmd == "maybe":
        if not args.question.strip():
            p = build_parser()
            p.error("maybe requires --question")
        return cmd_maybe(node, args)
    if args.subcmd == "query":
        question = args.question.strip()
        if not question and getattr(args, "question_args", None):
            question = " ".join(args.question_args).strip()
        if not args.server and not question:
            p = build_parser()
            p.error("query requires --question in query mode (or pass question as positional args)")
        return cmd_query(node, args)
    if args.subcmd == "tag":
        return cmd_tag(node, args)
    if args.subcmd == "annotate":
        return cmd_annotate(node, args)
    if args.subcmd == "tqa":
        return cmd_tqa(node, args)
    if args.subcmd == "classify":
        return cmd_classify(node, args)
    if args.subcmd == "xlate":
        return cmd_xlate(node, args)
    if args.subcmd == "condense":
        return cmd_condense(node, args)
    if args.subcmd == "embed":
        return cmd_embed(node, args)
    if args.subcmd == "risk":
        if not args.operation.strip():
            p = build_parser()
            p.error("risk requires --operation")
        return cmd_risk(node, args)
    if args.subcmd == "triage":
        if not args.request.strip():
            p = build_parser()
            p.error("triage requires --request")
        return cmd_triage(node, args)
    if args.subcmd == "change-review":
        args.named_files = [
            *getattr(args, "named_files", []),
            *getattr(args, "named_files_extra", []),
        ]
        args.named_files_extra = []
        return cmd_change_review(node, args)
    if args.subcmd == "qa":
        args.files = [
            *getattr(args, "named_files", []),
            *getattr(args, "files", []),
        ]
        args.named_files = []
        return cmd_qa(node, args)
    if args.subcmd == "planedit":
        return cmd_plan_editor(node, args)
    if args.subcmd == "planline":
        return cmd_translate_plan_line(node, args)
    if args.subcmd == "plan":
        return cmd_plan(node, args)
    if args.subcmd == "tui":
        return cmd_tui(node, args)
    if args.subcmd == "context":
        return cmd_context(node, args)
    if args.subcmd == "models":
        return cmd_models(node, args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
