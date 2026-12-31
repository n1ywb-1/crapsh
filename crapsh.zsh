# crapsh.zsh - Local Lemur Zsh plugin
[[ -n "${_CRAPSH_LOADED:-}" ]] && return 0
typeset -g _CRAPSH_LOADED=1

autoload -U add-zsh-hook

typeset -g CRAPSH_PY="${CRAPSH_PY:-${0:A:h}/crapsh.py}"
typeset -g CRAPSH_STATE_DIR="${CRAPSH_STATE_DIR:-/tmp/crapsh}"
typeset -g CRAPSH_TUI_KEY="${CRAPSH_TUI_KEY:-^G}"
typeset -g CRAPSH_COMPLETE_KEY="${CRAPSH_COMPLETE_KEY:-^[[Z}"
typeset -g CRAPSH_TUI_CHORD="${CRAPSH_TUI_CHORD:-^Xg}"
typeset -g CRAPSH_COMPLETE_CHORD="${CRAPSH_COMPLETE_CHORD:-^Xc}"
typeset -g CRAPSH_PLAN_AFTER_COMMAND="${CRAPSH_PLAN_AFTER_COMMAND:-0}"
typeset -g CRAPSH_SF_AFTER_COMMAND="${CRAPSH_SF_AFTER_COMMAND:-0}"
typeset -g CRAPSH_IDLE_PLAN="${CRAPSH_IDLE_PLAN:-0}"
typeset -g CRAPSH_IDLE_TIMEOUT="${CRAPSH_IDLE_TIMEOUT:-120}"
typeset -g CRAPSH_CONTEXT_GAUGE="${CRAPSH_CONTEXT_GAUGE:-1}"
typeset -g CRAPSH_CONTEXT_TIMEOUT="${CRAPSH_CONTEXT_TIMEOUT:-0.3}"
typeset -g CRAPSH_CONTEXT_MAX="${CRAPSH_CONTEXT_MAX:-32768}"
typeset -g CRAPSH_WARM_ON_START="${CRAPSH_WARM_ON_START:-1}"
typeset -g CRAPSH_WARM_TIMEOUT="${CRAPSH_WARM_TIMEOUT:-30}"
typeset -gx CRAPSH_MEMORY="${CRAPSH_MEMORY:-1}"
typeset -gx CRAPSH_MEMORY_DB="${CRAPSH_MEMORY_DB:-${HOME}/.local/state/crapsh/memory.sqlite3}"
typeset -gx CRAPSH_MEMORY_SESSION_ID="${CRAPSH_MEMORY_SESSION_ID:-$$-$EPOCHSECONDS}"
typeset -gx CRAPSH_MEMORY_MAX_RESULTS="${CRAPSH_MEMORY_MAX_RESULTS:-3}"
typeset -gx CRAPSH_MEMORY_MAX_CHARS="${CRAPSH_MEMORY_MAX_CHARS:-2000}"
typeset -g CRAPSH_AUTOPILOT_DELAY="${CRAPSH_AUTOPILOT_DELAY:-5}"
typeset -g CRAPSH_AUTOPILOT_MAX_STEPS="${CRAPSH_AUTOPILOT_MAX_STEPS:-50}"
typeset -g CRAPSH_AUTOPILOT_TIMEOUT="${CRAPSH_AUTOPILOT_TIMEOUT:-3600}"
typeset -g CRAPSH_AUTOPILOT_MAX_FAILURES="${CRAPSH_AUTOPILOT_MAX_FAILURES:-3}"
typeset -g CRAPSH_AUTOPILOT_RISK_THRESHOLD="${CRAPSH_AUTOPILOT_RISK_THRESHOLD:-0.75}"
typeset -gx CRAPSH_AUTOPILOT_REASONING_STREAM="${CRAPSH_AUTOPILOT_REASONING_STREAM:-1}"
typeset -gx CRAPSH_AUTOPILOT_REASONING="${CRAPSH_AUTOPILOT_REASONING:-1}"
typeset -gx CRAPSH_AUTOPILOT_MAX_TOKENS="${CRAPSH_AUTOPILOT_MAX_TOKENS:-1024}"
typeset -gx CRAPSH_AUTOPILOT_REASONING_STREAM="${CRAPSH_AUTOPILOT_REASONING_STREAM:-1}"
typeset -g CRAPSH_AUTOPILOT_BACKUP="${CRAPSH_AUTOPILOT_BACKUP:-1}"
typeset -g CRAPSH_AUTOPILOT_BACKUP_DIR="${CRAPSH_AUTOPILOT_BACKUP_DIR:-${HOME}/.local/state/crapsh/autopilot-backups}"
typeset -g CRAPSH_AUTOPILOT_ALLOWLIST="${CRAPSH_AUTOPILOT_ALLOWLIST:-${HOME}/.local/state/crapsh/autopilot.allow.json}"
typeset -g CRAPSH_AUTOPILOT_KEY="${CRAPSH_AUTOPILOT_KEY:-^Xa}"
typeset -g _CRAPSH_WARM_STARTED=0
typeset -g _CRAPSH_IDLE_PLANNED=0
typeset -g _CRAPSH_LAST_CMD=""
typeset -g _CRAPSH_LAST_EXIT=0
typeset -g _CRAPSH_PREVIOUS_CMD=""
typeset -g _CRAPSH_PREVIOUS_EXIT=0
typeset -g _CRAPSH_PREVIOUS_OUTPUT_FILE=""
typeset -g _CRAPSH_LAST_FIX_CMD=""
typeset -g _CRAPSH_LAST_FIX_REASON=""
typeset -g _CRAPSH_STDERR_FILE=""
typeset -g _CRAPSH_OUTPUT_FILE=""
typeset -g _CRAPSH_STDOUT_FD_SAVED=0
typeset -g _CRAPSH_STDERR_FD_SAVED=0
typeset -g _CRAPSH_SPINNER_PID=""

mkdir -p "$CRAPSH_STATE_DIR"

# Commands we never capture: interactive, privileged, remote, or interpreter-heavy.
typeset -ga CRAPSH_DENYLIST=(
  vim nano nvim vi emacs pico less more most man
  plan ask gen maybe risk triage model qa change-review autopilot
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
  local command_text="${1:-}"
  local -a words
  words=(${=command_text})
  (( ${#words} == 0 )) && return 1

  while (( ${#words} > 0 )) && [[ "${words[1]}" == *=* ]]; do
    shift words
  done
  (( ${#words} == 0 )) && return 0

  local first_word="${words[1]:t}"
  (( ${CRAPSH_DENYLIST[(Ie)$first_word]} )) && return 1
  return 0
}

_crapsh_preexec() {
  local command_text="${1:-}"
  [[ -n "${command_text//[[:space:]]/}" ]] || return 0
  _crapsh_should_capture "$command_text" || return 0
  _CRAPSH_LAST_CMD="$1"
  if [[ -t 0 && -t 1 && -t 2 ]]; then
    _CRAPSH_OUTPUT_FILE=""
    _CRAPSH_STDERR_FILE=""
    return 0
  fi
  _CRAPSH_STDERR_FILE=""
  _CRAPSH_OUTPUT_FILE=""
  _crapsh_idle_cancel
  _CRAPSH_OUTPUT_FILE="${CRAPSH_STATE_DIR}/output.$$"
  _CRAPSH_STDERR_FILE="${_CRAPSH_OUTPUT_FILE}"
  exec {_CRAPSH_STDOUT_FD_SAVED}>&1
  exec {_CRAPSH_STDERR_FD_SAVED}>&2
  exec > >(tee "$_CRAPSH_OUTPUT_FILE" >&${_CRAPSH_STDOUT_FD_SAVED}) 2>&1
}

_crapsh_sf_after_command() {
  local exit_code="${1:-0}"
  case "${CRAPSH_SF_AFTER_COMMAND:-0}" in
    1|true|yes|on) ;;
    *) return 0 ;;
  esac
  [[ -n "$_CRAPSH_OUTPUT_FILE" && -s "$_CRAPSH_OUTPUT_FILE" ]] || return 0

  local line_count
  line_count="$(wc -l < "$_CRAPSH_OUTPUT_FILE" 2>/dev/null)"
  if (( exit_code != 0 )) || (( line_count > 100 )); then
    _crapsh_spinner_start "crapsh: summarizing..."
    local git_st=""
    git_st="$(git status -s 2>/dev/null | head -n 10)"
    local history_text=""
    history_text="$(fc -ln -10 2>/dev/null)"
    local output_tail=""
    if [[ -n "$_CRAPSH_OUTPUT_FILE" && -s "$_CRAPSH_OUTPUT_FILE" ]]; then
      output_tail="$(tail -n 40 "$_CRAPSH_OUTPUT_FILE" 2>/dev/null)"
    fi
    python3 "$CRAPSH_PY" summarize \
      --log-file "$_CRAPSH_OUTPUT_FILE" \
      --threshold 100 \
      --exit-code "$exit_code" \
      --cmd "$_CRAPSH_LAST_CMD" \
      --cwd "$PWD" \
      --git-status "$git_st" \
      --history "$history_text" \
      --output-tail "$output_tail"
    _crapsh_spinner_stop
  fi
}

_crapsh_plan_after_command() {
  case "${CRAPSH_PLAN_AFTER_COMMAND:-0}" in
    1|true|yes|on) ;;
    *) return 0 ;;
  esac
  [[ -z "$_CRAPSH_LAST_CMD" ]] && return 0

  local git_st=""
  git_st="$(git status -s 2>/dev/null | head -n 10)"
  local history_text=""
  history_text="$(fc -ln -10 2>/dev/null)"
  local output_tail=""
  if [[ -n "$_CRAPSH_PREVIOUS_OUTPUT_FILE" && -s "$_CRAPSH_PREVIOUS_OUTPUT_FILE" ]]; then
    output_tail="$(tail -n 40 "$_CRAPSH_PREVIOUS_OUTPUT_FILE" 2>/dev/null)"
  fi

  _crapsh_spinner_start "crapsh: planning..."
  local plan_json
  plan_json="$(python3 "$CRAPSH_PY" plan \
    --cwd "$PWD" \
    --last-cmd "$_CRAPSH_PREVIOUS_CMD" \
    --exit-code "$_CRAPSH_PREVIOUS_EXIT" \
    --git-status "$git_st" \
    --history "$history_text" \
    --output-tail "$output_tail" 2>/dev/null)"
  _crapsh_spinner_stop

  [[ -n "$plan_json" ]] || return 0
  if [[ -t 0 && -t 1 ]]; then
    _crapsh_choose_plan_action "$plan_json"
    if [[ -n "${REPLY:-}" ]]; then
      print -z "$REPLY"
    fi
  else
    print -P "%F{cyan}[crapsh plan]%f"
    printf "%s" "$plan_json" | python3 -c 'import json,sys; d=json.load(sys.stdin); [print("%d. %s :: %s" % (i, a.get("label", "action"), a.get("cmd", ""))) for i,a in enumerate(d.get("actions",[]),1)]'
  fi
}

_crapsh_idle_cancel() {
  _CRAPSH_IDLE_PLANNED=0
  case "${CRAPSH_IDLE_PLAN:-0}" in
    1|true|yes|on) TMOUT=0 ;;
    *) TMOUT=0 ;;
  esac
}

_crapsh_idle_arm() {
  _CRAPSH_IDLE_PLANNED=0
  case "${CRAPSH_IDLE_PLAN:-0}" in
    1|true|yes|on)
      TMOUT=$CRAPSH_IDLE_TIMEOUT
      ;;
    *) TMOUT=0 ;;
  esac
}

_crapsh_idle_plan() {
  case "${CRAPSH_IDLE_PLAN:-0}" in
    1|true|yes|on) ;;
    *) TMOUT=0; return 0 ;;
  esac
  [[ -n "${BUFFER:-}" ]] && return 0
  [[ -n "$_CRAPSH_SPINNER_PID" ]] && return 0
  (( _CRAPSH_IDLE_PLANNED == 0 )) || return 0
  _CRAPSH_IDLE_PLANNED=1
  _crapsh_plan_after_command
  TMOUT=$CRAPSH_IDLE_TIMEOUT
}

