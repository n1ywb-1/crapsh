# Crapsh prompt tools

- `render-crapsh-prompt.zsh [theme] [cycles]` traces raw and expanded
  prompt state for every `precmd` hook. It uses an isolated temporary state
  directory and never invokes the inference backend.
- `test-crapsh-prompt.sh` runs focused prompt-state tests and the live
  nested-shell PTY visual regression gate.
