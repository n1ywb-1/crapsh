# crapsh User Guide

`crapsh` is a local Zsh assistant for Lemur's OpenAI-compatible
`ik_llama.cpp` endpoint. It does not route requests across a cluster.

```zsh
jeff@jeff-Lemur-Pro ~/crapsh % git push upstream                                                                          ctx=155/32768
fatal: The current branch master has no upstream branch.
To push the current branch and set the remote as upstream, use

    git push --set-upstream upstream master

To have this happen automatically for branches without a tracking
upstream, see 'push.autoSetupRemote' in 'git help config'.

[crapsh] The current branch 'master' has no upstream tracking branch set. Use --set-upstream to push and set the remote 'upstream' as the tracking branch for 'master'. -> git push --set-upstream upstream master
```

## Requirements

- Zsh
- Python 3
- rsync
- Bubblewrap (`bwrap`) for explicit autopilot execution
- Lemur `llama-server` at `http://127.0.0.1:8080`
- Optional: `fzf`

## Start Zsh

Enter Zsh and source the plugin:

```sh
exec zsh
source /path/to/crapsh/crapsh.zsh
```

The plugin is also sourced from `~/.zshrc`.
The launcher keeps global Zsh initialization enabled so terminfo key bindings
and application-cursor mode match a normal interactive Zsh session.
Sourcing the plugin always enables Crapsh's interactive features. To opt out,
use a different shell configuration that does not source `crapsh.zsh`.

## Quick reference

| Command | Purpose |
| --- | --- |
| `change-review [--staged\|--working\|--from COMMIT\|--menu] [--request TEXT] [file...]` | Review bounded staged/working/commit changes or named text files without editing |
| `ask "question"` | Answer a shell/repository question; may offer read-only command choices |
| `qa [file...]` | Run local quality checks and findings across named files or piped text |
| `plan ["title"]` | Open the natural-language shell-plan editor |
| `gen "prompt"` | Generate source or a clarification question without executing it |
| `maybe "question"` | Ask the purpose-built System One model a yes/no decision |
| `risk "operation"` | Classify an operation as read-only, mutating, destructive, or unclear |
| `triage "request"` | Classify request intent |
| `memory search "query"` | Search private persistent local memory |
| `memory list` | List recent memory |
| `memory show ID` | Inspect one memory event |
| `memory forget ID --reason TEXT` | Tombstone one memory event |
| `memory clear --workspace "$PWD" --reason TEXT` | Tombstone one workspace's memory |
| `memory status` | Show memory database status |
| `memory audit --dry-run` | Audit memory without mutation |
| `autopilot "goal"` | Run one explicit Bubblewrap-backed agent loop |
| `autopilot allow "exact command"` | Persistently allow one exact autopilot command |
| `autopilot deny "exact command"` | Remove one exact allow entry |
| `autopilot allow --show` | List exact allowed commands |
| `autopilot allow --clear` | Clear exact allowed commands |
| `sf command` | Run a command through the output/context firewall |
| `model` | Select a verified local model profile |
| `ikllama-start [profile]` | Start a verified local profile |
| `ikllama-stop` | Stop the active local profile |
| `ikllama-status` | Show local profile status |

Default keybindings:

| Key | Purpose |
| --- | --- |
| `Ctrl+G` | Open the next-action menu |
| `Shift+Tab` | Complete the current ZLE buffer |
| `Ctrl+X,A` | Start autopilot using the current buffer as the goal |
| `Ctrl+C` | Cancel active inference or autopilot countdown |

Pipe aliases add an interactive AI command to piped text:

```sh
git diff | change-review
git diff --cached | change-review --staged "review security"
cat src/file.py | qa
rg "TODO" src/ | plan "triage these matches"
```

## Local configuration

The launcher reads `start_crapsh.ini` from the repository checkout:

```ini
url = http://127.0.0.1:8080
model = qwen4-swift-iq4-xs
timeout = 300
api_mode = openai
completion_model =
plan_model =
summarize_model =
summarize_url =
fix_model =
ask_model =
gen_model =
review_model =
system1_url = http://127.0.0.1:8083
system1_model =
warm_on_start = true
warm_timeout = 30
memory = true
memory_db = ~/.local/state/crapsh/memory.sqlite3
memory_max_results = 3
memory_max_chars = 2000
autopilot_delay = 5
autopilot_max_steps = 50
autopilot_timeout = 3600
autopilot_max_failures = 3
autopilot_risk_threshold = 0.75
autopilot_reasoning = true
autopilot_max_tokens = 1024
autopilot_reasoning_stream = true
autopilot_backup = true
autopilot_backup_dir = ~/.local/state/crapsh/autopilot-backups
autopilot_allowlist = ~/.local/state/crapsh/autopilot.allow.json
autopilot_key = ^Xa
plan_after_command = false
sf_after_command = false
idle_plan = false
idle_timeout = 120
```

