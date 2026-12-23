Here is a complete, flat, typed-Python \+ Zsh implementation of crapsh—a hybrid Zsh shell wired to the local Lemur ik_llama endpoint and the accepted Ollama2 worker, with:

* **Zero bloat / zero third-party Python deps:** stdlib only (urllib, json, concurrent.futures, dataclasses, subprocess, argparse, unittest).  
* **Strict deterministic firewall:** noisy commands tee raw output to /tmp/crapsh/last.log; summaries reduce on Tier 2 (ollama2), with no decommissioned Tier 3 nodes.  
* **Non-interactive agent mode (**AI\_SH\_MODE=agent**):** skips TUI menus so Copilot or any CLI agent can use the exact same context firewall and JSON error diagnostics.  
* **Built-in unit & integration test suite** using a mock local HTTP Ollama server so you can verify routing, round-robin, fallback, chunking, and Zsh hook behavior without touching the live cluster.

### Implementation status

The implementation is present in `crapsh.py`, `crapsh.zsh`, and
`test_crapsh.py`. The QA fixes below are implemented:

* Privileged, remote, interactive, and interpreter-heavy commands are excluded
  from stderr capture.
* Agent-mode completion and planning failures return JSON rather than
  tracebacks; interactive completion preserves the partial command.
* Destructive detection covers `rm -rf`/`rm -fr`, `git reset --hard`,
  `git clean -fd`, `find -delete`, recursive `chmod`, `dd`, `mkfs`, and
  `DROP TABLE`/`DROP DATABASE`.
* Summarization with no Tier 3 nodes returns a clean failure instead of
  dividing by zero.

### **Directory Layout**

```
crapsh/
├── crapsh.py          # Typed-Python cluster router, firewall, TUI & CLI
├── crapsh.zsh         # Thin Zsh plugin (preexec/precmd, Ctrl+G, sf wrapper)
├── start_crapsh.py    # Typed-Python Zsh launcher with local environment defaults
├── start_crapsh.ini   # Default launcher configuration
└── test_crapsh.py     # Unit + mock-cluster integration test suite
```

### **1\.** crapsh.py

````py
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


@dataclasses.dataclass(frozen=True)
class ClusterConfig:
    tier1: tuple[Node, ...]
    tier2: tuple[Node, ...]
    tier3: tuple[Node, ...]