TRAPALRM() {
  _crapsh_idle_plan
}

zle-line-init() {
  emulate -L zsh
  (( ${+terminfo[smkx]} )) && printf '%s' "${terminfo[smkx]}"
  _crapsh_idle_cancel
}

zle-line-finish() {
  emulate -L zsh
  (( ${+terminfo[rmkx]} )) && printf '%s' "${terminfo[rmkx]}"
}

_crapsh_normalize_pipe_aliases() {
  local text="${1:-}"
  local output=""
  local quote=""
  local escaped=0
  local index
  for (( index = 1; index <= ${#text}; index++ )); do
    local char="${text[index]}"
    local next="${text[index+1]}"

    if (( escaped )); then
      output+="${char}"
      escaped=0
      continue
    fi
    if [[ "$char" == "\\" && "$quote" != "'" ]]; then
      output+="\\"
      escaped=1
      continue
    fi
    if [[ "$quote" == "'" ]]; then
      output+="${char}"
      [[ "$char" == "'" ]] && quote=""
      continue
    fi
    if [[ "$quote" == '"' ]]; then
      output+="${char}"
      [[ "$char" == '"' ]] && quote=""
      continue
    fi
    if [[ "$char" == "'" || "$char" == '"' ]]; then
      quote="$char"
      output+="${char}"
      continue
    fi
    if [[ "$char" == "|" ]]; then
      if [[ "$next" == "a" && "${text[index+2]}" == "s" && "${text[index+3]}" == "k" ]]; then
        local following="${text[index+4]}"
        if [[ -z "$following" || "$following" =~ '[[:space:]#;|&]' ]]; then
          output+="| ask"
          (( index += 3 ))
          continue
        fi
      elif [[ "$next" == "g" && "${text[index+2]}" == "e" && "${text[index+3]}" == "n" ]]; then
        local following="${text[index+4]}"
        if [[ -z "$following" || "$following" =~ '[[:space:]#;|&]' ]]; then
          output+="| gen"
          (( index += 3 ))
          continue
        fi
      elif [[ "$next" == "m" && "${text[index+2]}" == "a" && "${text[index+3]}" == "y" && "${text[index+4]}" == "b" && "${text[index+5]}" == "e" ]]; then
        local following="${text[index+6]}"
        if [[ -z "$following" || "$following" =~ '[[:space:]#;|&]' ]]; then
          output+="| maybe"
          (( index += 5 ))
          continue
        fi
      elif [[ "$next" == "r" && "${text[index+2]}" == "i" && "${text[index+3]}" == "s" && "${text[index+4]}" == "k" ]]; then
        local following="${text[index+5]}"
        if [[ -z "$following" || "$following" =~ '[[:space:]#;|&]' ]]; then
          output+="| risk"
          (( index += 4 ))
          continue
        fi
      elif [[ "$next" == "t" && "${text[index+2]}" == "r" && "${text[index+3]}" == "i" && "${text[index+4]}" == "a" && "${text[index+5]}" == "g" && "${text[index+6]}" == "e" ]]; then
        local following="${text[index+7]}"
        if [[ -z "$following" || "$following" =~ '[[:space:]#;|&]' ]]; then
          output+="| triage"
          (( index += 6 ))
          continue
        fi
      elif [[ "$next" == "p" && "${text[index+2]}" == "l" && "${text[index+3]}" == "a" && "${text[index+4]}" == "n" ]]; then
        local following="${text[index+5]}"
        if [[ -z "$following" || "$following" =~ '[[:space:]#;|&]' ]]; then
          output+="| plan"
          (( index += 4 ))
          continue
        fi
      elif [[ "$next" == "q" && "${text[index+2]}" == "a" ]]; then
        local following="${text[index+3]}"
        if [[ -z "$following" || "$following" =~ '[[:space:]#;|&]' ]]; then
          output+="| qa"
          (( index += 2 ))
          continue
        fi
      fi
    fi
    output+="${char}"
  done
  printf "%s" "$output"
}

_crapsh_accept_line() {
  emulate -L zsh
  local normalized
  normalized="$(_crapsh_normalize_pipe_aliases "$BUFFER")"
  if [[ "$normalized" != "$BUFFER" ]]; then
    BUFFER="$normalized"
    CURSOR=${#BUFFER}
  fi
  zle .accept-line
}

_crapsh_precmd() {
  local exit_code=$?
  _CRAPSH_LAST_EXIT=$exit_code
  _crapsh_idle_arm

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

  _CRAPSH_LAST_FIX_CMD=""
  _CRAPSH_LAST_FIX_REASON=""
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
        _CRAPSH_LAST_FIX_CMD="$suggested"
        _CRAPSH_LAST_FIX_REASON="$reason"
        print -P "%F{yellow}[crapsh]%f $reason -> %B$suggested%b"
      fi
    fi
  fi
  _crapsh_sf_after_command "$exit_code"
  _CRAPSH_PREVIOUS_CMD=$_CRAPSH_LAST_CMD
  _CRAPSH_PREVIOUS_EXIT=$_CRAPSH_LAST_EXIT
  _CRAPSH_PREVIOUS_OUTPUT_FILE=$_CRAPSH_OUTPUT_FILE
  _crapsh_plan_after_command
  _CRAPSH_LAST_CMD=""
}

# Summarize
# Summarize anything: piped input or command output, optionally guided by prose.
# Usage:
#   summarize "focus on errors" < big.log
#   cat big.log | summarize "only security issues"
#   ls -la | summarize "just the total"
summarize() {
  if [[ -t 0 ]]; then
    print -u2 'summarize: nothing on stdin; usage: <cmd> | summarize [guidance...]'
    return 1
  fi

  local -a args=(--cwd "$PWD")
  if (( $# > 0 )); then
    args+=(--guide "$*")
  fi

  python3 "$CRAPSH_PY" summarize \
    --log-file "$log_file" \
    --git-status "$git_st" \
    --history "$history_text" 
}

# Context firewall wrapper: sf make -j8
sf() {
  local log_file="${CRAPSH_STATE_DIR}/last.log"
  "$@" > >(tee "$log_file") 2>&1
  local rc=$?
  if (( rc == 130 || rc == 143 )); then
    return $rc
  fi
  if (( rc != 0 )) || (( $(wc -l < "$log_file") > 100 )); then
    local git_st=""
    git_st="$(git status -s 2>/dev/null | head -n 10)"
    local history_text=""
    history_text="$(fc -ln -10 2>/dev/null)"
    local output_tail=""
    output_tail="$(tail -n 40 "$log_file" 2>/dev/null)"
    python3 "$CRAPSH_PY" summarize \
      --log-file "$log_file" \
      --exit-code "$rc" \
      --cmd "$*" \
      --cwd "$PWD" \
      --git-status "$git_st" \
      --history "$history_text" \
      --output-tail "$output_tail"
  fi
  return $rc
}

memory() {
  local -a arguments=("$@")
  local action="${arguments[1]:-}"
  if [[ "$action" == "search" || "$action" == "list" ]]; then
    local has_workspace=0
    local argument
    for argument in "${arguments[@]:1}"; do
      [[ "$argument" == "--workspace" || "$argument" == --workspace=* ]] \
        && has_workspace=1
    done
    if (( has_workspace == 0 )); then
      arguments=("$action" --workspace "$PWD" "${arguments[@]:1}")
    fi
  fi
  python3 "$CRAPSH_PY" memory "${arguments[@]}"
}

_crapsh_autopilot_field() {
  local payload="$1"
  local field="$2"
  printf "%s" "$payload" | python3 -c '
import json
import sys

field = sys.argv[1]
try:
    value = json.load(sys.stdin)
except (json.JSONDecodeError, UnicodeDecodeError):
    raise SystemExit(2)
for part in field.split("."):
    if not isinstance(value, dict) or part not in value:
        raise SystemExit(2)
    value = value[part]
if isinstance(value, str):
    print(value)
elif value is None:
    pass
else:
    raise SystemExit(2)
' "$field" 2>/dev/null
}

_crapsh_autopilot_countdown() {
  local delay="$1"
  local remaining="$delay"
  while (( remaining > 0 )); do
    printf '\r[crapsh autopilot] executing in %ds (Ctrl+C cancels)' \
      "$remaining" >&2
    sleep 1
    (( _CRAPSH_AUTOPILOT_CANCELLED == 0 )) || return 130
    (( remaining-- ))
  done
  printf '\r\033[2K' >&2
  return 0
}

_crapsh_autopilot_turn_status() {
  local step="$1"
  local next_json="$2"
  local timestamp=""
  local gauge="ctx=--/$CRAPSH_CONTEXT_MAX"
  timestamp="$(date '+%Y-%m-%d %H:%M:%S' 2>/dev/null)"
  gauge="$(
    python3 "$CRAPSH_PY" context \
      --timeout "$CRAPSH_CONTEXT_TIMEOUT" \
      --max-context "$CRAPSH_CONTEXT_MAX" 2>/dev/null
  )"
  [[ -n "$timestamp" ]] || timestamp="time=unknown"
  [[ -n "$gauge" ]] || gauge="ctx=--/$CRAPSH_CONTEXT_MAX"
  print -P \
    "%F{cyan}[crapsh autopilot ${step}] ${timestamp} ${gauge}%f"
  printf "%s" "$next_json" | python3 -c '
import json
import sys

try:
    data = json.load(sys.stdin)
except (json.JSONDecodeError, UnicodeDecodeError):
    raise SystemExit(0)
plan = data.get("plan") if isinstance(data, dict) else None
if not isinstance(plan, list) or not plan:
    raise SystemExit(0)
print("  Plan:")
for index, step in enumerate(plan[:10], 1):
    if isinstance(step, str) and step.strip():
        print(f"    {index}. {step.strip()}")
' 2>/dev/null
}

_crapsh_autopilot_print_report() {
  local backup_path="$1"
  [[ -n "$backup_path" ]] || return 0
  local report_output="${CRAPSH_STATE_DIR}/autopilot-report.$$.$$.out"
  python3 "$CRAPSH_PY" autopilot-report \
    --cwd "$PWD" \
    --backup "$backup_path" \
    > "$report_output" 2>&1
  local rc=$?
  if (( rc != 0 )); then
    print -u2 \
      "[crapsh autopilot] Change report failed; backup remains at $backup_path"
    [[ -s "$report_output" ]] && cat -- "$report_output" >&2
    rm -f -- "$report_output"
    return $rc
  fi
  python3 -c '
import json
import sys

data = json.load(sys.stdin)
counts = []
for key in ("added", "modified", "removed"):
    values = data.get(key)
    if not isinstance(values, list):
        raise SystemExit(2)
    counts.append("%s=%d" % (key, len(values)))
print("[crapsh autopilot] Changes: " + "  ".join(counts))
shown = 0
for key in ("added", "modified", "removed"):
    for value in data[key][:20]:
        print("  %s: %s" % (key, value))
        shown += 1
    if shown >= 60:
        break
print("  report: %s" % data.get("path", ""))
' < "$report_output"
  local parse_rc=$?
  rm -f -- "$report_output"
  (( parse_rc == 0 )) || {
    print -u2 "[crapsh autopilot] Invalid change report"
    return 1
  }
  return 0
}

_crapsh_autopilot_capture() {
  case "${CRAPSH_MEMORY:-1}" in
    1|true|yes|on) ;;
    *) return 0 ;;
  esac
  local goal="$1"
  local run_outcome="$2"
  python3 "$CRAPSH_PY" memory capture \
    --source crapsh \
    --feature autopilot \
    --kind outcome \
    --workspace "$PWD" \
    --summary "Autopilot goal: ${goal}. Outcome: ${run_outcome}." \
    --tag autopilot \
    --tag outcome \
    --outcome "$run_outcome" \
    --session-id "${CRAPSH_MEMORY_SESSION_ID:-process}" \
    --model "${CRAPSH_MODEL:-qwen4-ud-q4-ks}" \
    >/dev/null || print -u2 \
      "[crapsh memory] Could not capture autopilot outcome"
}

autopilot() {
  emulate -L zsh
  setopt localoptions localtraps

  if (( $# > 0 )) && [[ "$1" == "allow" ]]; then
    shift
    if (( $# == 1 )) && [[ "$1" == "--show" || "$1" == "--list" ]]; then
      python3 "$CRAPSH_PY" autopilot-allow \
        --allowlist "$CRAPSH_AUTOPILOT_ALLOWLIST" \
        --list
      return $?
    fi
    if (( $# == 1 )) && [[ "$1" == "--clear" ]]; then
      python3 "$CRAPSH_PY" autopilot-allow \
        --allowlist "$CRAPSH_AUTOPILOT_ALLOWLIST" \
        --clear
      return $?
    fi
    (( $# > 0 )) || {
      print -u2 "usage: autopilot allow \"exact command\""
      return 2
    }
    local allowed_command="$*"
    python3 "$CRAPSH_PY" autopilot-allow \
      --allowlist "$CRAPSH_AUTOPILOT_ALLOWLIST" \
      --cmd "$allowed_command"
    return $?
  fi

  if (( $# > 0 )) && [[ "$1" == "deny" ]]; then
    shift
    (( $# > 0 )) || {
      print -u2 "usage: autopilot deny \"exact command\""
      return 2
    }
    local denied_command="$*"
    python3 "$CRAPSH_PY" autopilot-allow \
      --allowlist "$CRAPSH_AUTOPILOT_ALLOWLIST" \
      --remove \
      --cmd "$denied_command"
    return $?
  fi

  local script_file=""
  local backup_override=""
  while (( $# > 0 )); do
    case "$1" in
      --script)
        (( $# >= 2 )) || {
          print -u2 \
            "usage: autopilot [--script PATH] [--no-backup] goal..."
          return 2
        }
        script_file="$2"
        shift 2
        ;;
      --script=*)
        script_file="${1#--script=}"
        shift
        ;;
      --backup)
        backup_override=1
        shift
        ;;
      --no-backup)
        backup_override=0
        shift
        ;;
      --help|-h)
        print "usage: autopilot [--script PATH] [--no-backup] goal..."
        return 0
        ;;
      --)
        shift
        break
        ;;
      -*)
        print -u2 "autopilot: unknown option: $1"
        return 2
        ;;
      *) break ;;
    esac
  done

  local goal="$*"
  if [[ -n "$script_file" ]]; then
    [[ -f "$script_file" ]] || {
      print -u2 "[crapsh autopilot] Script not found: $script_file"
      return 1
    }
    script_file="${script_file:A}"
    [[ -n "$goal" ]] ||
      goal="Execute and verify the approved planner script: $script_file"
  fi
  [[ -n "${goal//[[:space:]]/}" ]] || {
    print -u2 \
      "usage: autopilot [--script PATH] [--no-backup] goal... " \
        "or use Ctrl+X,A on buffer"
    return 2
  }

  case "$CRAPSH_AUTOPILOT_DELAY" in
    <0->) ;;
    *)
      print -u2 "[crapsh autopilot] delay must be a nonnegative integer"
      return 2
      ;;
  esac
  case "$CRAPSH_AUTOPILOT_MAX_STEPS" in
    <1->) ;;
    *)
      print -u2 "[crapsh autopilot] max steps must be positive"
      return 2
      ;;
  esac
  case "$CRAPSH_AUTOPILOT_MAX_FAILURES" in
    <1->) ;;
    *)
      print -u2 "[crapsh autopilot] max failures must be positive"
      return 2
      ;;
  esac
  case "$CRAPSH_AUTOPILOT_TIMEOUT" in
    <1->) ;;
    *)
      print -u2 "[crapsh autopilot] timeout must be positive"
      return 2
      ;;
  esac

  local step=0
  local strikes=0
  local started=$EPOCHSECONDS
  local last_cmd=""
  local last_exit=0
  local output_tail=""
  local next_output="${CRAPSH_STATE_DIR}/autopilot.$$.$$.out"
  local step_script="${CRAPSH_STATE_DIR}/autopilot.$$.$$.zsh"
  local backup_output="${CRAPSH_STATE_DIR}/autopilot-backup.$$.$$.out"
  local backup_path=""
  local run_outcome="unknown"
  typeset -g _CRAPSH_AUTOPILOT_CANCELLED=0
  trap 'typeset -g _CRAPSH_AUTOPILOT_CANCELLED=1' INT TERM

  {
    local backup_enabled="${backup_override:-$CRAPSH_AUTOPILOT_BACKUP}"
    case "$backup_enabled" in
      1|true|yes|on)
        _CRAPSH_SPINNER_QUIET_ERROR=1
        _crapsh_run_spinner "$backup_output" \
          "crapsh: backing up workspace" \
          python3 "$CRAPSH_PY" autopilot-backup \
          --cwd "$PWD" \
          --backup-dir "$CRAPSH_AUTOPILOT_BACKUP_DIR"
        local backup_rc=$?
        unset _CRAPSH_SPINNER_QUIET_ERROR
        if (( backup_rc != 0 )); then
          run_outcome="failure"
          print -u2 \
            "[crapsh autopilot] Workspace backup failed; no action ran"
          [[ -s "$backup_output" ]] && cat -- "$backup_output" >&2
          return 1
        fi
        backup_path="$(
          _crapsh_autopilot_field \
            "$(cat -- "$backup_output" 2>/dev/null)" \
            path
        )" || backup_path=""
        if [[ -z "$backup_path" ]]; then
          run_outcome="failure"
          print -u2 "[crapsh autopilot] Invalid backup response"
          return 1
        fi
        local backup_mode=""
        backup_mode="$(
          _crapsh_autopilot_field \
            "$(cat -- "$backup_output" 2>/dev/null)" \
            mode
        )" || backup_mode="full"
        print -P \
          "%F{green}[crapsh autopilot]%f Backup (${backup_mode}): " \
            "$backup_path"
        rm -f -- "$backup_output"
        ;;
      0|false|no|off) ;;
      *)
        print -u2 \
          "[crapsh autopilot] backup must be enabled or disabled"
        return 2
        ;;
    esac

    while (( step < CRAPSH_AUTOPILOT_MAX_STEPS )); do
      if (( EPOCHSECONDS - started >= CRAPSH_AUTOPILOT_TIMEOUT )); then
        run_outcome="blocked"
        print -u2 "[crapsh autopilot] Stopped: time limit reached"
        return 1
      fi

      local git_st=""
      git_st="$(git status -s 2>/dev/null | head -n 10)"
      local history_text=""
      history_text="$(fc -ln -10 2>/dev/null)"
      local -a script_args=()
      if (( step == 0 )) && [[ -n "$script_file" ]]; then
        script_args=(--script-file "$script_file")
      fi

      _CRAPSH_SPINNER_QUIET_ERROR=1
      local reasoning_marker="${CRAPSH_STATE_DIR}/autopilot.reasoning.$$.${step}"
      rm -f -- "$reasoning_marker"
      typeset -gx CRAPSH_AUTOPILOT_REASONING_MARKER="$reasoning_marker"
      _crapsh_run_spinner "$next_output" "crapsh: autopilot planning" \
        python3 "$CRAPSH_PY" autopilot-next \
        --cwd "$PWD" \
        --goal "$goal" \
        --step "$step" \
        --last-cmd "$last_cmd" \
        --exit-code "$last_exit" \
        --git-status "$git_st" \
        --history "$history_text" \
        --output-tail "$output_tail" \
        "${script_args[@]}"
      local planner_rc=$?
      unset CRAPSH_AUTOPILOT_REASONING_MARKER
      rm -f -- "$reasoning_marker"
      unset _CRAPSH_SPINNER_QUIET_ERROR
      if (( planner_rc == 130 || planner_rc == 143 )) \
        || (( _CRAPSH_AUTOPILOT_CANCELLED )); then
        run_outcome="cancelled"
        print -u2 "[crapsh autopilot] Cancelled"
        return 130
      fi

      local next_json=""
      [[ -s "$next_output" ]] && next_json="$(cat -- "$next_output")"
      _crapsh_autopilot_turn_status "$step" "$next_json"
      local action_status=""
      local reason=""
      local parse_rc=0
      action_status="$(
        _crapsh_autopilot_field "$next_json" status
      )" || parse_rc=$?
      reason="$(_crapsh_autopilot_field "$next_json" reason)" || parse_rc=$?
      if (( parse_rc != 0 )) \
        || [[ -z "$action_status" || -z "$reason" ]]; then
        print -u2 "[crapsh autopilot] Invalid planner response"
        (( strikes++, step++ ))
      elif [[ "$action_status" == "done" ]]; then
        run_outcome="complete"
        print -P "%F{green}[crapsh autopilot]%f $reason"
        return 0
      elif [[ "$action_status" == "blocked" ]]; then
        run_outcome="blocked"
        local blocked_command=""
        blocked_command="$(
          _crapsh_autopilot_field "$next_json" action.cmd
        )" 2>/dev/null || blocked_command=""
        print -u2 "[crapsh autopilot] Blocked: $reason"
        if [[ -n "$blocked_command" ]]; then
          print -u2 \
            "[crapsh autopilot] Proposed (not executed): $blocked_command"
        fi
        (( strikes++, step++ ))
      elif [[ "$action_status" == "ready" ]]; then
        local label=""
        local command=""
        local ready_script=""
        label="$(_crapsh_autopilot_field "$next_json" action.label)" \
          || parse_rc=$?
        command="$(_crapsh_autopilot_field "$next_json" action.cmd)" \
          || parse_rc=$?
        ready_script="$(
          _crapsh_autopilot_field "$next_json" script_file
        )" 2>/dev/null || ready_script=""
        if [[ -z "$label" || -z "$command" ]] \
          && [[ -z "$ready_script" ]]; then
          print -u2 "[crapsh autopilot] Invalid ready action"
          (( strikes++, step++ ))
        else
          if (( last_exit != 0 )) && [[ "$command" == "$last_cmd" ]]; then
            print -u2 \
              "[crapsh autopilot] Repeated failed action; no execution"
            (( strikes++, step++ ))
            if (( strikes >= CRAPSH_AUTOPILOT_MAX_FAILURES )); then
              print -u2 "[crapsh autopilot] Stopped: three strikes"
              return 1
            fi
            continue
          fi
          print -P "%F{cyan}[crapsh autopilot ${step}]%f $label"
          [[ -z "$ready_script" ]] \
            || print -r -- "  script: $ready_script"
          [[ -z "$command" ]] || print -r -- "  command: $command"
          print -r -- "  reason: $reason"
          _crapsh_autopilot_countdown "$CRAPSH_AUTOPILOT_DELAY"
          local countdown_rc=$?
          if (( countdown_rc != 0 )); then
            run_outcome="cancelled"
            print -u2 "[crapsh autopilot] Cancelled"
            return $countdown_rc
          fi

          local execution_script="$ready_script"
          if [[ -z "$execution_script" ]]; then
            printf "%s\n" "$command" > "$step_script"
            chmod 600 "$step_script"
            execution_script="$step_script"
          fi
          last_cmd="$command"
          sf python3 "$CRAPSH_PY" autopilot-run \
            --script-file "$execution_script" \
            --cwd "$PWD"
          last_exit=$?
          output_tail=""
          if [[ -s "${CRAPSH_STATE_DIR}/last.log" ]]; then
            output_tail="$(tail -n 40 "${CRAPSH_STATE_DIR}/last.log")"
          fi
          (( step++ ))
          if (( _CRAPSH_AUTOPILOT_CANCELLED )) \
            || (( last_exit == 130 || last_exit == 143 )); then
            run_outcome="cancelled"
            print -u2 "[crapsh autopilot] Cancelled"
            return 130
          fi
          if (( last_exit == 0 )); then
            strikes=0
          else
            (( strikes++ ))
            print -u2 \
              "[crapsh autopilot] Command failed with $last_exit"
          fi
        fi
      else
        print -u2 \
          "[crapsh autopilot] Unknown planner status: $action_status"
        (( strikes++, step++ ))
      fi

      if (( strikes >= CRAPSH_AUTOPILOT_MAX_FAILURES )); then
        run_outcome="failure"
        print -u2 "[crapsh autopilot] Stopped: three strikes"
        return 1
      fi
    done
    run_outcome="blocked"
    print -u2 "[crapsh autopilot] Stopped: step limit reached"
    return 1
  } always {
    _crapsh_autopilot_print_report "$backup_path"
    _crapsh_autopilot_capture "$goal" "$run_outcome"
    rm -f -- "$next_output" "$step_script" "$backup_output"
  }
}