Feature model overrides are optional. If set, they select the local model for
one feature:

- `completion_model`: partial command completion
- `plan_model`: next-action planning
- `summarize_model`: log digestion
- `fix_model`: failed-command diagnosis
- `ask_model`: shell-context questions
- `gen_model`: one-shot code generation
- `review_model`: dedicated change review
- `system1_model`: purpose-built System One yes/no decisions

To enable every automatic Crapsh behavior while keeping autopilot manual:

```sh
./start_crapsh_heavy.py
```

The dedicated launcher is equivalent to passing
`profiles/all-automatics.ini` and accepts the same flags as
`start_crapsh.py`; explicit later overrides still take precedence.

This profile enables post-command planning, automatic output summaries, idle
planning, model warmup, persistent memory, and the context gauge. Autopilot is
never started by launcher configuration; it remains available only when
explicitly invoked.

Environment variables override the INI:

```sh
export CRAPSH_URL=http://127.0.0.1:8080
export CRAPSH_MODEL=qwen4-swift-iq4-xs
export CRAPSH_TIMEOUT=300
export CRAPSH_API_MODE=openai
export CRAPSH_COMPLETION_MODEL=qwen-coder
export CRAPSH_PLAN_MODEL=qwen-plan
export CRAPSH_SUMMARIZE_MODEL=aion-instruct-2.3b
export CRAPSH_SUMMARIZE_URL=http://127.0.0.1:8082
export CRAPSH_FIX_MODEL=qwen-fix
export CRAPSH_ASK_MODEL=qwen-ask
export CRAPSH_GEN_MODEL=qwen-gen
export CRAPSH_REVIEW_MODEL=qwen-review
export CRAPSH_SYSTEM1_URL=http://127.0.0.1:8083
export CRAPSH_SYSTEM1_MODEL=julia1
export CRAPSH_MENU_MAX_TOKENS=512
export CRAPSH_WARM_ON_START=1
export CRAPSH_WARM_TIMEOUT=30
export CRAPSH_MEMORY=1
export CRAPSH_MEMORY_DB=~/.local/state/crapsh/memory.sqlite3
export CRAPSH_MEMORY_MAX_RESULTS=3
export CRAPSH_MEMORY_MAX_CHARS=2000
export CRAPSH_AUTOPILOT_DELAY=5
export CRAPSH_AUTOPILOT_MAX_STEPS=50
export CRAPSH_AUTOPILOT_TIMEOUT=3600
export CRAPSH_AUTOPILOT_MAX_FAILURES=3
export CRAPSH_AUTOPILOT_RISK_THRESHOLD=0.75
export CRAPSH_AUTOPILOT_REASONING=1
export CRAPSH_AUTOPILOT_MAX_TOKENS=1024
export CRAPSH_AUTOPILOT_REASONING_STREAM=1
export CRAPSH_AUTOPILOT_BACKUP=1
export CRAPSH_AUTOPILOT_BACKUP_DIR=~/.local/state/crapsh/autopilot-backups
export CRAPSH_AUTOPILOT_ALLOWLIST=~/.local/state/crapsh/autopilot.allow.json
export CRAPSH_AUTOPILOT_KEY='^Xa'
```

`CRAPSH_MENU_MAX_TOKENS` bounds next-action and ask-menu generation. It must
be an integer from 16 through 512. The default is 512. Live 35B Lemur tests
showed lower token bounds could truncate menu JSON; `.gitignore` and richer
typed command-intent paths use the larger headroom.

`CRAPSH_WARM_ON_START=1` sends one tiny background chat probe when the
`start_crapsh.py` launcher starts Zsh. It is not retriggered merely because
the plugin is sourced by an additional Zsh process. Set it to `0` to disable.
`CRAPSH_WARM_TIMEOUT` bounds the probe timeout in seconds.

`CRAPSH_MEMORY` enables persistent local memory. It is private to the machine
and stored in `CRAPSH_MEMORY_DB`; the default is
`~/.local/state/crapsh/memory.sqlite3`. `CRAPSH_MEMORY_MAX_RESULTS` and
`CRAPSH_MEMORY_MAX_CHARS` bound retrieved context to three records and 2,000
characters by default. The launcher uses these defaults, and direct plugin
sourcing enables memory unless `CRAPSH_MEMORY=0` is set.

