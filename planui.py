#!/usr/bin/env python3
"""Launch a Neovim-backed natural-language shell-script planner."""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import curses
from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class PlanFiles:
    """One temporary Neovim planner session."""

    natural: pathlib.Path
    command: pathlib.Path
    action: pathlib.Path


def create_session(
    state_dir: pathlib.Path,
    initial: Sequence[str],
) -> tuple[pathlib.Path, PlanFiles]:
    """Create owner-only planner buffers and the action marker path."""
    state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    session_dir = pathlib.Path(
        tempfile.mkdtemp(prefix="session-", dir=state_dir)
    )
    session_dir.chmod(0o700)
    natural = session_dir / "natural.txt"
    command = session_dir / "command.zsh"
    action = session_dir / "action"
    lines = list(initial)
    if not lines or not lines[0].lstrip().startswith("#"):
        lines = ["# ", *lines]
    natural.write_text(
        "\n".join(lines) + "\n",
        encoding="utf-8",
    )
    command.write_text(
        "\n".join(
            line if line.lstrip().startswith("#") else ""
            for line in lines
        )
        + "\n",
        encoding="utf-8",
    )
    natural.chmod(0o600)
    command.chmod(0o600)
    return session_dir, PlanFiles(
        natural=natural,
        command=command,
        action=action,
    )


def _nvim_environment(
    files: PlanFiles,
    *,
    cwd: pathlib.Path,
    python: pathlib.Path,
    client: pathlib.Path,
    pipe_seed: bool,
) -> dict[str, str]:
    """Build one fail-closed Neovim planner environment."""
    environment = dict(os.environ)
    environment.update(
        {
            "CRAPSH_PLAN_NATURAL": str(files.natural),
            "CRAPSH_PLAN_COMMAND": str(files.command),
            "CRAPSH_PLAN_ACTION": str(files.action),
            "CRAPSH_PLAN_CWD": str(cwd),
            "CRAPSH_PLAN_PYTHON": str(python),
            "CRAPSH_PLAN_CLIENT": str(client),
            "CRAPSH_PLAN_PIPE_SEED": "1" if pipe_seed else "0",
        }
    )
    return environment


def _run_translated_script(
    command: pathlib.Path,
    *,
    cwd: pathlib.Path,
    shell: pathlib.Path,
) -> int:
    """Run the explicitly approved translated script."""
    result = subprocess.run(
        [str(shell), str(command)],
        cwd=cwd,
        check=False,
    )
    return result.returncode


def _run_autopilot_script(
    command: pathlib.Path,
    *,
    cwd: pathlib.Path,
    shell: pathlib.Path,
) -> int:
    """Launch the translated script through Crapsh's explicit autopilot."""
    plugin = pathlib.Path(__file__).with_name("crapsh.zsh")
    if not plugin.is_file():
        raise RuntimeError(f"crapsh plugin not found: {plugin}")
    result = subprocess.run(
        [
            str(shell),
            "-f",
            "-c",
            'source "$1"; autopilot --script "$2"',
            "crapsh-autopilot",
            str(plugin),
            str(command),
        ],
        cwd=cwd,
        check=False,
    )
    return result.returncode


def _set_terminal_keypad(enabled: bool) -> None:
    """Enter or leave xterm application-cursor mode."""
    try:
        output = sys.stdout.fileno()
    except OSError:
        return
    if not os.isatty(output):
        return
    curses.setupterm(term=os.environ.get("TERM"))
    capability = curses.tigetstr("smkx" if enabled else "rmkx")
    if capability:
        mouse = (
            b"\x1b[?1003l\x1b[?1002l\x1b[?1000h\x1b[?1006h"
            if enabled
            else b"\x1b[?1003l\x1b[?1002l\x1b[?1000l\x1b[?1006l"
        )
        os.write(output, capability + mouse)


def run_editor(
    *,
    cwd: pathlib.Path,
    state_dir: pathlib.Path,
    shell: pathlib.Path,
    initial: Sequence[str],
    pipe_seed: bool = False,
    python: pathlib.Path | None = None,
    client: pathlib.Path | None = None,
    config: pathlib.Path | None = None,
    nvim: pathlib.Path | None = None,
) -> int:
    """Launch the Neovim planner and execute only an approved run."""
    nvim_path = nvim or (
        pathlib.Path(found)
        if (found := shutil.which("nvim"))
        else None
    )
    if nvim_path is None or not nvim_path.is_file():
        raise RuntimeError("Neovim executable not found")
    python_path = python or pathlib.Path(sys.executable)
    client_path = client or pathlib.Path(__file__).with_name("crapsh.py")
    config_path = config or pathlib.Path.home() / ".config/nvim/init.lua"
    script_path = pathlib.Path(__file__).with_name("plan_nvim.lua")
    if not script_path.is_file():
        raise RuntimeError(f"Neovim planner script not found: {script_path}")
    config_args = (
        ["-u", str(config_path)]
        if config_path.is_file()
        else ["-u", "NONE"]
    )

    session_dir, files = create_session(state_dir, initial)
    _set_terminal_keypad(True)
    try:
        environment = _nvim_environment(
            files,
            cwd=cwd,
            python=python_path,
            client=client_path,
            pipe_seed=pipe_seed,
        )
        startup = [
            "set mouse=a",
            "set nomousemoveevent",
            "set ttyfast",
        ]
        result = subprocess.run(
            [
                str(nvim_path),
                *config_args,
                "-c",
                " | ".join(startup),
                "-S",
                str(script_path),
            ],
            cwd=cwd,
            env=environment,
            check=False,
        )
        if result.returncode != 0:
            return result.returncode
        if files.action.is_file():
            action = files.action.read_text(encoding="utf-8").strip()
            if action == "run":
                return _run_translated_script(
                    files.command,
                    cwd=cwd,
                    shell=shell,
                )
            if action == "autopilot":
                return _run_autopilot_script(
                    files.command,
                    cwd=cwd,
                    shell=shell,
                )
        return 0
    finally:
        _set_terminal_keypad(False)
        shutil.rmtree(session_dir)