_crapsh_autopilot_widget() {
  [[ -n "${BUFFER:-}" ]] || return 0
  local goal="$BUFFER"
  [[ -n "${WIDGET:-}" ]] && zle -I
  autopilot "$goal"
  zle reset-prompt
}

_crapsh_spinner_start() {
  local label="${1:-crapsh: working}"
  zle -R "$label" 2>/dev/null || true
  if [[ -t 0 || -t 1 ]] && [[ -w /dev/tty ]]; then
    printf '\033[2 q' > /dev/tty 2>/dev/null || true
  fi
}

_crapsh_spinner_stop() {
  if [[ -t 0 || -t 1 ]] && [[ -w /dev/tty ]]; then
    printf '\033[0 q' > /dev/tty 2>/dev/null || true
  fi
  if [[ -n "${WIDGET:-}" ]]; then
    zle -R "" 2>/dev/null || true
  fi
}

_crapsh_cancel_inference() {
  local pid="${_CRAPSH_SPINNER_PID:-}"
  if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
    kill -INT "$pid" 2>/dev/null
    local attempt
    for attempt in {1..5}; do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.02
    done
    if kill -0 "$pid" 2>/dev/null; then
      kill -TERM "$pid" 2>/dev/null
    fi
  fi
  _CRAPSH_SPINNER_PID=""
  _crapsh_spinner_stop
}

