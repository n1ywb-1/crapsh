# crapsh Implementation Plan

## Status

crapsh is local-only. All shell AI requests target the Lemur
OpenAI-compatible endpoint configured by `CRAPSH_URL`.

## Active features

- failed-command diagnosis
- `model` TUI for verified ik_llama profile selection and explicit systemd
  activation
- partial command completion
- placeholder-aware completion for `{{field}}` and quoted `<field>`
- `ask` shell-context questions with command-choice menus
- `qa` file and piped-context quality assurance with local syntax/tool findings
- `change-review` staged/working/commit-range diff review with a Git log menu
- piped-context support for `ask` and `plan`
- no-space pipe aliases for `|ask`, `|plan`, and `|qa`
- TTY-aware output capture that bypasses editors, pagers, fzf, and other
  terminal programs generically
- `plan` side-by-side natural-language shell-script editor
- generated plan steps seed normal line translation in the shell pane
- saved/running plans alternate natural-language progress echo lines with commands
- saved/running plans are validated by ShellCheck before mutation
- mirrored, non-translated `#` comment lines
- queued line translation with stale-result rejection
- no translation until cursor leaves a changed line
- cancel and restart queued/running work for the changed line
- line edits invalidate queued/running translations until cursor exit
- active and queued translations restart once per line
- next-action planning
- active ZLE buffer as primary direct command intent for Ctrl+G
- untimed foreground `fzf` selection after one bounded planner inference
- four-candidate deduplicated menu caps for plan and ask choices
- destructive model candidates omitted from menu handoff
- exit-code-aware log summarization
- small-model pass/fail/unclear classification for contradictory or
  missing-exit evidence
- no automatic Swift Qwen4 diagnosis or repair during summarization
- context gauge
- two-line prompt with metadata/context above the editable prompt
- optional plan-after-command mode
- optional sf-after-command mode
- optional idle-plan mode
- blank-command suppression before capture or inference
- animated ZLE waiting status and quiet background subprocess monitoring
- verified planner/completion result handoff to the active ZLE buffer
- Ctrl+C cancellation for active planner and completion subprocesses
- 300-second local inference timeout
- optional per-feature local model overrides
- future-proxy routing hints
- private SQLite/FTS5 persistent local memory
- automatic bounded capture for Crapsh, autopilot, planner, QA, and Crapvim
- automatic provenance-labeled retrieval with workspace and user-wide scope
- memory search/list/show/forget/status/audit commands
- secret rejection, owner-only SQLite, WAL concurrency, and correction tombstones
- explicit foreground autopilot with typed-goal, buffer-goal, and planner-script
  entry
- strict one-action autopilot JSON and terminal done/blocked states
- blocked terminal states print the proposed command explicitly with a
  "not executed" label
- exact persistent autopilot allowlist for `allow`, `deny`, `--show`, and
  `--clear`, never permitting deterministically denied commands
- Qwen thinking enabled only for autopilot, with hidden reasoning discarded
  between steps and a separate 1024-token output cap
- live `/dev/tty` reasoning streaming for autopilot, opt-outable and separate
  from final strict JSON
- timestamp, context gauge, and visible internal plan at every autopilot turn
- deterministic command policy plus Kev read-only/mutating risk gating
- narrow deterministic fallback for Kev-uncertain read-only/local test
  commands, bounded by a low destructive probability
- five-second cancellable action countdown and three-strike failure limits
- automatic owner-private workspace backup before the first autopilot request
- full first backup plus rsync `--link-dest` incremental snapshots
- end-of-run added/modified/removed report compared to the backup
- Bubblewrap execution through `sf`, with isolated network, hidden home state,
  read-only system files, and one writable workspace
- Neovim planner `F3` handoff to sandboxed autopilot

## Routing

The preferred local target is Lemur. There is no fallback fan-out or
worker-shell dependency.

Requests include feature, preferred target/model, local-only status, and shell
context in `routing_hints` and HTTP headers.

## Feature models

Feature model overrides remain optional:

- `CRAPSH_FIX_MODEL`
- `CRAPSH_COMPLETION_MODEL`
- `CRAPSH_PLAN_MODEL`
- `CRAPSH_SUMMARIZE_MODEL`
- `CRAPSH_SUMMARIZE_URL`

When unset, all features use `CRAPSH_MODEL`.

`CRAPSH_SUMMARIZE_MODEL` may point at an explicitly activated Aion profile,
but the alias must be loaded and verified before use. Nonzero exit codes remain
authoritative without any outcome-classifier call. Zero exits are candidate
passes and call the existing System One `maybe` probability only when summary
or raw evidence contains contradiction or failure markers. Missing exit codes
may be classified as pass, fail, or unclear, but cannot be silently promoted
to pass.

## Idle and automatic modes

Automatic modes are off by default:

- `CRAPSH_PLAN_AFTER_COMMAND`
- `CRAPSH_SF_AFTER_COMMAND`
- `CRAPSH_IDLE_PLAN`
- `CRAPSH_IDLE_TIMEOUT`

Automatic suggestions never execute commands. Idle mode cancels on shell
activity and suppresses duplicate requests while one plan is running.

Autopilot is separate from the automatic suggestion flags. It starts only
from the explicit `autopilot` command, its buffer widget, or the planner `F3`
action. It is foreground-only, cancellable, bounded by step/time/strike limits,
and required to execute accepted actions through the Bubblewrap `sf` path.

Persistent memory is separate from prompt/session history. It stores structured
summaries and provenance, never raw transcripts, hidden reasoning, piped
content, or command output. FTS5 is the complete retrieval design for now;
Nomic/vector embeddings are deferred outside this implementation loop.

## Memory configuration

- `CRAPSH_MEMORY`
- `CRAPSH_MEMORY_DB`
- `CRAPSH_MEMORY_MAX_RESULTS`
- `CRAPSH_MEMORY_MAX_CHARS`

The settings follow normal INI/environment/launcher precedence. Memory is
enabled for the launcher and direct plugin sourcing by default, and supports
explicit `--no-memory`/`CRAPSH_MEMORY=0` opt-out.

## Autopilot configuration

- `CRAPSH_AUTOPILOT_DELAY`
- `CRAPSH_AUTOPILOT_MAX_STEPS`
- `CRAPSH_AUTOPILOT_TIMEOUT`
- `CRAPSH_AUTOPILOT_MAX_FAILURES`
- `CRAPSH_AUTOPILOT_RISK_THRESHOLD`
- `CRAPSH_AUTOPILOT_REASONING`
- `CRAPSH_AUTOPILOT_MAX_TOKENS`
- `CRAPSH_AUTOPILOT_BACKUP`
- `CRAPSH_AUTOPILOT_BACKUP_DIR`
- `CRAPSH_AUTOPILOT_KEY`

The settings follow normal INI/environment/launcher-CLI precedence. There is
no `AI_SH_MODE` or global autopilot enable switch.

## Verification

Run:

```sh
cd /path/to/crapsh
python3 -m unittest -v test_memory.py test_crapsh.py test_autopilot.py
python3 -m mypy --strict memory.py autopilot.py crapsh.py planui.py start_crapsh.py
python3 -m mypy --strict test_memory.py test_crapsh.py test_autopilot.py
python3 tests/native/crapsh_terminal.py
zsh -n crapsh.zsh
```