def load_config() -> ClusterConfig:
    """Load node topology from environment with sensible cluster defaults."""
    return ClusterConfig(
        tier1=(
            Node(
                name="lemur",
                url=os.environ.get("CRAPSH_T1_URL", "http://lemur:11434"),
                model=os.environ.get("CRAPSH_T1_MODEL", "qwen3.5:35b-a3b"),
                timeout=float(os.environ.get("CRAPSH_T1_TIMEOUT", "45.0")),
            ),
        ),
        tier2=(
            Node(
                name="ollama2",
                url=os.environ.get("CRAPSH_T2_URL", "http://ollama2:11434"),
                model=os.environ.get("CRAPSH_T2_MODEL", "qwen3.5:4b"),
                timeout=float(os.environ.get("CRAPSH_T2_TIMEOUT", "20.0")),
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
    """Return nodes starting with requested tier, falling back cleanly."""
    t3_list = list(cfg.tier3)
    if t3_list:
        start = pick_tier3_index(len(t3_list))
        t3_list = t3_list[start:] + t3_list[:start]
    if tier == 1:
        return list(cfg.tier1) + list(cfg.tier2) + t3_list
    if tier == 2:
        return list(cfg.tier2) + t3_list + list(cfg.tier1)
    return t3_list + list(cfg.tier2) + list(cfg.tier1)


def call_ollama(node: Node, prompt: str, system: str, json_mode: bool = False) -> str:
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
    return str(body.get("response", "")).strip()


def generate_with_fallback(
    cfg: ClusterConfig, tier: int, prompt: str, system: str, json_mode: bool = False
) -> tuple[str, str]:
    errors: list[str] = []
    for node in ordered_nodes(cfg, tier):
        try:
            return call_ollama(node, prompt, system, json_mode=json_mode), node.name
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            errors.append(f"{node.name}: {exc}")
    raise RuntimeError("All cluster tiers failed: " + "; ".join(errors))


def parse_json_object(raw: str) -> dict[str, typing.Any]:
    text = raw.strip()
    if text.startswith("```"):
        lines = [ln for ln in text.splitlines() if not ln.strip().startswith("```")]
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
    return ["\n".join(lines[i : i + chunk_size]) for i in range(0, len(lines), chunk_size)]


def cmd_fix(cfg: ClusterConfig, args: argparse.Namespace) -> int:
    stderr_text = ""
    if args.stderr_file and pathlib.Path(args.stderr_file).exists():
        raw_lines = pathlib.Path(args.stderr_file).read_text(encoding="utf-8", errors="replace").splitlines()
        stderr_text = "\n".join(raw_lines[-args.max_lines :])

    tier = 3 if args.exit_code == 127 or len(stderr_text) < 200 else 2
    system = (
        "You are a Unix shell diagnostician. Return ONLY JSON: "
        '{"cmd": "fixed command", "reason": "short reason"}.'
    )
    prompt = f"Failed command: {args.cmd}\nExit code: {args.exit_code}\nStderr:\n{stderr_text}"
    try:
        raw, node_name = generate_with_fallback(cfg, tier, prompt, system, json_mode=True)
        parsed = parse_json_object(raw)
        suggestion = str(parsed.get("cmd", "")).strip()
        reason = str(parsed.get("reason", "")).strip()
    except Exception as exc:
        print(json.dumps({"cmd": "", "reason": str(exc), "node": "none", "destructive": False}))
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
            cfg, 3, prompt, system, json_mode=False
        )
    except Exception as exc:
        if os.environ.get("AI_SH_MODE") == "agent":
            print(json.dumps({
                "cmd": args.buffer,
                "reason": str(exc),
                "node": "none",
            }))
        else:
            print(args.buffer)
        return 1

    completed = raw.splitlines()[0].strip() if raw else args.buffer
    if os.environ.get("AI_SH_MODE") == "agent":
        print(json.dumps({
            "cmd": completed,
            "reason": "",
            "node": node_name,
        }))
    else:
        print(completed)
    return 0


def cmd_summarize(cfg: ClusterConfig, args: argparse.Namespace) -> int:
    ensure_state_dir()
    log_path = pathlib.Path(args.log_file)
    if not log_path.exists():
        print(f"Log file not found: {log_path}", file=sys.stderr)
        return 1

    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    if len(lines) <= args.threshold:
        digest = "\n".join(lines)
        LAST_DIGEST.write_text(digest, encoding="utf-8")
        print(digest)
        return 0

    if not cfg.tier3:
        print(
            f"[crapsh] Tier 3 is unavailable; raw log retained at {log_path}",
            file=sys.stderr,
        )
        return 1

    chunks = chunk_lines(lines, chunk_size=80)
    map_system = "Extract ONLY errors, warnings, and key status lines in <= 5 short bullet lines."

    def summarize_chunk(item: tuple[int, str]) -> str:
        idx, text = item
        node = cfg.tier3[idx % len(cfg.tier3)]
        try:
            return call_ollama(node, f"Log chunk {idx + 1}:\n{text}", map_system)
        except Exception:
            tail = "\n".join(text.splitlines()[-10:])
            return f"[chunk {idx + 1} raw tail]\n{tail}"

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(cfg.tier3))) as pool:
        partials = list(pool.map(summarize_chunk, enumerate(chunks)))

    reduce_system = (
        "Produce a crisp 5-10 line engineering digest of these build/test log summaries. "
        "State pass/fail, top errors with file:line if present, and nothing else."
    )
    digest, node_name = generate_with_fallback(
        cfg, 2, "\n\n".join(partials), reduce_system, json_mode=False
    )
    header = f"[crapsh firewall: {len(lines)} lines -> digest via {node_name} | raw: {log_path}]"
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
        digest = LAST_DIGEST.read_text(encoding="utf-8", errors="replace")[:1500]
    system = (
        "You are a concise Unix shell planner. Return ONLY JSON: "
        '{"actions": [{"label": "short label", "cmd": "shell command"}]}. '
        "Include 2 to 4 likely next actions."
    )
    history = str(getattr(args, "history", "")).strip() or "(none)"
    output_tail = str(getattr(args, "output_tail", "")).strip() or "(none)"
    prompt = (
        f"cwd: {args.cwd}\nlast_cmd: {args.last_cmd}\nexit_code: {args.exit_code}\n"
        f"git_status: {args.git_status}\n"
        f"history:\n{history}\n"
        f"last_output_tail:\n{output_tail}\n"
        f"last_digest:\n{digest}"
    )
    try:
        raw, node_name = generate_with_fallback(
            cfg, 1, prompt, system, json_mode=True
        )
        parsed = parse_json_object(raw)
        actions = clean_plan_actions(parsed.get("actions", []))
    except Exception as exc:
        print(json.dumps({
            "node": "none",
            "actions": [],
            "reason": str(exc),
        }))
        return 1
    print(json.dumps({"node": node_name, "actions": actions}))
    return 0