_crapsh_run_spinner() {
  setopt localoptions no_monitor localtraps
  trap '_crapsh_cancel_inference' INT
  local output_file="$1"
  local label="$2"
  shift 2

  local -a frames=(⠋ ⠙ ⠹ ⠸ ⠼ ⠴ ⠦ ⠧ ⠇ ⠏)
  local phase=0
  local reasoning_started=0
  "$@" > "$output_file" 2>&1 &
  local pid=$!
  _CRAPSH_SPINNER_PID="$pid"

  while kill -0 "$pid" 2>/dev/null; do
    if [[ "$label" == "crapsh: autopilot planning" ]] \
      && [[ "${CRAPSH_AUTOPILOT_REASONING_STREAM:-1}" =~ ^(1|true|yes|on)$ ]]; then
      local reasoning_marker="${CRAPSH_AUTOPILOT_REASONING_MARKER:-}"
      if [[ -n "$reasoning_marker" && -e "$reasoning_marker" ]]; then
        if (( reasoning_started == 0)); then
          if [[ -n "${WIDGET:-}" ]]; then
            zle -R ""
          else
            printf '\r\033[2K' >&2
          fi
          reasoning_started=1
        fi
      elif [[ -n "${WIDGET:-}" ]]; then
        zle -R "${label} ${frames[$((phase % 10 + 1))]}"
      else
        printf '\r%s %s' \
          "$label" "${frames[$((phase % 10 + 1))]}" >&2
      fi
    else
      if [[ -n "${WIDGET:-}" ]]; then
        zle -R "${label} ${frames[$((phase % 10 + 1))]}"
      else
        printf '\r%s %s' \
          "$label" "${frames[$((phase % 10 + 1))]}" >&2
      fi
    fi
    if [[ -w /dev/tty ]]; then
      printf '\033[2 q' > /dev/tty
    fi
    phase=$((phase + 1))
    sleep 0.1
  done
  wait "$pid"
  local rc=$?
  _CRAPSH_SPINNER_PID=""
  _crapsh_spinner_stop
  if [[ -n "${WIDGET:-}" ]]; then
    :
  elif [[ "$label" == "crapsh: autopilot planning" ]] \
    && [[ "${CRAPSH_AUTOPILOT_REASONING_STREAM:-1}" =~ ^(1|true|yes|on)$ ]]; then
    :
  else
    printf '\r\033[2K' >&2
  fi
  if (( rc != 0 && rc != 130 && rc != 143 )) \
    && [[ "${_CRAPSH_SPINNER_QUIET_ERROR:-0}" != 1 ]]; then
    cat -- "$output_file" >&2
  fi
  return $rc
}

_crapsh_interrupt_widget() {
  _crapsh_cancel_inference
  zle send-break
}