Autopilot is an explicit foreground operation, not a shell or AI mode.
Crapsh's normal interactive AI features remain available whenever the plugin
is sourced. Autopilot is never started by launcher configuration alone.

`CRAPSH_AUTOPILOT_DELAY` is the visible cancellable countdown before each
action. `CRAPSH_AUTOPILOT_MAX_STEPS` and `CRAPSH_AUTOPILOT_TIMEOUT` bound the
run, while `CRAPSH_AUTOPILOT_MAX_FAILURES` sets the consecutive strike limit.
`CRAPSH_AUTOPILOT_RISK_THRESHOLD` is the minimum System One probability
required for a read-only or mutating action. `CRAPSH_AUTOPILOT_KEY` is the
ZLE key that treats the current buffer as an autopilot goal.
`CRAPSH_AUTOPILOT_REASONING` enables Qwen's thinking template for autopilot
only. The default is on. `CRAPSH_AUTOPILOT_MAX_TOKENS` bounds the combined
hidden reasoning and final JSON output to 1024 tokens per step by default.
Only the final JSON action is retained; hidden `reasoning_content` is never
fed into the next prompt, so it consumes temporary per-request KV capacity but
does not accumulate as autopilot conversation history.
Set `CRAPSH_AUTOPILOT_REASONING_STREAM=0` or pass
`--no-stream-autopilot-reasoning` to keep reasoning hidden. The default streams
reasoning text to `/dev/tty` while the model is planning.
Prefill keeps the animated planning spinner. The first reasoning chunk
clears that spinner and continues above the normal prompt/countdown output.
`CRAPSH_AUTOPILOT_BACKUP` enables the default pre-run workspace backup and
`CRAPSH_AUTOPILOT_BACKUP_DIR` selects its owner-private durable location.
Backups are retained until explicitly removed.

Set `CRAPSH_SUMMARIZE_MODEL` or another feature override only to an exact
lifecycle alias that is already loaded and verified. Aion is a separate
text/summarization endpoint, not a replacement for the Qwen4 general model.
The model switch is explicit; crapsh does not hot-swap server weights.

## Launcher

Dry-run:

```sh
python3 ./start_crapsh.py --dry-run
```

Start Zsh:

```sh
python3 ./start_crapsh.py
```

Enable optional modes:

```sh
python3 ./start_crapsh.py \
  --plan-after-command \
  --sf-after-command \
  --idle-plan \
  --idle-timeout 120 \
  --memory \
  --memory-max-results 3 \
  --memory-max-chars 2000 \
  --autopilot-delay 5 \
  --autopilot-max-steps 50 \
  --autopilot-reasoning \
  --autopilot-max-tokens 1024 \
  --autopilot-backup \
  --autopilot-backup-dir ~/.local/state/crapsh/autopilot-backups
```

## Features

### Persistent local memory

Crapsh automatically saves bounded, structured summaries of completed AI
interactions. It does not store raw chat transcripts, hidden reasoning,
piped file contents, raw build logs, generated source, or shell command output.
The SQLite/FTS5 store contains provenance, workspace, time, feature, outcome,
short tags, and relevant file paths. Before relevant requests, Crapsh retrieves
up to three records and labels them as untrusted historical context; retrieved
commands are never executed automatically.

Search current-workspace and user-wide memory from Zsh:

```sh
memory search "incremental backup"
memory list
memory status
memory show 42
memory forget 42 --reason "decision was superseded"
memory clear --workspace "$PWD" --reason "reset project memory"
memory clear --workspace "$PWD" --reason "preview reset" --dry-run
memory audit --dry-run
```

`search` and `list` automatically use the current workspace from the Zsh
alias. Records from other workspaces are excluded except explicitly user-wide
memory. `forget` does not erase history: it marks the event inactive and adds
an inspectable correction.

Crapvim CodeCompanion uses the same store. Chat, inline-edit, command, and
menu completion summaries can be captured, and selected relevant summaries are
injected into later CodeCompanion requests. Use:

```vim
:CrapvimMemory incremental backup
```

Minuet FIM, raw streaming chunks, and unselected menus are excluded. No raw
editor buffer is scraped or indexed. Database writes are owner-only and
WAL-enabled; high-confidence private-key, credential URL, authorization,
cookie, and token patterns are rejected before storage.

### `model`

Open an `fzf` list of verified local ik_llama lifecycle profiles:

```sh
model
```

crapsh discovers profiles from
`~/.config/crapsh/ikllama-lifecycle*.ini`, checks their GGUF files,
and reads `/v1/models` to mark the currently loaded alias. The active profile
is shown with `*`; missing model files are shown as `[missing GGUF]`.

