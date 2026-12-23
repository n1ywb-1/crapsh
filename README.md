# crapsh User Guide

`crapsh` is a Zsh assistant backed by a 3-tier Ollama-compatible cluster.
It provides automatic failed-command diagnostics, command completion,
next-action planning, and summaries of noisy build/test output.

## 1. Requirements

- Zsh
- Python 3
- Optional: `fzf`
- One or more servers that implement Ollama's `POST /api/generate`
  compatibility contract or OpenAI's `POST /v1/chat/completions`
  compatibility contract

The Python implementation uses only the Python standard library.

## 2. Verify the server

crapsh sends a request to:

```text
POST /api/generate
```

with a JSON body similar to:

```json
{
  "model": "MODEL",
  "prompt": "Reply with OK",
  "system": "Follow the request.",
  "stream": false,
  "options": {
    "temperature": 0.1
  }
}
```

Test a server from Zsh or Bash:

```sh
curl -fsS --max-time 30 \
  -H 'Content-Type: application/json' \
  http://SERVER_HOST:SERVER_PORT/api/generate \
  -d '{"model":"MODEL","prompt":"Reply with OK","stream":false}'
```

Replace `SERVER_HOST`, `SERVER_PORT`, and `MODEL`. A `404` response means the
server is not exposing Ollama's `/api/generate`. Set `CRAPSH_T1_API=openai`
for an OpenAI-compatible `/v1/chat/completions` endpoint. The default
`auto` mode tries Ollama first and falls back to OpenAI on `404` or `405`.
llama.cpp `/completion` is not called directly.

## 3. Enter Zsh

Sourcing `crapsh.zsh` does not start Zsh. Enter Zsh first:

```sh
exec zsh
```

Verify that Zsh is running:

```sh
echo "$ZSH_VERSION"
```

For a login shell:

```sh
zsh -l
```

## 3.1. Launch with the local environment

From `/home/jeff/crapsh`, the typed launcher starts Zsh with the verified
Lemur and Ollama2 environment variables:

```sh
python3 /home/jeff/crapsh/start_crapsh.py
```

Print the effective environment and temporary Zsh startup content without
launching Zsh:

```sh
python3 /home/jeff/crapsh/start_crapsh.py --dry-run
```

The launcher reads `/home/jeff/crapsh/start_crapsh.ini` and supports repeatable
additional INI files:

```sh
python3 /home/jeff/crapsh/start_crapsh.py \
  --config /path/to/override.ini
```

Use `--no-user-zshrc` to skip sourcing `/home/jeff/.zshrc`. Standard
environment and CLI overrides include `CRAPSH_T1_URL`, `CRAPSH_T1_MODEL`,
`CRAPSH_T2_URL`, `CRAPSH_T2_MODEL`, `--t1-url`, `--t1-model`, `--t2-url`,
and `--t2-model`.

## 4. Configure cluster access

Set variables before sourcing the plugin:

```sh
export CRAPSH_PY=/home/jeff/crapsh/crapsh.py
export CRAPSH_STATE_DIR=/tmp/crapsh
export AI_SH_MODE=interactive

export CRAPSH_T1_URL=http://127.0.0.1:8080
export CRAPSH_T1_MODEL=qwen4-swift-iq4-xs
export CRAPSH_T1_API=openai
export CRAPSH_T1_TIMEOUT=45

export CRAPSH_T2_URL=http://192.168.2.102:8080
export CRAPSH_T2_MODEL=qwen35-4b-ik
export CRAPSH_T2_API=openai
export CRAPSH_T2_TIMEOUT=20

source /home/jeff/crapsh/crapsh.zsh
```

It is valid to point all tiers at one server while testing. Replace the URLs
and model names before routing real work to different machines.

Available variables:

| Variable | Default | Purpose |
| --- | --- | --- |
| `CRAPSH_PY` | Plugin directory's `crapsh.py` | Python implementation path |
| `CRAPSH_STATE_DIR` | `/tmp/crapsh` | Logs and round-robin state |
| `AI_SH_MODE` | `interactive` | Use `agent` for JSON automation output |
| `CRAPSH_T1_URL` | `http://lemur:11434` | Tier 1 server |
| `CRAPSH_T1_MODEL` | `qwen3.5:35b-a3b` | Legacy Tier 1 model |
| `CRAPSH_T1_TIMEOUT` | `45` seconds | Tier 1 timeout |
| `CRAPSH_T2_URL` | `http://192.168.2.102:8080` | Tier 2 worker |
| `CRAPSH_T2_MODEL` | `qwen35-4b-ik` | Tier 2 model |
| `CRAPSH_T2_TIMEOUT` | `20` seconds | Tier 2 timeout |
| `CRAPSH_API_MODE` | `auto` | Global API mode: `ollama`, `openai`, or `auto` |
| `CRAPSH_T1_API` | `CRAPSH_API_MODE` | Optional Tier 1 API override |
| `CRAPSH_T2_API` | `CRAPSH_API_MODE` | Optional Tier 2 API override |

