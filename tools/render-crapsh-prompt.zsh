#!/usr/bin/env zsh
emulate -L zsh
setopt err_exit no_unset

typeset theme="${1:-adam1}"
typeset cycles="${2:-2}"
typeset root="${0:A:h:h}"
typeset state_dir
state_dir="$(mktemp -d "${TMPDIR:-/tmp}/crapsh-prompt.XXXXXX")"
trap 'rm -rf -- "$state_dir"' EXIT

zmodload zsh/datetime
autoload -Uz promptinit
promptinit
prompt "$theme"
COLUMNS="${COLUMNS:-80}"
LINES="${LINES:-24}"
CRAPSH_WARM_ON_START=0
CRAPSH_STATE_DIR="$state_dir"
CRAPSH_CONTEXT_GAUGE=1
CRAPSH_CONTEXT_MAX=32768
source "$root/crapsh.zsh"

print -r -- "ctx=256/32768" > "$state_dir/context.cache"
_crapsh_context_refresh() { :; }

for cycle in {1.."$cycles"}; do
  for hook in "${precmd_functions[@]}"; do
    if [[ "$hook" == _crapsh_context_precmd ]]; then
      setopt xtrace
      "$hook"
      unsetopt xtrace
    else
      "$hook"
    fi
    print -r -- "cycle=$cycle hook=$hook"
    print -r -- "PROMPT=${(q)PROMPT}"
    print -r -- "BASE=${(q)_CRAPSH_PROMPT_BASE}"
    print -r -- "RENDERED=${(q)_CRAPSH_PROMPT_RENDERED}"
  done
done

