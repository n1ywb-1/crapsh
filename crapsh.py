#!/usr/bin/env python3
"""crapsh - Tiered Ollama cluster router, context firewall, and TUI for Zsh."""

from __future__ import annotations

import argparse
import concurrent.futures
import dataclasses
import io
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import typing
import urllib.error
import urllib.request
from contextlib import redirect_stdout

STATE_DIR = pathlib.Path(os.environ.get("CRAPSH_STATE_DIR", "/tmp/crapsh"))
RR_FILE = STATE_DIR / "rr_index"
LAST_LOG = STATE_DIR / "last.log"
LAST_DIGEST = STATE_DIR / "last.digest"


@dataclasses.dataclass(frozen=True)
class Node:
    name: str
    url: str
    model: str
    timeout: float
    api_mode: str = "auto"


@dataclasses.dataclass(frozen=True)
class ClusterConfig:
    tier1: tuple[Node, ...]
    tier2: tuple[Node, ...]
    tier3: tuple[Node, ...]


def load_config() -> ClusterConfig:
    """Load node topology from environment with sensible cluster defaults."""
    general_api = os.environ.get("CRAPSH_API_MODE", "auto").strip().lower()
    return ClusterConfig(
        tier1=(
            Node(
                name="lemur",
                url=os.environ.get("CRAPSH_T1_URL", "http://lemur:11434"),
                model=os.environ.get("CRAPSH_T1_MODEL", "qwen3.5:35b-a3b"),
                timeout=float(os.environ.get("CRAPSH_T1_TIMEOUT", "45.0")),
                api_mode=os.environ.get(
                    "CRAPSH_T1_API",
                    general_api,
                ).strip().lower(),
            ),
        ),
        tier2=(
            Node(
                name="ollama2",
                url=os.environ.get("CRAPSH_T2_URL", "http://ollama2:11434"),
                model=os.environ.get("CRAPSH_T2_MODEL", "qwen3.5:4b"),
                timeout=float(os.environ.get("CRAPSH_T2_TIMEOUT", "20.0")),
                api_mode=os.environ.get(
                    "CRAPSH_T2_API",
                    general_api,
                ).strip().lower(),
            ),
        ),
        tier3=(),
    )


def ensure_state_dir() -> None:
    STATE_DIR.mkdir(parents=True, mode=0o700, exist_ok=True)
    if STATE_DIR.is_dir():
        STATE_DIR.chmod(0o700)


def pick_tier3_index(count: int) -> int:
    if count <= 0:
        raise ValueError("Tier 3 has no configured nodes")
    ensure_state_dir()
    idx = 0
    if RR_FILE.exists():
        raw = RR_FILE.read_text(encoding="utf-8").strip()
        if raw.isdigit():
            idx = int(raw) % count
    RR_FILE.write_text(str((idx + 1) % count), encoding="utf-8")
    return idx


def ordered_nodes(cfg: ClusterConfig, tier: int) -> list[Node]:
    """Return nodes starting with the requested tier, falling back cleanly."""
    t3_list = list(cfg.tier3)
    if t3_list:
        start = pick_tier3_index(len(t3_list))
        t3_list = t3_list[start:] + t3_list[:start]
    if tier == 1:
        return list(cfg.tier1) + list(cfg.tier2) + t3_list
    if tier == 2:
        return list(cfg.tier2) + t3_list + list(cfg.tier1)
    return t3_list + list(cfg.tier2) + list(cfg.tier1)


def call_ollama(
    node: Node,
    prompt: str,
    system: str,
    json_mode: bool = False,
) -> str:
    api_mode = node.api_mode.strip().lower()
    if api_mode not in {"auto", "ollama", "openai"}:
        raise ValueError(
            f"Unsupported API mode for {node.name}: {node.api_mode}"
        )
    if api_mode == "openai":
        return call_openai(node, prompt, system, json_mode=json_mode)
    if api_mode == "ollama":
        return call_ollama_api(node, prompt, system, json_mode=json_mode)

    try:
        return call_ollama_api(node, prompt, system, json_mode=json_mode)
    except urllib.error.HTTPError as exc:
        if exc.code not in {404, 405}:
            raise
        return call_openai(node, prompt, system, json_mode=json_mode)


def call_ollama_api(
    node: Node,
    prompt: str,
    system: str,
    json_mode: bool = False,
) -> str:
    payload: dict[str, typing.Any] = {
        "model": node.model,
        "prompt": prompt,
        "system": system,
        "stream": False,
        "options": {"temperature": 0.1},
    }
    if json_mode:
        payload["format"] = "json"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"{node.url.rstrip('/')}/api/generate",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=node.timeout) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    if not isinstance(body, dict):
        raise ValueError("Ollama returned a non-object JSON response")
    return str(body.get("response", "")).strip()