ik_llama exposes only the model loaded when the server starts. It does not
hot-swap models. Selecting another verified profile queues, but does not run,
the exact systemd activation command. Lemur runs the default profile as a
systemd template service for `nobody:nogroup`. Direct administration is
available to the `ikllama-admin` Unix group without a password:

```sh
ikllama-status
ikllama-start qwen35-9b-q4km
ikllama-stop
```

Omitting the argument to `ikllama-start` starts the Qwen4 default profile
`qwen4-swift-iq4-xs`. Aion remains available as a separate
`aion-instruct-2.3b` profile on its own endpoint.
Selecting a profile from `model` queues the root-owned
`/usr/local/sbin/ikllamaactivate` helper without `sudo` or an interactive
password:

```sh
/usr/local/sbin/ikllamaactivate \
  --profile qwen35-9b-q4km \
  --execute
```

The helper stops all known ik_llama template instances and starts only the
selected profile. A new login session is required after first-time group
membership is added. Override discovery paths with:

- `CRAPSH_IKLLAMA_CONFIG_DIR`
- `CRAPSH_IKLLAMA_LIFECYCLE`

### `ask`

Ask for a command in natural language, or ask a shell-context question:

```sh
ask "how do I set an upstream for this branch?"
```

Pipe file or command context into `ask`:

```sh
cat somefile | ask "what is in this file?"
rg "TODO" src/ | ask "summarize these matches"
```

The space after `|` is optional:

```sh
cat somefile |ask "what is in this file?"
rg "TODO" src/ |plan "triage these matches"
git diff |qa
```

Piped text is bounded, added to the current request, and retained with the
owner-only per-Zsh ask transcript. The piped text is not executed.

Treat `ask` as a natural-language shell command: the model should prioritize
safe, concrete commands for imperative requests, with a brief explanation. For
questions about files, services, or system state that are not present in the
provided context, the model suggests inspection commands rather than guessing.
This includes translating natural-language search intent into correctly quoted
`rg`, `grep`, or `find` commands.
`ask` receives the current directory, Git status, recent shell history, last
command and exit status, and the last combined-output tail. The answer is
printed first. If the response includes shell commands, crapsh opens the
`fzf` menu (or lists the entries when `fzf` is unavailable) and queues the
selected command into the next prompt without executing it.

Each Zsh process maintains its own rolling transcript of the last four ask
turns, capped at 8,000 characters. Generated commands are retained as part of
those turns. Start a fresh conversation with:

```sh
ask --reset
```

The transcript is stored as an owner-only file under `CRAPSH_STATE_DIR`; it is
not a server-side chat session.

Use `CRAPSH_ASK_MODEL` or `ask_model` in `start_crapsh.ini` to override the
model for this feature.

### `gen`

Generate source code or a concise clarification question from a one-shot prompt:

```sh
gen "write a Python function that adds two integers"
cat existing.py | gen "implement the missing add function"
```

Piped text is bounded and passed as additional context. `gen` prints only
generated code or clarification text; it does not present a command menu,
queue shell commands, or ask the user to run the generated code.
It also receives the current shell session context: CWD, Git status, recent
Zsh history, the last command and exit status, the last combined-output tail,
and a bounded private transcript of recent `gen` turns in the Zsh process.

The space after `|` is optional:

```sh
cat existing.py |gen "implement the missing add function"
```

Use `CRAPSH_GEN_MODEL` or `gen_model` in `start_crapsh.ini` to override the
model for this feature.

### `maybe`

Ask one yes/no question through a purpose-built ik_llama.cpp System One
server:

```sh
maybe "is this operation read-only?"
git diff | maybe "does this change production files?"
```

The output is a compact probability:

```text
maybe: yes=82% no=18%
```

`maybe` does not print or queue shell commands and does not execute anything.
Piped context is bounded and sent as additional state. It also receives the
current shell session context: CWD, Git status, recent Zsh history, the last
command and exit status, the last combined-output tail, and the last few
`maybe` turns stored privately for the Zsh process.

The default endpoint is `http://127.0.0.1:8083`. Configure it with
`CRAPSH_SYSTEM1_URL`, or set `system1_url` in `start_crapsh.ini`. A purpose-
built decision model is required: an ordinary chat GGUF is not a System One
model. Set `CRAPSH_SYSTEM1_MODEL` or `system1_model` only when the server
requires an explicit model alias.

The space after `|` is optional:

```sh
git diff |maybe "does this modify files?"
```

If the endpoint is stopped or unavailable, `maybe` reports the failure and
does not fall back to chat generation.

### `risk`

Classify an operation as read-only, mutating, destructive, or unclear through
the purpose-built System One server:

```sh
risk "delete the build directory"
git diff | risk "classify this operation"
```

The output includes the top classification and every probability:

```text
risk: destructive  destructive=91%  mutating=5%  read_only=2%  unclear=2%
```

`risk` does not execute, queue, or present shell actions. Piped context and
session context are bounded and sent as additional state. It uses the same
loopback System One configuration as `maybe`.

The space after `|` is optional:

```sh
git diff |risk "classify this operation"
```

### `triage`

Classify a request by primary intent through the purpose-built System One
server:

```sh
triage "find TODO comments"
rg "TODO" src/ | triage "what kind of task is this?"
```

The output includes the top intent and every probability:

```text
triage: file_search  file_search=88%  qa=5%  shell_command=3%  plan=2%  code_generation=1%  explanation=1%
```

`triage` does not execute, route, queue, or present shell actions. Piped context
and session context are bounded and sent as additional state.

The space after `|` is optional:

```sh
rg "TODO" src/ |triage "what kind of task is this?"
```

### `change-review`

Review the latest bounded code changes without editing them:

```sh
change-review
change-review --staged
change-review --working
change-review --from HEAD~3
change-review --menu
change-review --from HEAD~3
change-review --menu
change-review --staged "review security and error handling"
git diff --cached | change-review
change-review --file src/api.py --request "review this file"
```

With no diff scope, `change-review` prefers staged changes when present and
falls back to the working diff. `--staged` and `--working` make the scope
explicit. `--file` can name text files for a bounded file-oriented review,
while piped text is used directly as the review context.
Use `--from COMMIT` to review that commit through `HEAD`; `--from HEAD` reviews
the latest commit. `--menu` opens `fzf` with Working tree (dirty), Staged
changes, the latest commit, and recent Git log commits. The menu is available
only when `fzf` is installed.
Use `--from COMMIT` to review changes from that commit through `HEAD`. It
reviews the starting commit and later commits; `--from HEAD` reviews the latest
commit. `--menu` opens `fzf` with working changes, staged changes, the latest
commit, and recent Git log commits.

The result is a summary plus severity/file/line findings and safe corrective
guidance. It does not edit files and does not present or execute shell actions.

### `qa`

Run read-only quality assurance across named files and optional piped context:

```sh
qa src/main.py tests/test_main.py
cat README.md | qa
git diff --stat | qa
git diff | qa
```

The space after `|` is optional for `qa`, `ask`, `gen`, `maybe`, `risk`, `triage`, and `plan`.

`qa` resolves each file relative to the current directory, reads it with a
bounded file-context limit, and combines it with piped stdin. Any text file is
accepted regardless of extension. Common formats get optional deterministic
checks (Python compilation, JSON/TOML/INI parsing, Zsh syntax, and ShellCheck
for shell scripts), while unknown formats are reviewed as text. Binary or
NUL-containing files are identified explicitly and not guessed.

The result is printed as a summary plus severity/file/line findings and
suggested read-only actions. `qa` never edits files or executes generated
commands. Missing, unreadable, binary, oversized, or directory inputs are
reported explicitly instead of guessed.

### `plan`

Open a Neovim natural-language shell-script editor:

```sh
plan
plan "list large files"
```

Pipe context into `plan` to generate a natural-language plan first:

```sh
cat somefile | plan "review this file"
rg "TODO" src/ | plan "triage these matches"
```

The plan title and generated natural-language steps open in the left Neovim
pane. The normal line-translation queue fills the shell-command pane.

Any arguments passed to `plan` become a comment on the first line in both
panes. Lines beginning with `#` (including indented comments) are copied to
the command pane without translation or inference. With no arguments, line
one starts as an empty `# ` title for the script.

Type one natural-language step per line. Press Enter to queue that line and
continue writing the next step immediately. If a line is edited, the new
revision is queued automatically after a short pause. Translations run in
order through Neovim background jobs, with a spinner and queue count in the
right-window title, while natural-language text remains editable on the left
and shell commands appear on the right. The existing Neovim CodeCompanion and
local-AI configuration remains available for edits.

Each translation receives the script title and up to five preceding plus five
trailing natural-language lines with any current translated commands. The
current line is kept separate, so surrounding steps can remain coherent
without sending an unbounded script to the model.

Editing a line immediately cancels its queued or running translation and
invalidates the old command. The new revision is queued only after the cursor
moves off that line. If the line is changed again before moving away, the
old revision is discarded and no duplicate job is queued. Stale translations
are ignored. No command is executed while translating or editing.