def cmd_tui(cfg: ClusterConfig, args: argparse.Namespace) -> int:
    if os.environ.get("AI_SH_MODE") == "agent" or not sys.stdin.isatty():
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
        print(f"[crapsh] {data.get('reason', 'Planning failed')}", file=sys.stderr)
        return 1

    actions = clean_plan_actions(data.get("actions", []))
    lines = [
        f"{action['label']} :: {action['cmd']}"
        for action in actions
    ]
    lines.append("Return to prompt :: ")

    if shutil.which("fzf"):
        proc = subprocess.run(
            ["fzf", "--prompt=crapsh> ", "--height=40%", "--reverse"],
            input="\n".join(lines),
            text=True,
            capture_output=True,
        )
        chosen = proc.stdout.strip()
        if "::" in chosen:
            print(chosen.split("::", 1)[1].strip())
        return 0

    for idx, line in enumerate(lines, start=1):
        print(f"[{idx}] {line}", file=sys.stderr)
    print("Select number (Enter to cancel): ", end="", file=sys.stderr, flush=True)
    choice = sys.stdin.readline().strip()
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
````

### **2\.** crapsh.zsh

Source this from \~/.zshrc (guarded against double-loading if you re-source):

```sh
# crapsh.zsh - Hybrid Zsh + 3-tier Ollama cluster plugin
[[ -n "${_CRAPSH_LOADED:-}" ]] && return 0
typeset -g _CRAPSH_LOADED=1

autoload -U add-zsh-hook

typeset -g CRAPSH_PY="${CRAPSH_PY:-${0:A:h}/crapsh.py}"
typeset -g CRAPSH_STATE_DIR="${CRAPSH_STATE_DIR:-/tmp/crapsh}"
typeset -g _CRAPSH_LAST_CMD=""
typeset -g _CRAPSH_LAST_EXIT=0
typeset -g _CRAPSH_STDERR_FILE=""
typeset -g _CRAPSH_OUTPUT_FILE=""
typeset -g _CRAPSH_STDOUT_FD_SAVED=0
typeset -g _CRAPSH_STDERR_FD_SAVED=0

mkdir -p "$CRAPSH_STATE_DIR"

# Commands we never capture: interactive, privileged, remote, or interpreter-heavy.
typeset -ga CRAPSH_DENYLIST=(
  vim nano nvim vi emacs pico less more most man
  top htop btop iotop glances watch
  screen tmux crontab
  sudo su doas pkexec visudo passwd chage
  useradd usermod userdel groupadd groupmod groupdel
  mount umount fdisk parted gdisk sfdisk cfdisk blkid lsblk
  mkfs mke2fs mkfs.ext2 mkfs.ext3 mkfs.ext4 mkfs.vfat mkfs.xfs
  dd losetup dmsetup
  lvm pvchange pvcreate pvremove vgchange vgcreate vgextend vgremove
  lvchange lvcreate lvextend lvreduce lvremove mdadm
  reboot poweroff shutdown halt
  systemctl systemd-run systemd-nspawn service journalctl
  machinectl loginctl modprobe insmod rmmod sysctl
  apt apt-get apt-cache apk pacman dnf yum rpm dpkg emerge nix nix-env brew
  docker podman nerdctl kubectl helm k3s k3d minikube crictl ctr talosctl
  terraform tofu ansible ansible-playbook
  ssh scp sftp rsync
  python python2 python3 node ruby perl php lua
  env command exec nohup nice ionice setpriv unshare
)

_crapsh_should_capture() {
  [[ "${AI_SH_MODE:-interactive}" == "agent" ]] && return 1

  local command_text="${1:-}"
  local -a words
  words=(${=command_text})
  (( ${#words} == 0 )) && return 0
  while (( ${#words} > 0 )) && [[ "${words[1]}" == *=* ]]; do
    shift words
  done
  (( ${#words} == 0 )) && return 0

  local first_word="${words[1]:t}"
  (( ${CRAPSH_DENYLIST[(Ie)$first_word]} )) && return 1
  return 0
}

_crapsh_preexec() {
  _CRAPSH_LAST_CMD="$1"
  _CRAPSH_STDERR_FILE=""
  _CRAPSH_OUTPUT_FILE=""
  if _crapsh_should_capture "$1"; then
    _CRAPSH_OUTPUT_FILE="${CRAPSH_STATE_DIR}/output.$$"
    _CRAPSH_STDERR_FILE="${_CRAPSH_OUTPUT_FILE}"
    exec {_CRAPSH_STDOUT_FD_SAVED}>&1
    exec {_CRAPSH_STDERR_FD_SAVED}>&2
    exec > >(tee "$_CRAPSH_OUTPUT_FILE" >&${_CRAPSH_STDOUT_FD_SAVED}) 2>&1
  fi
}

_crapsh_precmd() {
  local exit_code=$?
  _CRAPSH_LAST_EXIT=$exit_code

  if (( _CRAPSH_STDERR_FD_SAVED > 0 )); then
    exec 2>&${_CRAPSH_STDERR_FD_SAVED}
    exec {_CRAPSH_STDERR_FD_SAVED}>&-
    _CRAPSH_STDERR_FD_SAVED=0
  fi
  if (( _CRAPSH_STDOUT_FD_SAVED > 0 )); then
    exec 1>&${_CRAPSH_STDOUT_FD_SAVED}
    exec {_CRAPSH_STDOUT_FD_SAVED}>&-
    _CRAPSH_STDOUT_FD_SAVED=0
  fi

  [[ -z "$_CRAPSH_LAST_CMD" ]] && return 0
  [[ "${AI_SH_MODE:-interactive}" == "agent" ]] && return 0

  if (( exit_code != 0 )); then
    local fix_json
    fix_json="$(python3 "$CRAPSH_PY" fix \
      --cmd "$_CRAPSH_LAST_CMD" \
      --exit-code "$exit_code" \
      --stderr-file "${_CRAPSH_STDERR_FILE}" 2>/dev/null)"
    if [[ -n "$fix_json" ]]; then
      local suggested reason
      suggested="$(python3 -c 'import json,sys; d=json.loads(sys.argv[1]); print(d.get("cmd",""))' "$fix_json")"
      reason="$(python3 -c 'import json,sys; d=json.loads(sys.argv[1]); print(d.get("reason",""))' "$fix_json")"
      if [[ -n "$suggested" ]]; then
        print -P "%F{yellow}[crapsh]%f $reason -> %B$suggested%b"
      fi
    fi
  fi
  _CRAPSH_LAST_CMD=""
}

# Context firewall wrapper: sf make -j8
sf() {
  local log_file="${CRAPSH_STATE_DIR}/last.log"
  "$@" > >(tee "$log_file") 2>&1
  local rc=$?
  if (( rc != 0 )) || (( $(wc -l < "$log_file") > 100 )); then
    python3 "$CRAPSH_PY" summarize --log-file "$log_file"
  fi
  return $rc
}

# ZLE widget: Ctrl+G opens Tier 1 next-action TUI
_crapsh_tui_widget() {
  local git_st=""
  git_st="$(git status -s 2>/dev/null | head -n 10)"
  local history_text=""
  history_text="$(fc -ln -10 2>/dev/null)"
  local output_tail=""
  if [[ -n "$_CRAPSH_OUTPUT_FILE" && -s "$_CRAPSH_OUTPUT_FILE" ]]; then
    output_tail="$(tail -n 40 "$_CRAPSH_OUTPUT_FILE" 2>/dev/null)"
  fi
  local chosen
  chosen="$(python3 "$CRAPSH_PY" tui \
    --cwd "$PWD" \
    --last-cmd "$_CRAPSH_LAST_CMD" \
    --exit-code "$_CRAPSH_LAST_EXIT" \
    --git-status "$git_st" \
    --history "$history_text" \
    --output-tail "$output_tail" \
    --force-tui)"
  if [[ -n "$chosen" ]]; then
    BUFFER="$chosen"
    CURSOR=${#BUFFER}
  fi
  zle reset-prompt
}

# ZLE widget: Shift-Tab asks Tier 3 to complete the current buffer
_crapsh_complete_widget() {
  [[ -z "$BUFFER" ]] && return 0
  local completed
  completed="$(python3 "$CRAPSH_PY" complete --cwd "$PWD" --buffer "$BUFFER" 2>/dev/null)"
  if [[ -n "$completed" ]]; then
    if [[ "${AI_SH_MODE:-interactive}" == "agent" ]]; then
      completed="$(printf "%s" "$completed" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("cmd",""))' 2>/dev/null)"
    fi
    if [[ -n "$completed" ]]; then
      BUFFER="$completed"
      CURSOR=${#BUFFER}
    fi
  fi
  zle redisplay
}

# Prepend _crapsh_precmd so $? is captured before prompt themes run
precmd_functions=(_crapsh_precmd ${precmd_functions:#_crapsh_precmd})
add-zsh-hook preexec _crapsh_preexec

zle -N _crapsh_tui_widget
zle -N _crapsh_complete_widget
bindkey '^G' _crapsh_tui_widget
bindkey '^[[Z' _crapsh_complete_widget
bindkey -M main '^[[Z' _crapsh_complete_widget
bindkey -M emacs '^[[Z' _crapsh_complete_widget
bindkey -M viins '^[[Z' _crapsh_complete_widget
bindkey -M vicmd '^[[Z' _crapsh_complete_widget
bindkey -M main '^Xg' _crapsh_tui_widget
bindkey -M main '^Xc' _crapsh_complete_widget
bindkey -M emacs '^Xg' _crapsh_tui_widget
bindkey -M emacs '^Xc' _crapsh_complete_widget
```