To load crapsh automatically, put the configuration and source line in
`~/.zshrc` before the shell prompt is initialized.

The live `/home/jeff/.zshrc` now loads the plugin automatically. Reload an
existing shell once with:

```sh
source ~/.zshrc
```

Or restart Zsh:

```sh
exec zsh
```

## 5. Interactive features

### Automatic failed-command suggestions

Run a normal shell command that fails. For commands that are not denylisted,
crapsh captures stderr and asks the cluster for a safer diagnostic and
replacement command.

For example:

```sh
git stauts
```

crapsh may print a suggestion similar to:

```text
[crapsh] typo in subcommand -> git status
```

This is a suggestion, not an automatically executed command.

Commands in the built-in denylist do not have stderr captured. The denylist
includes interactive tools, package managers, privilege commands, remote
access tools, container and orchestration tools, system services, and selected
interpreters. Examples include `sudo`, `apt`, `mount`, `systemctl`, `docker`,
`kubectl`, `ssh`, `python3`, and `node`.

### `sf` context firewall

Prefix a build or test command with `sf`:

```sh
sf make -j8
sf pytest -q
```

The wrapper:

- sends stdout and stderr to the terminal;
- tees combined output to `/tmp/crapsh/last.log` or
  `${CRAPSH_STATE_DIR}/last.log`;
- returns the original command's exit status;
- summarizes the log if the command fails or the log exceeds 100 lines.

Use the default state directory or set `CRAPSH_STATE_DIR` before sourcing the
plugin.

### `Ctrl+G` next-action planner

Press `Ctrl+G` at the Zsh prompt. crapsh includes the current directory,
last command, last exit status, concise Git status, up to the last 10 shell
history entries, up to 40 lines of the last command's combined stdout/stderr,
and the latest saved digest.

The output tail is collected only for commands that are not in the denylist.
The history includes shell commands recorded by Zsh.

If `fzf` is installed, `Ctrl+G` opens an `fzf` picker. Otherwise it prints a
numbered terminal menu.

Selecting an action inserts the command into the Zsh buffer for review.

### `Shift+Tab` command completion

Type a partial command and press `Shift+Tab`. The terminal should send Zsh
the back-tab sequence `ESC [ Z`. If it is intercepted or not recognized, use
the CLI completion command instead.

The plugin binds the back-tab sequence in emacs, vi-insert, vi-command, and
main keymaps.

Reliable fallback key chords are:

- `Ctrl+X`, then `G`: open the next-action menu
- `Ctrl+X`, then `C`: complete the current command

The completion feature uses Tier 3 and replaces the Zsh buffer with the first
completed command line.

## 6. CLI commands

Use the Python implementation directly to test or automate individual features.
Run `--help` to see the current parser:

```sh
python3 /home/jeff/crapsh/crapsh.py --help
```

### Test a cluster with `complete`

```sh
python3 /home/jeff/crapsh/crapsh.py complete \
  --cwd "$PWD" \
  --buffer 'git st'
```

### Diagnose a failed command with `fix`

```sh
python3 /home/jeff/crapsh/crapsh.py fix \
  --cmd 'git stauts' \
  --exit-code 1 \
  --stderr-file /tmp/crapsh/stderr.manual \
  --max-lines 50
```

`--stderr-file` is optional. Exit code `127` or stderr shorter than 200
characters starts at Tier 3; longer diagnostics start at Tier 2.

The result is JSON and includes `cmd`, `reason`, `node`, and `destructive`.

### Request next actions with `plan`

```sh
python3 /home/jeff/crapsh/crapsh.py plan \
  --cwd "$PWD" \
  --last-cmd 'make' \
  --exit-code 2 \
  --git-status "$(git status -s)"
```

The result is JSON containing filtered action objects.

### Open the planner with `tui`