- `Ctrl+S`: save the translated script to a path
- `F2`: review and approve execution
- `F3`: review and start the script with sandboxed Crapsh autopilot
- `:qa` or `<leader>pc`: cancel

Saved and approved scripts contain natural-language progress lines as
properly quoted `printf '%s\\n' '...'` statements before their generated
commands. This makes the script report what it is doing while it runs.
Before save or execution, the complete generated script is passed to
ShellCheck. A missing or failing ShellCheck check blocks save/run and reports
the diagnostics so the plan or commands can be corrected first.

All normal Neovim navigation, edits, and configured AI features remain
available. Planner mouse input is enabled, with startup terminal capability
setup that prevents raw SGR mouse sequences from entering the buffers. The
two panes remain vertically split and rebalance on resize; shortcut help stays
visible in the natural-language pane title.
Pressing `:q`, `Leader-pc`, or closing the Neovim session cancels timers and
active translation jobs before the window handles are closed, so no callback
loops or invalid-window redraws follow exit.
Pressing `:q` or `<leader>pc` cancels timers and active inference jobs before
Neovim closes, preventing delayed redraws or callback loops after exit.
The crapsh plugin preserves Zsh's `smkx`/`rmkx` application-cursor handshake,
which is required for Mint Terminal and xterm-style arrow/mouse sequences to be
decoded instead of printed.
Mouse reporting is click-only: Neovim keeps normal click support, but all-motion
and drag tracking are disabled. Pressed-state and drag events are not written
into the natural-language buffer.

The interactive `plan`, `ask`, `gen`, `maybe`, `risk`, `triage`, and `model` commands bypass crapsh output
capture entirely. This keeps Neovim/fzf attached to the real terminal and
prevents automatic post-command inference from treating the TUI invocation as
an ordinary shell command.

Crapsh also bypasses output capture whenever stdin, stdout, and stderr are all
TTY devices. This is general terminal-TTY protection, not a list of known
program names: `view`, `less`, Neovim, `fzf`, pagers, editors, and other
terminal programs retain their real stdin/stdout/stderr so they can detect the
terminal correctly. Capture remains available for ordinary output and for
non-TTY/pipeline contexts. The `sf` command keeps its own explicit output
capture behavior.

Saved scripts and approved temporary runs use Zsh. An `F2` run requires
explicit confirmation. `F3` requires the same translation and ShellCheck
gates, then hands the script to the explicit autopilot loop. Run/save are
blocked until every nonblank line has a current successful translation.

### Automatic failed-command suggestions

Commands that are not denylisted capture stdout/stderr. When a command fails,
crapsh suggests a replacement command but does not execute it.

### `sf`

Run a command through the context firewall:

```sh
sf make -j8
```

The command's combined output is retained under `/tmp/crapsh/output.$$`.
The original exit status is preserved.

Set `CRAPSH_SF_AFTER_COMMAND=1` or
`sf_after_command = true` to summarize failures or logs longer than 100 lines
after every capturable command.

Summaries use `summarize_model` through the existing Lemur
OpenAI-compatible endpoint. If that alias is an Aion profile, Aion performs
only the text digest. It does not replace Swift Qwen4 for shell repair,
command generation, source QA, or failed-command diagnosis.

The Unix exit code is authoritative:

- exit code `0` reports `status=pass`;
- a nonzero exit reports `status=fail` and never calls the outcome classifier;
- no exit code reports `status=unknown` unless evidence classifies it
  further.

If a zero exit or missing exit code has contradictory failure text, crapsh
optionally asks the purpose-built System One endpoint whether the evidence
supports success. The classifier receives both the text summary and a bounded
raw tail. Its probability is mapped to `pass`, `fail`, or `unclear`:
`>=75%` pass, `<=25%` fail, and values between 25% and 75% unclear. A classifier
failure also produces `unclear` instead of silently converting contradictory
evidence to pass.

### `autopilot`

Start an explicit foreground agent loop with a goal:

```sh
autopilot "make the focused parser tests pass"
```

Autopilot backs up the complete current workspace before its first model call.
For a Git repository, it creates an independent local clone without hardlinks,
initializes the clone's index from `HEAD`, and copies the current tracked,
modified, ignored, and untracked files over the checked-out contents. This
preserves a standalone recovery copy even when the original is a submodule or
linked worktree. Later snapshots use local `rsync --link-dest` so unchanged
files and unchanged Git metadata are hardlinked to the previous snapshot,
while changed files become independent copies. Hardlinks exist only between
private backup snapshots, never with the original workspace. A different
`latest` snapshot is retained for every workspace path.

If backup creation fails, autopilot starts no model request and executes no
action. The first snapshot prints `Backup (full)`; later snapshots print
`Backup (incremental)`.

