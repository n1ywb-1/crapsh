---
name: crapsh-zsh-prompt
description: Develop, debug, and verify the Crapsh Zsh prompt without standalone gauges, cursor resets, or line wrapping. Use when changing crapsh.zsh prompt code, prompt themes, terminal snapshots, nested shell launch/exit behavior, or context-gauge rendering.
---

# Crapsh Zsh Prompt

## Invariants

- The context gauge is appended to the prompt header, never rendered on a
  standalone line.
- The editable `%`/`#` marker starts on the following line.
- Blue-backed Adam1 segments use bold white text on dark blue; unbacked path, gauge, and
  input text use bold cyan or white on the terminal background.
- Theme-provided carriage returns and extra newlines are removed before the
  gauge is appended.
- Repeated `precmd` calls and parent/child shell transitions recover the last
  valid themed prompt when the current prompt is empty.
- The complete gauge remains within the terminal width, including a one-column
  guard for imperfect visible-width estimates.

## Workflow

1. Add or tighten a focused failing test first in `test_crapsh.py` or the live
   PTY snapshot harness.
2. Trace raw state with:
   `zsh tools/render-crapsh-prompt.zsh adam1 2`
3. Change `crapsh.zsh` without relying on expanding arbitrary third-party prompt
   syntax for display-width calculation.
4. Run `sh tools/test-crapsh-prompt.sh`.
5. Inspect live evidence under `reports/crapsh-terminal/` if the PTY gate fails.
   Do not weaken `canonical_snapshot` to hide a standalone or wrapped gauge.

## Files

- `crapsh.zsh`: prompt state and gauge rendering
- `test_crapsh.py`: deterministic prompt-state regressions
- `tests/native/crapsh_terminal.py`: real tmux/Zsh lifecycle gate
- `tests/native/terminal-baselines/`: visual baseline
- `tools/render-crapsh-prompt.zsh`: saved prompt-state debugger
- `tools/test-crapsh-prompt.sh`: saved TDD regression matrix