```sh
python3 /home/jeff/crapsh/crapsh.py tui \
  --cwd "$PWD" \
  --last-cmd 'make' \
  --exit-code 2 \
  --git-status "$(git status -s)"
```

### Summarize a log with `summarize`

```sh
python3 /home/jeff/crapsh/crapsh.py summarize \
  --log-file /tmp/crapsh/last.log \
  --threshold 100
```

Logs at or below the threshold are returned unchanged. Longer logs are split
into chunks of 80 lines, summarized by Tier 3 nodes, and reduced to a final
digest by Tier 2.

## 7. Agent and automation mode

Set agent mode for scripts or CLI agents:

```sh
export AI_SH_MODE=agent
```

In agent mode:

- Zsh stderr capture and automatic interactive failure suggestions are skipped;
- `fix` returns JSON;
- `complete` returns JSON with `cmd`, `reason`, and `node`;
- `plan` returns JSON with `node`, `actions`, and `reason` on failure;
- interactive menus are not used by `tui`;
- the Zsh completion widget understands the JSON completion result.

For shell-readable JSON output:

```sh
AI_SH_MODE=agent \
python3 /home/jeff/crapsh/crapsh.py complete \
  --cwd "$PWD" \
  --buffer 'git st'
```

## 8. Cluster routing

Tier routing is requested as follows:

| Requested tier | Primary node(s) | Fallback order |
| --- | --- | --- |
| 1 - planning | Tier 1 | Tier 2, then Tier 3 |
| 2 - reduction | Tier 2 | Tier 3, then Tier 1 |
| 3 - completion/map | No active Tier 3 nodes | Tier 2, then Tier 1 |

Tier 3 is rotated by `rr_index`. A full cluster fallback is used only after
the remaining configured nodes fail.

No Tier 3 worker nodes are active. Completion and log-map requests fall back
through Tier 2 and Tier 1.

## 9. State files

The state directory is `/tmp/crapsh` by default and is created with mode `700`.

Files include:

- `last.log`: combined output from the latest `sf` command;
- `last.digest`: latest summarization or no-threshold log digest;
- `rr_index`: next Tier 3 round-robin position;
- `output.$$`: combined stdout/stderr tail for the latest capturable command;
- `stderr.$$`: stderr captured for a shell command, where `$$` is the shell PID.

State files are local process evidence, not a durable audit log.

## 10. Safety behavior

- Interactive, privileged, remote, package-management, container, system,
  orchestration, and selected interpreter commands are excluded from automatic
  stderr capture.
- `fix` marks common destructive suggestions as destructive in JSON, including
  recursive `rm`, `git reset --hard`, `git clean -fd`, `find -delete`,
  recursive `chmod`, `dd`, `mkfs`, `DROP TABLE`, and `DROP DATABASE`.
- Suggestions are printed for review; only the user presses Enter or executes
  the replacement command.

## 11. Tests

Run the built-in suite:

```sh
cd /home/jeff/crapsh
python3 -m unittest -v test_crapsh.py
```

Run strict Python type checking:

```sh
python3 -m mypy --strict crapsh.py test_crapsh.py
```

The test suite uses a mock Ollama-compatible HTTP server. It does not contact
the live cluster.

## 12. Troubleshooting

### No suggestion after a failed command

- Confirm Zsh is running.
- Confirm `AI_SH_MODE` is `interactive`.
- Confirm the command is not in the denylist.
- Confirm `CRAPSH_PY` points to `/home/jeff/crapsh/crapsh.py`.
- Inspect `/tmp/crapsh` or the configured state directory.

### `404` or connection refused

- Verify the server host and port.
- Verify `/api/generate` exists.
- Use `curl` as described in the server-verification section.
- Confirm the model name is valid on the server.

### Completion or planning is slow

Increase the relevant timeout and use a smaller model for Tier 3:

```sh
export CRAPSH_T2_TIMEOUT=30
export CRAPSH_T2_MODEL=qwen35-4b-ik
export CRAPSH_T2_API=openai
```

Generation is expected to be slow on CPU-only hosts. Avoid using very large
logs for ad hoc first tests.

### Zsh completion widgets do not load

Confirm Zsh supports ZLE and that `zle -N` does not produce errors:

```sh
source /home/jeff/crapsh/crapsh.zsh
bindkey '^G'
bindkey '^[[Z'
```

If `fzf` is absent, the planner automatically uses its numbered fallback menu.
