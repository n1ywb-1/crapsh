#!/usr/bin/env sh
set -eu

root="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
cd "$root"

python3 -m unittest \
  test_crapsh.TestCrapshUnit.test_zsh_context_gauge_is_on_first_prompt_line \
  test_crapsh.TestCrapshUnit.test_zsh_context_gauge_uses_two_line_layout \
  test_crapsh.TestCrapshUnit.test_zsh_context_gauge_preserves_adam1_banner_through_precmd \
  test_crapsh.TestCrapshUnit.test_zsh_context_gauge_handles_prompt_without_hash_marker \
  test_crapsh.TestCrapshUnit.test_zsh_context_gauge_never_prints_standalone_gauge \
  test_crapsh.TestCrapshUnit.test_zsh_context_gauge_recovers_cleared_theme_prompt

python3 tests/native/crapsh_terminal.py
