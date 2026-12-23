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
      suggested="$(printf "%s" "$fix_json" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("cmd",""))')"
      reason="$(printf "%s" "$fix_json" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("reason",""))')"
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
  zle -R "crapsh: completing..."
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

# Reliable key-chord fallbacks for terminals that consume/unbind function keys.
bindkey -M main '^Xg' _crapsh_tui_widget
bindkey -M main '^Xc' _crapsh_complete_widget
bindkey -M emacs '^Xg' _crapsh_tui_widget
bindkey -M emacs '^Xc' _crapsh_complete_widget