def call_openai(
    node: Node,
    prompt: str,
    system: str,
    json_mode: bool = False,
) -> str:
    del json_mode
    base_url = node.url.rstrip("/")
    endpoint = (
        f"{base_url}/chat/completions"
        if base_url.endswith("/v1")
        else f"{base_url}/v1/chat/completions"
    )
    payload: dict[str, typing.Any] = {
        "model": node.model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ],
        "stream": False,
        "temperature": 0.1,
    }
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=node.timeout) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    if not isinstance(body, dict):
        raise ValueError("OpenAI-compatible response is not a JSON object")
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("OpenAI-compatible response has no choices")
    first = choices[0]
    if not isinstance(first, dict):
        raise ValueError("OpenAI-compatible choice is not an object")
    message = first.get("message")
    if not isinstance(message, dict):
        raise ValueError("OpenAI-compatible choice has no message")
    content = message.get("content")
    if not isinstance(content, str):
        raise ValueError("OpenAI-compatible message content is not text")
    return content.strip()


def generate_with_fallback(
    cfg: ClusterConfig,
    tier: int,
    prompt: str,
    system: str,
    json_mode: bool = False,
) -> tuple[str, str]:
    errors: list[str] = []
    for node in ordered_nodes(cfg, tier):
        try:
            return (
                call_ollama(node, prompt, system, json_mode=json_mode),
                node.name,
            )
        except (
            urllib.error.URLError,
            TimeoutError,
            json.JSONDecodeError,
            OSError,
            ValueError,
        ) as exc:
            errors.append(f"{node.name}: {exc}")
    raise RuntimeError("All cluster tiers failed: " + "; ".join(errors))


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
            if "reset" in arguments:
                if "--hard" in arguments:
                    return True
            if "clean" in arguments:
                for argument in arguments:
                    if argument.startswith("-") and "f" in argument.lstrip("-").lower():
                        return True
        if executable == "find":
            if "-delete" in arguments:
                return True
        if executable == "chmod":
            if any(
                argument in {"-r", "--recursive"}
                or argument.startswith("--recursive")
                for argument in arguments
            ):
                return True
            if any(argument.startswith("-") and "r" in argument.lstrip("-").lower()
                   for argument in arguments):
                return True
        if executable == "dd":
            return True
        if executable.startswith("mkfs"):
            return True
    return False


def agent_mode() -> bool:
    return os.environ.get("AI_SH_MODE", "interactive") == "agent"


def chunk_lines(lines: list[str], chunk_size: int = 80) -> list[str]:
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    return [
        "\n".join(lines[index : index + chunk_size])
        for index in range(0, len(lines), chunk_size)
    ]


def cmd_fix(cfg: ClusterConfig, args: argparse.Namespace) -> int:
    stderr_text = ""
    if args.stderr_file and pathlib.Path(args.stderr_file).exists():
        raw_lines = pathlib.Path(args.stderr_file).read_text(
            encoding="utf-8",
            errors="replace",
        ).splitlines()
        stderr_text = "\n".join(raw_lines[-args.max_lines :])

    tier = 3 if args.exit_code == 127 or len(stderr_text) < 200 else 2
    system = (
        "You are a Unix shell diagnostician. Return ONLY JSON: "
        '{"cmd": "fixed command", "reason": "short reason"}.'
    )
    prompt = (
        f"Failed command: {args.cmd}\n"
        f"Exit code: {args.exit_code}\n"
        f"Stderr:\n{stderr_text}"
    )
    try:
        raw, node_name = generate_with_fallback(
            cfg,
            tier,
            prompt,
            system,
            json_mode=True,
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
    print(json.dumps(result))
    return 0


def cmd_complete(cfg: ClusterConfig, args: argparse.Namespace) -> int:
    system = (
        "Complete the partial Unix shell command. "
        "Output ONLY the completed command line, nothing else."
    )
    prompt = f"cwd: {args.cwd}\npartial: {args.buffer}"
    try:
        raw, node_name = generate_with_fallback(
            cfg,
            3,
            prompt,
            system,
            json_mode=False,
        )
    except Exception as exc:
        if agent_mode():
            print(
                json.dumps(
                    {
                        "cmd": args.buffer,
                        "reason": str(exc),
                        "node": "none",
                    }
                )
            )
        else:
            print(args.buffer)
        return 1

    completed = raw.splitlines()[0].strip() if raw else args.buffer
    if agent_mode():
        print(
            json.dumps(
                {
                    "cmd": completed,
                    "reason": "",
                    "node": node_name,
                }
            )
        )
    else:
        print(completed)
    return 0


def cmd_summarize(cfg: ClusterConfig, args: argparse.Namespace) -> int:
    ensure_state_dir()
    log_path = pathlib.Path(args.log_file)
    if not log_path.exists():
        print(f"Log file not found: {log_path}", file=sys.stderr)
        return 1

    lines = log_path.read_text(
        encoding="utf-8",
        errors="replace",
    ).splitlines()
    if len(lines) <= args.threshold:
        digest = "\n".join(lines)
        LAST_DIGEST.write_text(digest, encoding="utf-8")
        print(digest)
        return 0

    chunks = chunk_lines(lines, chunk_size=80)
    map_system = (
        "Extract ONLY errors, warnings, and key status lines "
        "in <= 5 short bullet lines."
    )
    map_nodes = (
        list(cfg.tier3)
        if cfg.tier3
        else list(cfg.tier2)
        if cfg.tier2
        else list(cfg.tier1)
    )
    if not map_nodes:
        print(
            f"[crapsh] No cluster nodes are available; "
            f"raw log retained at {log_path}",
            file=sys.stderr,
        )
        return 1

    def summarize_chunk(item: tuple[int, str]) -> str:
        idx, text = item
        node = map_nodes[idx % len(map_nodes)]
        try:
            return call_ollama(
                node,
                f"Log chunk {idx + 1}:\n{text}",
                map_system,
            )
        except Exception:
            tail = "\n".join(text.splitlines()[-10:])
            return f"[chunk {idx + 1} raw tail]\n{tail}"

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=max(1, len(map_nodes))
    ) as pool:
        partials = list(pool.map(summarize_chunk, enumerate(chunks)))

    reduce_system = (
        "Produce a crisp 5-10 line engineering digest of these "
        "build/test log summaries. State pass/fail, top errors "
        "with file:line if present, and nothing else."
    )
    try:
        digest, node_name = generate_with_fallback(
            cfg,
            2,
            "\n\n".join(partials),
            reduce_system,
            json_mode=False,
        )
    except Exception as exc:
        print(f"[crapsh] Summarization failed: {exc}", file=sys.stderr)
        return 1

    header = (
        f"[crapsh firewall: {len(lines)} lines -> digest via "
        f"{node_name} | raw: {log_path}]"
    )
    output = f"{header}\n{digest}"
    LAST_DIGEST.write_text(output, encoding="utf-8")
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