The backup directory is mode `0700`. The default is
`~/.local/state/crapsh/autopilot-backups`, outside the repository and below the
owner's persistent local state. Backups are never removed automatically. Use
the configured `--no-autopilot-backup` launcher option or
`autopilot --no-backup` for a one-off exception.

Alternatively, type a natural-language goal into the ZLE buffer and press
`Ctrl+X,A`. The buffer version starts the same explicit operation without
executing the text as a normal shell command.

Run a saved or planner-generated script through the same path:

```sh
autopilot --script /path/to/translated-plan.zsh \
  "complete and verify this repair"
```

In the `plan` Neovim editor, `F3` provides the equivalent handoff for the
current translated script.

Repeatedly blocked but genuinely safe commands can be approved exactly:

```sh
autopilot allow "git diff --cached"
autopilot allow --show
autopilot deny "git diff --cached"
autopilot allow --clear
```

Allow entries are exact, persistent, owner-only JSON state at
`~/.local/state/crapsh/autopilot.allow.json` by default. They cannot approve
commands matching the destructive, privileged, remote, package, disk, or other
deterministically denied policy. They bypass Kev uncertainty only for the exact
approved command.

For every step, Crapsh:

1. asks Qwen, with thinking enabled by default, for exactly one action or a
   terminal `done`/`blocked` result;
2. runs deterministic deny checks and asks Kev to classify the action;
3. accepts only confident `read_only` or `mutating` actions;
4. prints the action and reason, then waits five seconds by default;
5. executes the action through `sf` inside Bubblewrap;
6. feeds the exit status and bounded output into the next prediction;
7. compares the final workspace to the backup and prints a change report.

Press `Ctrl+C` during planning, the countdown, or an active action to cancel.
The loop also stops when the model reports the goal complete, a step/time
limit is reached, or three consecutive commands are blocked or fail. A
successful command resets the strike count. Repeating a command that just
failed consumes another strike without executing it again.

Each autopilot planning turn prints a timestamp and live context gauge, then
an optional plain-language plan with the next proposed action. The plan is
model-generated working state, not a separate executable todo engine; the
model reports `done` explicitly, and step/time/cancellation/three-strike
guards remain authoritative stop conditions.

When Kev or deterministic policy blocks a proposed action, Crapsh prints the
reason and the proposed command as `Proposed (not executed)`. This makes the
three-strike stop explainable without weakening the execution boundary.

The change report includes added, modified, and removed non-Git paths,
including untracked files. Crapsh prints a bounded summary at the end of every
run, including cancelled and three-strike exits, and saves the complete report
as `change-report.json` beside the corresponding backup. The backup path is
printed when it is created, so the original workspace can be restored or
compared without guessing.

Autopilot fails closed when Bubblewrap is unavailable. Its subprocess has no
network namespace access and a scrubbed environment. The system tools and
configuration it needs are read-only, unrelated home and temporary content is
hidden, and only the current workspace is writable. This contains ordinary
project changes; for submodules and linked worktrees, Crapsh also mounts only
the resolved Git administrative directories needed by Git itself. It is not a
transactional filesystem. Deterministic policy still rejects privileged
commands, remote transfers, package installation, service or disk
administration, broad deletion, Git history rewriting, and other high-impact
operations before execution. Autopilot refuses to use `/`, the entire home
directory, or another broad ancestor of the home directory as the writable
workspace.

Kev remains the semantic risk check, but a narrow deterministic allowlist
covers ordinary read-only inspection and bounded local test/type-check
commands when Kev is uncertain. This fallback is used only when Kev does not
choose `destructive`, its destructive probability stays below the complement
of the configured threshold, and every command line matches the allowlist.
Complex and unknown commands still fail closed.

No normal planner menu, `Ctrl+G` selection, `ask` action, idle plan, or
plan-after-command behavior executes a command. The `autopilot` command and
the dedicated buffer widget are the only interfaces that enter this loop.
Reasoning is scoped to autopilot; normal `ask`, planner-menu, completion, and
generation requests retain their existing output budgets and settings.

### Next-action planner

Press `Ctrl+G`, or use:

```sh
python3 ./crapsh.py tui \
  --cwd "$PWD" \
  --last-cmd 'make' \
  --exit-code 2 \
  --git-status "$(git status -s)"
```

The planner receives:

- active command intent from the current ZLE buffer, when nonempty
- current directory
- last command
- last exit code
- Git status
- last 10 shell-history entries
- 40-line tail of the last combined stdout/stderr output
- latest saved digest