_crapsh_choose_plan_action() {
  local plan_json="$1"
  local fix_cmd="${_CRAPSH_LAST_FIX_CMD:-}"
  local fix_reason="${_CRAPSH_LAST_FIX_REASON:-}"
  local menu
  menu="$(printf "%s" "$plan_json" | python3 -c '
import json
import sys

fix_cmd = sys.argv[1].strip()
fix_reason = sys.argv[2].strip()
try:
    data = json.load(sys.stdin)
except (json.JSONDecodeError, UnicodeDecodeError):
    raise SystemExit(2)
actions = data.get("actions") if isinstance(data, dict) else None
if not isinstance(actions, list):
    raise SystemExit(2)
seen = set()
if fix_cmd:
    label = f"Fix: {fix_reason}" if fix_reason else "Fix"
    print("%s :: %s" % (label, fix_cmd))
    seen.add(fix_cmd)
for action in actions[:4]:
    if not isinstance(action, dict):
        continue
    label = str(action.get("label", "action")).strip()
    command = str(action.get("cmd", "")).strip()
    if command and command not in seen:
        seen.add(command)
        print("%s :: %s" % (label or "action", command))
' "$fix_cmd" "$fix_reason" 2>/dev/null)"
  local parse_rc=$?
  REPLY=""
  if (( parse_rc != 0 )); then
    print -u2 "[crapsh] Invalid planner response"
    return 1
  fi
  if [[ -z "$menu" ]]; then
    return 1
  fi
  local -a menu_lines
  menu_lines=("${(@f)menu}")
  if (( ${#menu_lines} > 1 )); then
    menu+=$'\n'"Return to prompt :: "
  fi

  if (( $+functions[fzf] )) || (( $+commands[fzf] )); then
    [[ -n "${WIDGET:-}" ]] && zle -I
    local selected
    selected="$(printf "%s\n" "$menu" | fzf \
      --prompt='crapsh> ' \
      --height=40% \
      --reverse \
      --select-1 \
      --exit-0)"
    local rc=$?
    (( rc == 0 )) || return $rc
    if [[ "$selected" == *" :: "* ]]; then
      REPLY="${selected#* :: }"
    fi
    return 0
  fi

  print -r -- "$menu"
  return 1
}

ask() {
  local conversation_file="${CRAPSH_STATE_DIR}/ask.history.$$.json"
  if (( $# == 1 )) && [[ "$1" == "--reset" ]]; then
    python3 "$CRAPSH_PY" ask \
      --reset \
      --conversation-file "$conversation_file"
    return $?
  fi
  (( $# > 0 )) || {
    print -u2 "usage: ask question... | ask --reset"
    return 2
  }

  local question="$*"
  local piped_context_file=""
  local -a stdin_args=()
  if [[ ! -t 0 ]]; then
    piped_context_file="${CRAPSH_STATE_DIR}/ask.stdin.$$.txt"
    cat > "$piped_context_file"
    if [[ -s "$piped_context_file" ]]; then
      stdin_args=(--stdin-file "$piped_context_file")
    else
      rm -f -- "$piped_context_file"
      piped_context_file=""
    fi
  fi
  local git_st=""
  git_st="$(git status -s 2>/dev/null | head -n 10)"
  local history_text=""
  history_text="$(fc -ln -10 2>/dev/null)"
  local output_tail=""
  if [[ -n "$_CRAPSH_PREVIOUS_OUTPUT_FILE" && -s "$_CRAPSH_PREVIOUS_OUTPUT_FILE" ]]; then
    output_tail="$(tail -n 40 "$_CRAPSH_PREVIOUS_OUTPUT_FILE" 2>/dev/null)"
  fi

  local ask_output="${CRAPSH_STATE_DIR}/ask.$$.out"
  _crapsh_run_spinner "$ask_output" "crapsh: asking" \
    python3 "$CRAPSH_PY" ask \
    --cwd "$PWD" \
    --question "$question" \
    --conversation-file "$conversation_file" \
    --last-cmd "$_CRAPSH_PREVIOUS_CMD" \
    --exit-code "$_CRAPSH_PREVIOUS_EXIT" \
    --git-status "$git_st" \
    --history "$history_text" \
    --output-tail "$output_tail" \
    "${stdin_args[@]}"
  local spinner_rc=$?
  local ask_json=""
  if (( spinner_rc == 0 )); then
    ask_json="$(cat -- "$ask_output" 2>/dev/null)"
  fi
  rm -f -- "$ask_output"
  [[ -z "$piped_context_file" ]] || rm -f -- "$piped_context_file"
  [[ -n "$ask_json" ]] || return $spinner_rc

  local answer
  answer="$(printf "%s" "$ask_json" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("answer", ""))' 2>/dev/null)"
  local rc=$?
  if (( rc != 0 )); then
    print -u2 "[crapsh] Invalid ask response"
    return 1
  fi
  [[ -n "$answer" ]] && print -r -- "$answer"

  _crapsh_choose_plan_action "$ask_json"
  if [[ -n "${REPLY:-}" ]]; then
    print -z -- "$REPLY"
  fi
  return 0
}

gen() {
  (( $# > 0 )) || {
    print -u2 "usage: gen prompt... | gen prompt..."
    return 2
  }

  local conversation_file="${CRAPSH_STATE_DIR}/gen.history.$$.json"
  local prompt="$*"
  local piped_context_file=""
  local -a stdin_args=()
  if [[ ! -t 0 ]]; then
    piped_context_file="${CRAPSH_STATE_DIR}/gen.stdin.$$.txt"
    cat > "$piped_context_file"
    if [[ -s "$piped_context_file" ]]; then
      stdin_args=(--stdin-file "$piped_context_file")
    else
      rm -f -- "$piped_context_file"
      piped_context_file=""
    fi
  fi
  local git_st=""
  git_st="$(git status -s 2>/dev/null | head -n 10)"
  local history_text=""
  history_text="$(fc -ln -10 2>/dev/null)"
  local output_tail=""
  if [[ -n "$_CRAPSH_PREVIOUS_OUTPUT_FILE" && -s "$_CRAPSH_PREVIOUS_OUTPUT_FILE" ]]; then
    output_tail="$(tail -n 40 "$_CRAPSH_PREVIOUS_OUTPUT_FILE" 2>/dev/null)"
  fi

  local gen_output="${CRAPSH_STATE_DIR}/gen.$$.out"
  _crapsh_run_spinner "$gen_output" "crapsh: generating" \
    python3 "$CRAPSH_PY" gen \
    --cwd "$PWD" \
    --prompt "$prompt" \
    --conversation-file "$conversation_file" \
    --last-cmd "$_CRAPSH_PREVIOUS_CMD" \
    --exit-code "$_CRAPSH_PREVIOUS_EXIT" \
    --git-status "$git_st" \
    --history "$history_text" \
    --output-tail "$output_tail" \
    "${stdin_args[@]}"
  local spinner_rc=$?
  if (( spinner_rc == 0 )) && [[ -s "$gen_output" ]]; then
    cat -- "$gen_output"
  fi
  rm -f -- "$gen_output"
  [[ -z "$piped_context_file" ]] || rm -f -- "$piped_context_file"
  return $spinner_rc
}

maybe() {
  (( $# > 0 )) || {
    print -u2 "usage: maybe question... | maybe question..."
    return 2
  }

  local conversation_file="${CRAPSH_STATE_DIR}/maybe.history.$$.json"
  local question="$*"
  local piped_context_file=""
  local -a stdin_args=()
  if [[ ! -t 0 ]]; then
    piped_context_file="${CRAPSH_STATE_DIR}/maybe.stdin.$$.txt"
    cat > "$piped_context_file"
    if [[ -s "$piped_context_file" ]]; then
      stdin_args=(--stdin-file "$piped_context_file")
    else
      rm -f -- "$piped_context_file"
      piped_context_file=""
    fi
  fi
  local git_st=""
  git_st="$(git status -s 2>/dev/null | head -n 10)"
  local history_text=""
  history_text="$(fc -ln -10 2>/dev/null)"
  local output_tail=""
  if [[ -n "$_CRAPSH_PREVIOUS_OUTPUT_FILE" && -s "$_CRAPSH_PREVIOUS_OUTPUT_FILE" ]]; then
    output_tail="$(tail -n 40 "$_CRAPSH_PREVIOUS_OUTPUT_FILE" 2>/dev/null)"
  fi

  local maybe_output="${CRAPSH_STATE_DIR}/maybe.$$.out"
  _crapsh_run_spinner "$maybe_output" "crapsh: deciding" \
    python3 "$CRAPSH_PY" maybe \
    --cwd "$PWD" \
    --question "$question" \
    --conversation-file "$conversation_file" \
    --last-cmd "$_CRAPSH_PREVIOUS_CMD" \
    --exit-code "$_CRAPSH_PREVIOUS_EXIT" \
    --git-status "$git_st" \
    --history "$history_text" \
    --output-tail "$output_tail" \
    "${stdin_args[@]}"
  local spinner_rc=$?
  if (( spinner_rc == 0 )) && [[ -s "$maybe_output" ]]; then
    cat -- "$maybe_output"
  fi
  rm -f -- "$maybe_output"
  [[ -z "$piped_context_file" ]] || rm -f -- "$piped_context_file"
  return $spinner_rc
}

risk() {
  (( $# > 0 )) || {
    print -u2 "usage: risk operation... | risk operation..."
    return 2
  }

  local conversation_file="${CRAPSH_STATE_DIR}/risk.history.$$.json"
  local operation="$*"
  local piped_context_file=""
  local -a stdin_args=()
  if [[ ! -t 0 ]]; then
    piped_context_file="${CRAPSH_STATE_DIR}/risk.stdin.$$.txt"
    cat > "$piped_context_file"
    if [[ -s "$piped_context_file" ]]; then
      stdin_args=(--stdin-file "$piped_context_file")
    else
      rm -f -- "$piped_context_file"
      piped_context_file=""
    fi
  fi
  local git_st=""
  git_st="$(git status -s 2>/dev/null | head -n 10)"
  local history_text=""
  history_text="$(fc -ln -10 2>/dev/null)"
  local output_tail=""
  if [[ -n "$_CRAPSH_PREVIOUS_OUTPUT_FILE" && -s "$_CRAPSH_PREVIOUS_OUTPUT_FILE" ]]; then
    output_tail="$(tail -n 40 "$_CRAPSH_PREVIOUS_OUTPUT_FILE" 2>/dev/null)"
  fi

  local risk_output="${CRAPSH_STATE_DIR}/risk.$$.out"
  _crapsh_run_spinner "$risk_output" "crapsh: assessing risk" \
    python3 "$CRAPSH_PY" risk \
    --cwd "$PWD" \
    --operation "$operation" \
    --conversation-file "$conversation_file" \
    --last-cmd "$_CRAPSH_PREVIOUS_CMD" \
    --exit-code "$_CRAPSH_PREVIOUS_EXIT" \
    --git-status "$git_st" \
    --history "$history_text" \
    --output-tail "$output_tail" \
    "${stdin_args[@]}"
  local spinner_rc=$?
  if (( spinner_rc == 0 )) && [[ -s "$risk_output" ]]; then
    cat -- "$risk_output"
  fi
  rm -f -- "$risk_output"
  [[ -z "$piped_context_file" ]] || rm -f -- "$piped_context_file"
  return $spinner_rc
}

triage() {
  (( $# > 0 )) || {
    print -u2 "usage: triage request... | triage request..."
    return 2
  }

  local conversation_file="${CRAPSH_STATE_DIR}/triage.history.$$.json"
  local request="$*"
  local piped_context_file=""
  local -a stdin_args=()
  if [[ ! -t 0 ]]; then
    piped_context_file="${CRAPSH_STATE_DIR}/triage.stdin.$$.txt"
    cat > "$piped_context_file"
    if [[ -s "$piped_context_file" ]]; then
      stdin_args=(--stdin-file "$piped_context_file")
    else
      rm -f -- "$piped_context_file"
      piped_context_file=""
    fi
  fi
  local git_st=""
  git_st="$(git status -s 2>/dev/null | head -n 10)"
  local history_text=""
  history_text="$(fc -ln -10 2>/dev/null)"
  local output_tail=""
  if [[ -n "$_CRAPSH_PREVIOUS_OUTPUT_FILE" && -s "$_CRAPSH_PREVIOUS_OUTPUT_FILE" ]]; then
    output_tail="$(tail -n 40 "$_CRAPSH_PREVIOUS_OUTPUT_FILE" 2>/dev/null)"
  fi

  local triage_output="${CRAPSH_STATE_DIR}/triage.$$.out"
  _crapsh_run_spinner "$triage_output" "crapsh: triaging" \
    python3 "$CRAPSH_PY" triage \
    --cwd "$PWD" \
    --request "$request" \
    --conversation-file "$conversation_file" \
    --last-cmd "$_CRAPSH_PREVIOUS_CMD" \
    --exit-code "$_CRAPSH_PREVIOUS_EXIT" \
    --git-status "$git_st" \
    --history "$history_text" \
    --output-tail "$output_tail" \
    "${stdin_args[@]}"
  local spinner_rc=$?
  if (( spinner_rc == 0 )) && [[ -s "$triage_output" ]]; then
    cat -- "$triage_output"
  fi
  rm -f -- "$triage_output"
  [[ -z "$piped_context_file" ]] || rm -f -- "$piped_context_file"
  return $spinner_rc
}

change-review() {
	local usage="usage: change-review [options] [file|request...]

Review tracked git changes (or piped stdin context) with crapsh.

Options:
  --stream              Stream output
  --staged              Review staged changes
  --working             Review unstaged working tree changes
  --from COMMIT         Review changes starting from COMMIT
  --request TEXT        Review focus/instructions
  --file PATH           Limit review to PATH (repeatable)
  --menu                Pick a scope interactively via fzf
  -h, --help            Show this help message and exit

Extra arguments after --menu are forwarded to the selected review."

	local -a extra_args=()
	local use_menu=0

	if (( $# > 0 )); then
		case "$1" in
			(-h|--help)
				print -r -- "$usage"
				return 0
				;;
			(--menu)
				use_menu=1
				shift
				extra_args=("$@")
				;;
		esac
	fi

	if (( use_menu == 1 )); then
		if ! (( $+functions[fzf] )) && ! (( $+commands[fzf] )); then
			print -u2 "change-review --menu requires fzf"
			return 1
		fi

		local git_lines=""
		git_lines="$(git -C "$PWD" log -30 --format='%h %ad %s' --date=short 2>/dev/null)"
		local menu="Working tree (dirty) :: --working"$'\n'"Staged changes :: --staged"$'\n'"Latest commit :: --from HEAD"
		local line commit
		for line in ${(f)git_lines}; do
			[[ -n "$line" ]] || continue
			commit="${line%% *}"
			menu+=$'\n'"$line :: --from $commit"
		done

		local selected=""
		selected="$(printf '%s\n' "$menu" | fzf \
			--prompt='change-review> ' \
			--height=40% \
			--reverse \
			--select-1 \
			--exit-0)"
		local fzf_rc=$?
		(( fzf_rc == 0 )) || return $fzf_rc

		if [[ "$selected" == *" :: "* ]]; then
			local -a picked_args=("${(@z)${selected#* :: }}")
			change-review "${picked_args[@]}" "${extra_args[@]}"
			return $?
		fi
		return 0
	fi

	local python_bin="${CRAPSH_PYTHON:-python3}"
	local state_dir="${CRAPSH_STATE_DIR:-${TMPDIR:-/tmp}}"
	local piped_context_file=""
	local -a stdin_args=()
	local -a scope_args=()
	local -a file_args=()
	local -a request_parts=()
	local scoped_staged=0
	local scoped_working=0
	local from_commit=""
	local request=""
	local stream_rc=0

	{
		if [[ ! -t 0 ]]; then
			piped_context_file="${state_dir}/change-review.stdin.$$.txt"
			cat > "$piped_context_file"
			if [[ -s "$piped_context_file" ]]; then
				stdin_args=(--stdin-file "$piped_context_file")
			else
				rm -f -- "$piped_context_file"
				piped_context_file=""
			fi
		fi

		while (( $# > 0 )); do
			case "$1" in
				(-h|--help)
					print -r -- "$usage"
					return 0
					;;
				(--stream)
					shift
					;;
				(--staged)
					scoped_staged=1
					shift
					;;
				(--working)
					scoped_working=1
					shift
					;;
				(--from)
					(( $# >= 2 )) || {
						print -u2 "$usage"
						return 2
					}
					from_commit="$2"
					shift 2
					;;
				(--request)
					(( $# >= 2 )) || {
						print -u2 "$usage"
						return 2
					}
					request="$2"
					shift 2
					;;
				(--file)
					(( $# >= 2 )) || {
						print -u2 "$usage"
						return 2
					}
					file_args+=(--file "$2")
					shift 2
					;;
				(-*)
					print -u2 "change-review: unknown option: $1"
					print -u2 "$usage"
					return 2
					;;
				(*)
					if [[ -f "$1" || ( "$1" == */* && ! "$1" == *" "* ) ]]; then
						file_args+=(--file "$1")
					else
						request_parts+=("$1")
					fi
					shift
					;;
			esac
		done

		if [[ -z "$request" && ${#request_parts[@]} > 0 ]]; then
			request="${(j: :)request_parts}"
		fi

		(( scoped_staged == 1 )) && scope_args+=(--staged)
		(( scoped_working == 1 )) && scope_args+=(--working)
		[[ -z "$from_commit" ]] || scope_args+=(--from "$from_commit")

		_crapsh_spinner_start "crapsh: reviewing changes"
		"$python_bin" -u "$CRAPSH_PY" change-review \
			--stream \
			--cwd "$PWD" \
			--request "$request" \
			"${scope_args[@]}" \
			"${file_args[@]}" \
			"${stdin_args[@]}" \
		| "$python_bin" -u -c '
import json
import sys

thinking_open = False
saw_terminal = False
exit_code = 0

def close_thinking() -> None:
    global thinking_open
    if thinking_open:
        sys.stderr.write("\n[crapsh reasoning complete]\n")
        sys.stderr.flush()
        thinking_open = False

for raw_line in sys.stdin:
    line = raw_line.strip()
    if not line:
        continue
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        close_thinking()
        sys.stderr.write(raw_line)
        sys.stderr.flush()
        continue
    if not isinstance(event, dict):
        continue
    kind = event.get("type")
    if kind == "think":
        delta = event.get("delta")
        if isinstance(delta, str) and delta:
            if not thinking_open:
                sys.stderr.write("\n[crapsh reasoning]\n")
                thinking_open = True
            sys.stderr.write(delta)
            sys.stderr.flush()
    elif kind == "finding":
        close_thinking()
        finding = event.get("data")
        if isinstance(finding, dict):
            severity = str(finding.get("severity", "medium"))
            file_name = str(finding.get("file", "(piped context)"))
            line_no = finding.get("line", 0)
            location = file_name
            if type(line_no) is int and line_no > 0:
                location += ":" + str(line_no)
            message = str(finding.get("message", "")).strip()
            if message:
                print(f"[{severity}] {location} — {message}", flush=True)
            fix = str(finding.get("fix", "")).strip()
            if fix:
                print("  Fix: " + fix, flush=True)
    elif kind == "done":
        close_thinking()
        saw_terminal = True
        summary = str(event.get("summary", "Review complete")).strip()
        scope = str(event.get("scope", "(none)")).strip()
        print(f"[crapsh change-review] {summary}", flush=True)
        print(f"scope={scope}", flush=True)
    elif kind == "error":
        close_thinking()
        saw_terminal = True
        exit_code = 1
        scope = str(event.get("scope", "(none)")).strip()
        message = str(event.get("message", "change-review failed")).strip()
        sys.stderr.write(f"[crapsh change-review] ({scope}) {message}\n")
        sys.stderr.flush()

close_thinking()
if not saw_terminal:
    sys.stderr.write("[crapsh] Incomplete change-review stream\n")
    sys.stderr.flush()
    raise SystemExit(2)
raise SystemExit(exit_code)
'
		stream_rc=$?
		_crapsh_spinner_stop
		return $stream_rc
	} always {
		_crapsh_spinner_stop
		[[ -z "$piped_context_file" ]] || rm -f -- "$piped_context_file"
	}
}

qa() {
  local piped_context_file=""
  local -a stdin_args=()
  if [[ ! -t 0 ]]; then
    piped_context_file="${CRAPSH_STATE_DIR}/qa.stdin.$$.txt"
    cat > "$piped_context_file"
    if [[ -s "$piped_context_file" ]]; then
      stdin_args=(--stdin-file "$piped_context_file")
    else
      rm -f -- "$piped_context_file"
      piped_context_file=""
    fi
  fi
  (( $# > 0 )) || [[ -n "$piped_context_file" ]] || {
    [[ -z "$piped_context_file" ]] || rm -f -- "$piped_context_file"
    print -u2 "usage: qa [file ...] | qa [file ...]"
    return 2
  }

  local -a file_args=()
  local file
  for file in "$@"; do
    file_args+=(--file "$file")
  done

  local qa_output="${CRAPSH_STATE_DIR}/qa.$$.out"
  _crapsh_run_spinner "$qa_output" "crapsh: qa" \
    python3 "$CRAPSH_PY" qa \
    --cwd "$PWD" \
    "${stdin_args[@]}" \
    "${file_args[@]}"
  local spinner_rc=$?
  local qa_json=""
  if (( spinner_rc == 0 )); then
    qa_json="$(cat -- "$qa_output" 2>/dev/null)"
  fi
  rm -f -- "$qa_output"
  [[ -z "$piped_context_file" ]] || rm -f -- "$piped_context_file"
  [[ -n "$qa_json" ]] || return $spinner_rc

  local invalid
  invalid="$(printf "%s" "$qa_json" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("reason",""))' 2>/dev/null)"
  local parse_rc=$?
  if (( parse_rc != 0 )); then
    print -u2 "[crapsh] Invalid qa response"
    return 1
  fi
  if [[ -n "$invalid" ]]; then
    print -u2 "[crapsh] $invalid"
    return 1
  fi

  local summary
  summary="$(printf "%s" "$qa_json" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("summary",""))')"
  [[ -z "$summary" ]] || print -P "%F{cyan}[crapsh qa]%f $summary"
  printf "%s" "$qa_json" | python3 -c '
import json
import sys

data = json.load(sys.stdin)
for finding in data.get("findings", []):
    severity = str(finding.get("severity", "medium"))
    file_name = str(finding.get("file", "(piped context)"))
    line = finding.get("line", 0)
    location = file_name
    if isinstance(line, int) and line > 0:
        location += ":" + str(line)
    message = str(finding.get("message", "")).strip()
    if message:
        print(f"[{severity}] {location} — {message}")
    fix = str(finding.get("fix", "")).strip()
    if fix:
        print("  Fix: " + fix)
for action in data.get("actions", []):
    label = str(action.get("label", "Inspect"))
    command = str(action.get("cmd", "")).strip()
    if command:
        print("  Read-only action: " + label + " -> " + command)
'
  return 0
}

plan() {
  local initial=""
  if (( $# > 0 )); then
    initial="# $*"
  fi
  local piped_context_file=""
  local -a stdin_args=()
  if [[ ! -t 0 ]]; then
    piped_context_file="${CRAPSH_STATE_DIR}/plan.stdin.$$.txt"
    cat > "$piped_context_file"
    if [[ -s "$piped_context_file" ]]; then
      stdin_args=(--stdin-file "$piped_context_file")
    else
      rm -f -- "$piped_context_file"
      piped_context_file=""
    fi
  fi
  python3 "$CRAPSH_PY" planedit \
    --cwd "$PWD" \
    --initial "$initial" \
    "${stdin_args[@]}"
  local rc=$?
  [[ -z "$piped_context_file" ]] || rm -f -- "$piped_context_file"
  return $rc
}

ikllama-start() {
  local profile="${1:-qwen4-ud-q4-ks}"
  /usr/local/sbin/ikllamaactivate \
    --start \
    --profile "$profile" \
    --execute
}

ikllama-stop() {
  /usr/local/sbin/ikllamaactivate --stop --execute
}

ikllama-status() {
  systemctl status --no-pager \
    ikllama@aion-instruct-2.3b.service \
    ikllama@qwen4-ud-q4-ks.service \
    ikllama@qwen4-swift-iq4-xs.service \
    ikllama@qwen35-9b-q4km.service \
    ikllama@qwen35-4b-q4km.service \
    ikllama@kev08-q8.service
}

model() {
  local lifecycle="${CRAPSH_IKLLAMA_LIFECYCLE:-/usr/local/sbin/ikllamalifecycle}"
  local config_dir="${CRAPSH_IKLLAMA_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/crapsh}"
  local output_file="${CRAPSH_STATE_DIR}/models.$$.out"
  python3 "$CRAPSH_PY" models \
    --config-dir "$config_dir" \
    --lifecycle-script "$lifecycle" > "$output_file"
  local rc=$?
  if (( rc != 0 )); then
    cat -- "$output_file" >&2
    rm -f -- "$output_file"
    return $rc
  fi

  local models_json
  models_json="$(cat -- "$output_file" 2>/dev/null)"
  rm -f -- "$output_file"
  local error
  error="$(printf "%s" "$models_json" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("error", ""))' 2>/dev/null)"
  [[ -z "$error" ]] || print -u2 "[crapsh] Active model unavailable: $error"

  local menu
  menu="$(printf "%s" "$models_json" | python3 -c 'import json,sys; d=json.load(sys.stdin); [print("%s%s%s :: %s" % ("* " if p.get("active") else "  ", p.get("alias", "model"), " [missing GGUF]" if not p.get("available") else "", p.get("restart_command", ""))) for p in d.get("profiles", [])]')"
  [[ -n "$menu" ]] || {
    print -u2 "[crapsh] No ik_llama model profiles found"
    return 1
  }
  menu+=$'\n'"Return to prompt :: "

  local selected
  if (( $+functions[fzf] )) || (( $+commands[fzf] )); then
    selected="$(printf "%s\n" "$menu" | fzf \
      --prompt='ik_llama model> ' \
      --height=40% \
      --reverse)"
  else
    print -r -- "$menu"
    return 1
  fi
  (( $? == 0 )) || return $?
  if [[ "$selected" == *" :: "* ]]; then
    local command="${selected#* :: }"
    [[ -n "$command" ]] && print -z -- "$command"
  fi
  return 0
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
  local tui_output="${CRAPSH_STATE_DIR}/tui.$$.out"
  _CRAPSH_SPINNER_QUIET_ERROR=1
  _crapsh_run_spinner "$tui_output" "crapsh: planning" \
    python3 "$CRAPSH_PY" plan \
    --cwd "$PWD" \
    --request "$BUFFER" \
    --last-cmd "$_CRAPSH_LAST_CMD" \
    --exit-code "$_CRAPSH_LAST_EXIT" \
    --git-status "$git_st" \
    --history "$history_text" \
    --output-tail "$output_tail"
  local spinner_rc=$?
  unset _CRAPSH_SPINNER_QUIET_ERROR
  local plan_json=""
  if (( spinner_rc == 0 )); then
    plan_json="$(cat -- "$tui_output" 2>/dev/null)"
  elif (( spinner_rc != 130 && spinner_rc != 143 )); then
    local planner_reason
    planner_reason="$(python3 -c \
      'import json,sys; print(json.load(sys.stdin).get("reason", ""))' \
      < "$tui_output" 2>/dev/null)"
    print -u2 "[crapsh] ${planner_reason:-Planning failed}"
  fi
  rm -f -- "$tui_output"
  if [[ -n "$plan_json" ]]; then
    _crapsh_choose_plan_action "$plan_json"
  fi
  if [[ -n "${REPLY:-}" ]]; then
    BUFFER="$REPLY"
    CURSOR=${#BUFFER}
  fi
  zle reset-prompt
}

# ZLE widget: Shift-Tab asks Tier 3 to complete the current buffer
_crapsh_complete_widget() {
  [[ -z "$BUFFER" ]] && return 0
  local complete_output="${CRAPSH_STATE_DIR}/complete.$$.out"
  _crapsh_run_spinner "$complete_output" "crapsh: completing" \
    python3 "$CRAPSH_PY" complete --cwd "$PWD" --buffer "$BUFFER"
  local spinner_rc=$?
  local completed
  completed=""
  if (( spinner_rc == 0 )); then
    completed="$(cat -- "$complete_output" 2>/dev/null)"
  fi
  rm -f -- "$complete_output"
  if [[ -n "$completed" ]]; then
    if [[ -n "$completed" ]]; then
      BUFFER="$completed"
      CURSOR=${#BUFFER}
    fi
  fi
  zle redisplay
}

# Start local ik_llama services for the configured loopback endpoints.
_crapsh_start_services() {
  [[ -o interactive && -x /usr/local/sbin/ikllamaactivate ]] || return 0
  local -A _profiles
  _profiles=(
    "${CRAPSH_MODEL:-qwen4-ud-q4-ks}" "${CRAPSH_URL:-http://127.0.0.1:8080}"
    "${CRAPSH_SUMMARIZE_MODEL:-aion-instruct-2.3b}" "${CRAPSH_SUMMARIZE_URL:-http://127.0.0.1:8082}"
    "${CRAPSH_SYSTEM1_MODEL:-kev08-q8}" "${CRAPSH_SYSTEM1_URL:-http://127.0.0.1:8083}"
  )
  local log_file="${CRAPSH_STATE_DIR:-/tmp/crapsh}/services.log"
  (
    local profile url base_url
    for profile url in "${(@kv)_profiles}"; do
      [[ -n "$profile" && -n "$url" ]] || continue
      base_url="${url%/}"
      base_url="${base_url%/v1}"
      case "$base_url" in
        http://127.0.0.1:*|http://localhost:*|http://\[::1\]:*) ;;
        *) continue ;;
      esac
      if ! curl -fsS --max-time 0.5 "${base_url}/health" >/dev/null 2>&1; then
        (
          local output=""
          if ! output="$(/usr/local/sbin/ikllamaactivate --start --profile "$profile" --execute 2>&1)"; then
            {
              printf '[%s] %s (%s): %s\n' "$(date -Is 2>/dev/null || date)" "$profile" "$base_url" "$output"
            } >> "$log_file" 2>/dev/null
            print -u2 "[crapsh] Failed to start service '$profile' (${base_url}): ${output%%$'\n'*}"
          fi
        ) &
      fi
    done
    wait
  ) &!
}

_crapsh_warm_model() {
  case "${CRAPSH_WARM_ON_START:-1}" in
    1|true|yes|on) ;;
    *) return 0 ;;
  esac
  (( _CRAPSH_WARM_STARTED == 0 )) || return 0
  _CRAPSH_WARM_STARTED=1
  _crapsh_start_services
  (
    python3 "$CRAPSH_PY" warm \
      --timeout "$CRAPSH_WARM_TIMEOUT" \
      >/dev/null 2>&1
  ) &!
}

# Prompt context gauge
typeset -g _CRAPSH_PROMPT_BASE=""
typeset -g _CRAPSH_PROMPT_RENDERED=""
typeset -g _CRAPSH_RPROMPT="${RPROMPT:-}"
typeset -g _CRAPSH_CONTEXT_CACHE="${CRAPSH_STATE_DIR}/context.cache"
typeset -g _CRAPSH_GAUGE_PADDING=0

_crapsh_high_contrast_prompt() {
  local prompt="$1"
  local blue_background='%K{blue}'
  local white_on_dark_blue='%B%F{white}%K{17}'
  local cyan_foreground='%F{cyan}'
  local bright_cyan='%B%F{cyan}'
  local green_foreground='%F{green}'
  prompt="${prompt//$blue_background/$white_on_dark_blue}"
  prompt="${prompt//$cyan_foreground/$bright_cyan}"
  prompt="${prompt//$green_foreground/$bright_cyan}"
  printf "%s" "$prompt"
}

_crapsh_context_refresh() {
  case "${CRAPSH_CONTEXT_GAUGE:-1}" in
    1|true|yes|on) ;;
    *) return 0 ;;
  esac
  (
    local gauge
    gauge="$(python3 "$CRAPSH_PY" context \
      --timeout "$CRAPSH_CONTEXT_TIMEOUT" \
      --max-context "$CRAPSH_CONTEXT_MAX" 2>/dev/null)"
    [[ -n "$gauge" ]] || gauge="ctx=--/$CRAPSH_CONTEXT_MAX"
    local tmp="${_CRAPSH_CONTEXT_CACHE}.$$"
    printf "%s\n" "$gauge" > "$tmp"
    mv -f -- "$tmp" "$_CRAPSH_CONTEXT_CACHE"
  ) &!
}

_crapsh_context_precmd() {
  setopt localoptions extendedglob
  case "${CRAPSH_CONTEXT_GAUGE:-1}" in
    1|true|yes|on) ;;
    *)
      if [[ "$PROMPT" == "$_CRAPSH_PROMPT_RENDERED" ]]; then
        PROMPT=$_CRAPSH_PROMPT_BASE
      fi
      RPROMPT=$_CRAPSH_RPROMPT
      _CRAPSH_PROMPT_RENDERED=""
      return 0
      ;;
  esac

  local gauge="ctx=--/$CRAPSH_CONTEXT_MAX"
  if [[ -s "$_CRAPSH_CONTEXT_CACHE" ]]; then
    gauge="$(tail -n 1 "$_CRAPSH_CONTEXT_CACHE" 2>/dev/null)"
  fi

  local base_prompt="$PROMPT"
  if [[ -n "$_CRAPSH_PROMPT_RENDERED" \
      && "$PROMPT" == "$_CRAPSH_PROMPT_RENDERED" ]]; then
    base_prompt=$_CRAPSH_PROMPT_BASE
  elif [[ -n "$PROMPT" ]]; then
    _CRAPSH_PROMPT_BASE="$PROMPT"
  else
    base_prompt=$_CRAPSH_PROMPT_BASE
  fi
  [[ -n "$base_prompt" ]] || base_prompt="%# "
  base_prompt="$(_crapsh_high_contrast_prompt "$base_prompt")"
  if [[ "$base_prompt" != *'%#'* ]]; then
    local header="$base_prompt"
    local input_marker="% "
    if [[ "$base_prompt" == *'% '* ]]; then
      header="${base_prompt%'% '}"
    elif [[ "$base_prompt" == *'$ '* ]]; then
      header="${base_prompt%'$ '}"
      input_marker="$ "
    elif [[ "$base_prompt" == *'# '* ]]; then
      header="${base_prompt%'# '}"
      input_marker="# "
    fi
    header="${header% }"
    local carriage_return=$'\r'
    header="${header//\%\{${carriage_return}\%\}/}"
    header="${header//$'\n'/ }"
    header="${header//$carriage_return/}"
    local plain=""
    if [[ "$header" == *'%~'* || "$header" == *'%<'* ]]; then
      local display_path="$PWD"
      [[ "$display_path" == "$HOME"* ]] \
        && display_path="~${display_path#$HOME}"
      plain="${USER:-user}@${HOST:-host} ${display_path}"
    else
      local expanded="${(%)header}"
      plain="${expanded//$'\033'\[[0-9;]##m/}"
    fi
    local padding=$(( COLUMNS - ${#plain} - ${#gauge} - 1 ))
    (( padding < 0 )) && padding=0
    _CRAPSH_GAUGE_PADDING=$padding
    local spaces
    printf -v spaces "%*s" "$padding" ""
    PROMPT="${header}${spaces}%B%F{cyan}${gauge}%f"$'\n'"%B%F{white}${input_marker}"
    _crapsh_context_refresh
    _CRAPSH_PROMPT_RENDERED="$PROMPT"
    RPROMPT=$_CRAPSH_RPROMPT
    return 0
  fi
  local header="${base_prompt%%'%#'*}"
  local input_suffix="${base_prompt#*'%#'}"
  header="${header% }"
  local carriage_return=$'\r'
  header="${header//\%\{${carriage_return}\%\}/}"
  header="${header//$'\n'/ }"
  header="${header//$carriage_return/}"
  local plain=""
  if [[ "$header" == *'%~'* || "$header" == *'%<'* ]]; then
    local display_path="$PWD"
    [[ "$display_path" == "$HOME"* ]] \
      && display_path="~${display_path#$HOME}"
    plain="${USER:-user}@${HOST:-host} ${display_path}"
  else
    local expanded="${(%)header}"
    plain="${expanded//$'\033'\[[0-9;]##m/}"
  fi
  local padding=$(( COLUMNS - ${#plain} - ${#gauge} - 1 ))
  (( padding < 0 )) && padding=0
  _CRAPSH_GAUGE_PADDING=$padding
  local spaces
  printf -v spaces "%*s" "$padding" ""

  PROMPT="${header}${spaces}%B%F{cyan}${gauge}%f"$'\n'"%B%F{white}%#${input_suffix}"
  _CRAPSH_PROMPT_RENDERED="$PROMPT"
  RPROMPT=$_CRAPSH_RPROMPT
  _crapsh_context_refresh
}

help() {
  local -a args=()
  if (( $# > 0 )); then
    args+=("$@")
  fi
  python3 "$CRAPSH_PY" help "${args[@]}"
}

tag() {
  local -a args=()
  if (( $# > 0 )); then
    args+=("$@")
  fi
  python3 "$CRAPSH_PY" tag "${args[@]}"
}

annotate() {
  local -a args=()
  if (( $# > 0 )); then
    args+=("$@")
  fi
  python3 "$CRAPSH_PY" annotate "${args[@]}"
}

tqa() {
  local -a args=()
  if (( $# > 0 )); then
    args+=("$@")
  fi
  python3 "$CRAPSH_PY" tqa "${args[@]}"
}

classify() {
  local -a args=()
  if (( $# > 0 )); then
    args+=("$@")
  fi
  python3 "$CRAPSH_PY" classify "${args[@]}"
}

xlate() {
  local -a args=()
  if (( $# > 0 )); then
    args+=("$@")
  fi
  python3 "$CRAPSH_PY" xlate "${args[@]}"
}

condense() {
  local -a args=()
  if (( $# > 0 )); then
    args+=("$@")
  fi
  python3 "$CRAPSH_PY" condense "${args[@]}"
}

embed() {
  local -a args=()
  if (( $# > 0 )); then
    args+=("$@")
  fi
  python3 "$CRAPSH_PY" embed "${args[@]}"
}

sim() {
  local -a args=()
  if (( $# > 0 )); then
    args+=("$@")
  fi
  python3 "$CRAPSH_PY" sim "${args[@]}"
}

rerank() {
  local -a args=()
  if (( $# > 0 )); then
    args+=("$@")
  fi
  python3 "$CRAPSH_PY" rerank "${args[@]}"
}

query() {
  local -a args=()
  if (( $# > 0 )); then
    args+=("$@")
  fi
  python3 "$CRAPSH_PY" query "${args[@]}"
}

context() {
  python3 "$CRAPSH_PY" context "$@"
}

warm() {
  python3 "$CRAPSH_PY" warm "$@"
}

models() {
  python3 "$CRAPSH_PY" models "$@"
}

fix() {
  local -a args=()
  if (( $# > 0 )); then
    args+=("$@")
  fi
  python3 "$CRAPSH_PY" fix "${args[@]}"
}

complete() {
  python3 "$CRAPSH_PY" complete "$@"
}

fill() {
  local -a args=()
  if (( $# > 0 )); then
    args+=("$@")
  fi
  python3 "$CRAPSH_PY" fill "${args[@]}"
}

plan-sh() {
  local -a args=()
  if (( $# > 0 )); then
    args+=("$@")
  fi
  python3 "$CRAPSH_PY" plan-sh "${args[@]}"
}

planedit() {
  local -a args=()
  if (( $# > 0 )); then
    args+=("$@")
  fi
  python3 "$CRAPSH_PY" planedit "${args[@]}"
}

planline() {
  local -a args=()
  if (( $# > 0 )); then
    args+=("$@")
  fi
  python3 "$CRAPSH_PY" planline "${args[@]}"
}

tui() {
  _crapsh_tui_widget "$@"
}

# Autopilot wrappers
autopilot-run() {
  local -a args=()
  if (( $# > 0 )); then
    args+=("$@")
  fi
  python3 "$CRAPSH_PY" autopilot-run "${args[@]}"
}

autopilot-next() {
  local -a args=()
  if (( $# > 0 )); then
    args+=("$@")
  fi
  python3 "$CRAPSH_PY" autopilot-next "${args[@]}"
}

autopilot-allow() {
  local -a args=()
  if (( $# > 0 )); then
    args+=("$@")
  fi
  python3 "$CRAPSH_PY" autopilot-allow "${args[@]}"
}

autopilot-backup() {
  local -a args=()
  if (( $# > 0 )); then
    args+=("$@")
  fi
  python3 "$CRAPSH_PY" autopilot-backup "${args[@]}"
}

autopilot-report() {
  local -a args=()
  if (( $# > 0 )); then
    args+=("$@")
  fi
  python3 "$CRAPSH_PY" autopilot-report "${args[@]}"
}

# Prepend _crapsh_precmd so $? is captured before prompt themes run
precmd_functions=(_crapsh_precmd ${precmd_functions:#_crapsh_precmd})
precmd_functions=(${precmd_functions:#_crapsh_context_precmd} _crapsh_context_precmd)
add-zsh-hook preexec _crapsh_preexec

zle -N zle-line-init
zle -N zle-line-finish
zle -N _crapsh_accept_line
bindkey -M main "^M" _crapsh_accept_line
bindkey -M emacs "^M" _crapsh_accept_line
bindkey -M viins "^M" _crapsh_accept_line
zle -N _crapsh_tui_widget
zle -N _crapsh_complete_widget
zle -N _crapsh_autopilot_widget
zle -N _crapsh_interrupt_widget
bindkey -M main "^C" _crapsh_interrupt_widget
bindkey -M emacs "^C" _crapsh_interrupt_widget
bindkey -M viins "^C" _crapsh_interrupt_widget
bindkey -M vicmd "^C" _crapsh_interrupt_widget
bindkey "$CRAPSH_TUI_KEY" _crapsh_tui_widget
bindkey "$CRAPSH_COMPLETE_KEY" _crapsh_complete_widget
bindkey "$CRAPSH_AUTOPILOT_KEY" _crapsh_autopilot_widget
bindkey -M main "$CRAPSH_COMPLETE_KEY" _crapsh_complete_widget
bindkey -M emacs "$CRAPSH_COMPLETE_KEY" _crapsh_complete_widget
bindkey -M viins "$CRAPSH_COMPLETE_KEY" _crapsh_complete_widget
bindkey -M vicmd "$CRAPSH_COMPLETE_KEY" _crapsh_complete_widget
bindkey -M main "$CRAPSH_AUTOPILOT_KEY" _crapsh_autopilot_widget
bindkey -M emacs "$CRAPSH_AUTOPILOT_KEY" _crapsh_autopilot_widget
bindkey -M viins "$CRAPSH_AUTOPILOT_KEY" _crapsh_autopilot_widget
bindkey -M vicmd "$CRAPSH_AUTOPILOT_KEY" _crapsh_autopilot_widget

# VS Code/xterm Ctrl+Arrow sequences.
bindkey -M main "^[[1;5D" backward-word
bindkey -M main "^[[1;5C" forward-word
bindkey -M emacs "^[[1;5D" backward-word
bindkey -M emacs "^[[1;5C" forward-word
bindkey -M viins "^[[1;5D" backward-word
bindkey -M viins "^[[1;5C" forward-word

# Reliable key-chord fallbacks for terminals that consume/unbind function keys.
bindkey -M main "$CRAPSH_TUI_CHORD" _crapsh_tui_widget
bindkey -M main "$CRAPSH_COMPLETE_CHORD" _crapsh_complete_widget
bindkey -M emacs "$CRAPSH_TUI_CHORD" _crapsh_tui_widget
bindkey -M emacs "$CRAPSH_COMPLETE_CHORD" _crapsh_complete_widget