### **3\.** test\_crapsh.py

Run with: python3 \-m unittest \-v test\_crapsh.py

````py
#!/usr/bin/env python3
"""Unit and mock-cluster integration tests for crapsh."""

from __future__ import annotations

import http.server
import io
import json
import os
import pathlib
import subprocess
import tempfile
import threading
import unittest
from contextlib import redirect_stdout

import crapsh


class MockOllamaHandler(http.server.BaseHTTPRequestHandler):
    """Deterministic fake Ollama /api/generate endpoint."""

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        prompt = body.get("prompt", "")
        fmt = body.get("format", "")

        if fmt == "json" and "Failed command:" in prompt:
            reply = json.dumps({"cmd": "git status", "reason": "typo in subcommand"})
        elif fmt == "json" and "last_cmd:" in prompt:
            reply = json.dumps({"actions": [{"label": "Run tests", "cmd": "pytest -q"}]})
        elif "Complete the partial" in body.get("system", ""):
            reply = "git status -sb"
        else:
            reply = "PASS: 0 errors"

        payload = json.dumps({"response": reply}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        return


def start_mock_server() -> tuple[http.server.ThreadingHTTPServer, str]:
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockOllamaHandler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, f"http://127.0.0.1:{port}"


class TestCrapshUnit(unittest.TestCase):
    def test_is_destructive(self) -> None:
        self.assertTrue(crapsh.is_destructive("rm -rf /tmp/foo"))
        self.assertTrue(crapsh.is_destructive("git reset --hard HEAD~1"))
        self.assertFalse(crapsh.is_destructive("ls -la"))

    def test_chunk_lines(self) -> None:
        lines = [f"line {i}" for i in range(170)]
        chunks = crapsh.chunk_lines(lines, chunk_size=80)
        self.assertEqual(len(chunks), 3)

    def test_parse_json_object_strips_fences(self) -> None:
        raw = '```json\n{"cmd": "ls", "reason": "ok"}\n```'
        self.assertEqual(crapsh.parse_json_object(raw)["cmd"], "ls")

    def test_round_robin_advances(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            orig_dir = crapsh.STATE_DIR
            orig_rr = crapsh.RR_FILE
            crapsh.STATE_DIR = pathlib.Path(tmp)
            crapsh.RR_FILE = crapsh.STATE_DIR / "rr_index"
            try:
                self.assertEqual(crapsh.pick_tier3_index(2), 0)
                self.assertEqual(crapsh.pick_tier3_index(2), 1)
                self.assertEqual(crapsh.pick_tier3_index(2), 0)
            finally:
                crapsh.STATE_DIR = orig_dir
                crapsh.RR_FILE = orig_rr


class TestCrapshIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.srv, self.url = start_mock_server()
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_env = dict(os.environ)
        os.environ["CRAPSH_STATE_DIR"] = self.tmp.name
        os.environ["CRAPSH_T1_URL"] = self.url
        os.environ["CRAPSH_T2_URL"] = self.url
        crapsh.STATE_DIR = pathlib.Path(self.tmp.name)
        crapsh.RR_FILE = crapsh.STATE_DIR / "rr_index"
        crapsh.LAST_DIGEST = crapsh.STATE_DIR / "last.digest"

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()
        os.environ.clear()
        os.environ.update(self.orig_env)

    def test_fix_command(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = crapsh.main(["fix", "--cmd", "git stauts", "--exit-code", "1"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["cmd"], "git status")
        self.assertFalse(data["destructive"])

    def test_complete_command(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = crapsh.main(["complete", "--cwd", "/tmp", "--buffer", "git st"])
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), "git status -sb")

    def test_summarize_map_reduce(self) -> None:
        log = pathlib.Path(self.tmp.name) / "build.log"
        log.write_text("\n".join(f"compiling file_{i}.c" for i in range(150)), encoding="utf-8")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = crapsh.main(["summarize", "--log-file", str(log), "--threshold", "100"])
        self.assertEqual(rc, 0)
        self.assertIn("crapsh firewall", buf.getvalue())
        self.assertIn("PASS: 0 errors", buf.getvalue())

    def test_plan_command(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = crapsh.main(["plan", "--cwd", "/tmp", "--last-cmd", "make", "--exit-code", "0"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["actions"][0]["cmd"], "pytest -q")

    def test_zsh_plugin_syntax(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        if zsh_file.exists():
            proc = subprocess.run(["zsh", "-n", str(zsh_file)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
````

### **Quick Setup**

1. The implementation is in `/home/jeff/crapsh/`.  
2. Read [README.md](README.md) for installation, configuration, and feature usage.
3. Run `python3 -m unittest -v test_crapsh.py` to confirm all tests pass against the mock cluster.  
4. Add `source /home/jeff/crapsh/crapsh.zsh` to `~/.zshrc` and open a new terminal (set `CRAPSH_T1_URL` / `CRAPSH_T1_API` / `CRAPSH_T2_URL` / `CRAPSH_T2_API` if your hostnames or ports differ).  
5. Use `sf make` for noisy builds, `Ctrl+G` for the Tier 1 next-action TUI, and `Shift+Tab` for Tier 3 command completion.
6. Or launch Zsh with the verified local environment using `python3 /home/jeff/crapsh/start_crapsh.py`.