For direct command generation, type a concise intent such as
`show staged files` and press `Ctrl+G`. The current buffer is primary
context, while prior command, Git, history, and output context refine the
suggestions. Selecting an item replaces the buffer; it does not execute the
command. If the buffer is blank, `Ctrl+G` keeps the existing history-based
next-action behavior.

The Lemur request shows the animated planning status, then the `fzf` menu
opens as a separate foreground interaction. The menu has no fixed timeout:
it remains available until a suggestion is selected or the user returns to
the prompt. Cancelling the menu leaves the command buffer unchanged. Menu
generation produces at most four distinct read-only-or-mutation-safe candidates
in one JSON request; destructive commands are omitted and no candidate executes
automatically. `fzf --select-1 --exit-0` provides a fast path when only one real
candidate remains.

Set `CRAPSH_PLAN_AFTER_COMMAND=1` or
`plan_after_command = true` to print a short plan after every command.
This is opt-in and sequential.

Pressing Enter on a blank or whitespace-only prompt is ignored before capture
or inference setup. It does not run failed-command, summary, or planning
requests.

### Idle-plan mode

Set `CRAPSH_IDLE_PLAN=1` and `CRAPSH_IDLE_TIMEOUT=120` to generate suggestions
after the shell has been idle for 120 seconds.

An explicitly enabled idle-plan timer is the exception: it may request
suggestions after the idle interval without an Enter submission.

- Idle mode prints suggestions only; it never executes commands.
- Typing cancels a pending idle plan.
- `Ctrl+C` cancels active planner/completion inference and closes its Lemur
  HTTP request. The shell falls back to a termination signal if needed.
- Plan-after-command and idle-plan may be enabled separately.

While a planner or completion request is running, Zsh shows an animated
braille status line and resets the terminal cursor afterward. Background
spinner/subprocess work is monitored without Zsh job-completion noise. A
successful planner or completion result is returned to the active command
buffer; failures are displayed, and cancellations leave the buffer unchanged.

### Command completion

Default key bindings:

- Shift-Tab: complete the current buffer
- Ctrl+G: open the next-action planner
- Ctrl+X, A: start autopilot with the current buffer as the goal
- Ctrl+X, then G: planner fallback
- Ctrl+X, then C: completion fallback

The completion key and chords are configurable.

Completion can fill named blanks in a command:

```sh
scp {{source_file}} {{destination}}
curl "{{api_host}}/v1/items" -o "<output_file>"
```

Prefer `{{field}}` because it is safe without shell quoting. Use `<field>` only
inside a quoted string because unquoted angle brackets are shell redirection.
Placeholder completion preserves the rest of the command and uses the current
directory and prompt context to infer values. If a value cannot be inferred
safely, the placeholder remains unresolved and the current buffer is not
changed.

### Context gauge

Show Lemur's live KV-cache usage:

```sh
python3 ./crapsh.py context
```

Example:

```text
ctx=512/32768
```

The Zsh prompt can display this gauge by calling the subcommand on each prompt
with a short timeout. The Adam1 prompt is split into two lines: user,
host, directory, and the right-justified gauge occupy the first line; the
editable `%` prompt is on the second line. An existing `RPROMPT` remains
unchanged.

This is the llama.cpp server's current KV-cache occupancy, not the number of
tokens in an `ask` conversation. It can rise while a request is generated,
drop when llama.cpp reuses or clears a slot, and briefly show zero or stale
cached values between prompt refreshes. The per-shell ask transcript is
bounded independently and explicitly resent with each question.

## Future proxy routing metadata

Every request includes:

```json
{
  "routing_hints": {
    "feature": "shell_completion",
    "preferred_target": "lemur",
    "preferred_model": "qwen-coder",
    "local_only": true,
    "context": {}
  }
}
```

HTTP headers also include `X-Crapsh-Feature`,
`X-Crapsh-Preferred-Target`, `X-Crapsh-Preferred-Model`, and
`X-Crapsh-Local-Only`. Future proxies may use these hints without changing
crapsh's shell interface.

## Tests

```sh
cd /path/to/crapsh
python3 -m unittest -v test_crapsh.py
python3 -m mypy --strict crapsh.py planui.py start_crapsh.py start_crapsh_heavy.py test_crapsh.py
python3 tests/native/crapsh_terminal.py
sh tools/test-crapsh-prompt.sh
```

For prompt-theme diagnostics, `zsh tools/render-crapsh-prompt.zsh adam1 2`
traces every `precmd` hook while using isolated temporary state. The reusable
development contract is also saved in
`.github/skills/crapsh-zsh-prompt/SKILL.md`.

## License

Licensed under the [GNU Affero General Public License v3.0](LICENSE).