def cmd_plan(cfg: ClusterConfig, args: argparse.Namespace) -> int:
    digest = ""
    if LAST_DIGEST.exists():
        digest = LAST_DIGEST.read_text(
            encoding="utf-8",
            errors="replace",
        )[:1500]
    system = (
        "You are a concise Unix shell planner. Return ONLY JSON: "
        '{"actions": [{"label": "short label", "cmd": "shell command"}]}. '
        "Include 2 to 4 likely next actions."
    )
    history = str(getattr(args, "history", "")).strip() or "(none)"
    output_tail = str(getattr(args, "output_tail", "")).strip() or "(none)"
    prompt = (
        f"cwd: {args.cwd}\n"
        f"last_cmd: {args.last_cmd}\n"
        f"exit_code: {args.exit_code}\n"
        f"git_status: {args.git_status}\n"
        f"history:\n{history}\n"
        f"last_output_tail:\n{output_tail}\n"
        f"last_digest:\n{digest}"
    )
    try:
        raw, node_name = generate_with_fallback(
            cfg,
            1,
            prompt,
            system,
            json_mode=True,
        )
        parsed = parse_json_object(raw)
        actions = clean_plan_actions(parsed.get("actions", []))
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
    return 0


def cmd_tui(cfg: ClusterConfig, args: argparse.Namespace) -> int:
    if agent_mode():
        return cmd_plan(cfg, args)
    if (
        not getattr(args, "force_tui", False)
        and not sys.stdin.isatty()
    ):
        return cmd_plan(cfg, args)

    ns = argparse.Namespace(**vars(args))
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        plan_rc = cmd_plan(cfg, ns)
    try:
        data = json.loads(buffer.getvalue())
    except json.JSONDecodeError as exc:
        print(f"[crapsh] Invalid planner response: {exc}", file=sys.stderr)
        return 1
    if plan_rc != 0:
        reason = str(data.get("reason", "Planning failed"))
        print(f"[crapsh] {reason}", file=sys.stderr)
        return 1

    actions = clean_plan_actions(data.get("actions", []))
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
                timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="crapsh.py")
    sub = parser.add_subparsers(dest="subcmd", required=True)

    p_fix = sub.add_parser("fix")
    p_fix.add_argument("--cmd", required=True)
    p_fix.add_argument("--exit-code", type=int, required=True)
    p_fix.add_argument("--stderr-file", default="")
    p_fix.add_argument("--max-lines", type=int, default=50)

    p_comp = sub.add_parser("complete")
    p_comp.add_argument("--cwd", default=".")
    p_comp.add_argument("--buffer", required=True)

    p_sum = sub.add_parser("summarize")
    p_sum.add_argument("--log-file", required=True)
    p_sum.add_argument("--threshold", type=int, default=100)

    for name in ("plan", "tui"):
        p = sub.add_parser(name)
        p.add_argument("--cwd", default=".")
        p.add_argument("--last-cmd", default="")
        p.add_argument("--exit-code", type=int, default=0)
        p.add_argument("--git-status", default="")
        p.add_argument("--history", default="")
        p.add_argument("--output-tail", default="")
    sub.choices["tui"].add_argument(
        "--force-tui",
        action="store_true",
        help="open the menu even when stdin is not a TTY",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = load_config()
    if args.subcmd == "fix":
        return cmd_fix(cfg, args)
    if args.subcmd == "complete":
        return cmd_complete(cfg, args)
    if args.subcmd == "summarize":
        return cmd_summarize(cfg, args)
    if args.subcmd == "plan":
        return cmd_plan(cfg, args)
    if args.subcmd == "tui":
        return cmd_tui(cfg, args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
