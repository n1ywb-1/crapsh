#!/usr/bin/env python3
"""Typed safety policy and Bubblewrap execution for Crapsh autopilot."""

from __future__ import annotations

from dataclasses import dataclass
import datetime
import filecmp
import hashlib
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import tempfile
from typing import Literal, Mapping


RISK_CHOICES = (
    "read_only",
    "mutating",
    "destructive",
    "unclear",
)
DEFAULT_RISK_THRESHOLD = 0.75
DEFAULT_MAX_FAILURES = 3
DEFAULT_MAX_STEPS = 50
MAX_COMMAND_CHARS = 4000

_DENIED_PATTERNS = (
    re.compile(
        r"(^|[\s;&|()])(?:sudo|doas|pkexec|su|visudo|passwd)\b"
    ),
    re.compile(
        r"(^|[\s;&|()])(?:systemctl|service|journalctl|reboot|"
        r"poweroff|shutdown|halt)\b"
    ),
    re.compile(
        r"(^|[\s;&|()])(?:mount|umount|fdisk|parted|mkfs|dd|"
        r"losetup|lvm|mdadm)\b"
    ),
    re.compile(r"(^|[\s;&|()])rm\s+(?:-[^\s]*[rf][^\s]*\s+)+"),
    re.compile(r"\bgit\s+(?:clean\s+-\S*[dfx]\S*|reset\s+--hard)\b"),
    re.compile(r"\bgit\s+checkout\s+(?:--\s*)"),
    re.compile(r"\bgit\s+(?:push|fetch|pull|remote)\b"),
    re.compile(
        r"(^|[\s;&|()])(?:ssh|scp|sftp|rsync|curl|wget|nc|netcat|"
        r"telnet|ncat|ftp|socat)\b"
    ),
    re.compile(
        r"(^|[\s;&|()])(?:apt|apt-get|apk|pacman|dnf|yum|rpm|brew|"
        r"pip|pip3|npm|pnpm|yarn)\b"
    ),
    re.compile(r"(^|[\s;&|()])(?:bwrap|unshare|chroot|nsenter)\b"),
)
_SIMPLE_READ_ONLY_COMMANDS = {
    "cat",
    "cut",
    "df",
    "du",
    "file",
    "head",
    "ls",
    "pwd",
    "readlink",
    "rg",
    "grep",
    "sort",
    "stat",
    "tail",
    "uniq",
    "wc",
}
_GIT_READ_ONLY_SUBCOMMANDS = {
    "branch",
    "diff",
    "log",
    "ls-files",
    "rev-parse",
    "shortlog",
    "show",
    "status",
}
_SHELL_CONTROL = re.compile(r"[;&|`$<>()]")
_READ_ONLY_PIPE_READERS = {
    "cut",
    "grep",
    "head",
    "rg",
    "sort",
    "tail",
    "uniq",
    "wc",
}


def _simple_pipeline_is_deterministically_low_risk(text: str) -> bool:
    """Allow one simple read-only pipeline with a bounded tail reader."""
    parts = text.split("|")
    if len(parts) != 2:
        return False
    source = parts[0].strip()
    reader = parts[1].strip()
    if not source or not reader:
        return False
    if not _simple_line_is_deterministically_low_risk(source):
        return False
    try:
        reader_words = shlex.split(reader)
    except ValueError:
        return False
    if not reader_words:
        return False
    executable = pathlib.PurePath(reader_words[0]).name
    if executable not in _READ_ONLY_PIPE_READERS:
        return False
    if executable in {"head", "tail"}:
        if any(
            argument in {"-f", "--follow", "--follow=name"}
            for argument in reader_words[1:]
        ):
            return False
    return True


def _simple_line_is_deterministically_low_risk(line: str) -> bool:
    """Recognize one conservative read-only or verification command line."""
    text = line.strip()
    if not text or text.startswith("#"):
        return True
    if "|" in text:
        return _simple_pipeline_is_deterministically_low_risk(text)
    if _SHELL_CONTROL.search(text):
        return False
    try:
        words = shlex.split(text)
    except ValueError:
        return False
    if not words:
        return False
    executable = pathlib.PurePath(words[0]).name
    arguments = words[1:]
    if executable == "git":
        return (
            len(arguments) >= 1
            and arguments[0] in _GIT_READ_ONLY_SUBCOMMANDS
            and not any(
                option in arguments
                for option in ("--delete", "-d", "-D")
            )
        )
    if executable == "find":
        return not any(
            option in arguments
            for option in (
                "-delete",
                "-exec",
                "-execdir",
                "-fprint",
                "-fprintf",
                "-fls",
            )
        )
    if executable == "printf" or executable == "echo":
        return True
    if executable == "shellcheck":
        return True
    if executable in {"python", "python2", "python3"}:
        return (
            len(arguments) >= 2
            and arguments[0] == "-m"
            and arguments[1] in {"compileall", "mypy", "pytest", "unittest"}
        )
    if executable in {"pytest", "mypy", "ruff"}:
        return True
    return executable in _SIMPLE_READ_ONLY_COMMANDS


def deterministic_low_risk(command: str) -> bool:
    """Return whether every line is conservatively low risk and local."""
    lines = command.splitlines()
    return bool(lines) and all(
        _simple_line_is_deterministically_low_risk(line)
        for line in lines
    )


def default_allowlist_path() -> pathlib.Path:
    """Return the owner-private exact autopilot allowlist path."""
    configured = os.environ.get("CRAPSH_AUTOPILOT_ALLOWLIST", "").strip()
    if configured:
        return pathlib.Path(configured).expanduser().resolve()
    return (
        pathlib.Path.home()
        / ".local/state/crapsh/autopilot.allow.json"
    ).resolve()


def _prepare_allowlist_path(path: pathlib.Path) -> pathlib.Path:
    """Reject symlinks and create an owner-only allowlist parent."""
    resolved = path.expanduser().absolute()
    if resolved.is_symlink():
        raise BackupError(
            f"autopilot allowlist must not be a symlink: {resolved}"
        )
    parent = resolved.parent
    existed = parent.exists()
    try:
        parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        if not existed:
            parent.chmod(0o700)
        if resolved.exists():
            if not resolved.is_file():
                raise BackupError(
                    f"autopilot allowlist is not a file: {resolved}"
                )
    except OSError as error:
        raise BackupError(
            f"could not prepare autopilot allowlist: {error}"
        ) from error
    return resolved


def list_allowed_commands(path: pathlib.Path | None = None) -> tuple[str, ...]:
    """Read one exact allowlist in stable sorted order."""
    allowlist = _prepare_allowlist_path(
        path or default_allowlist_path()
    )
    if not allowlist.exists():
        return ()
    try:
        payload = json.loads(
            allowlist.read_text(encoding="utf-8", errors="strict")
        )
    except (
        json.JSONDecodeError,
        UnicodeDecodeError,
        OSError,
    ) as error:
        raise BackupError(
            f"could not read autopilot allowlist: {error}"
        ) from error
    if not isinstance(payload, list) or not all(
        isinstance(command, str) for command in payload
    ):
        raise BackupError("autopilot allowlist must be a JSON string array")
    commands = tuple(sorted(set(payload)))
    return tuple(
        command.strip()
        for command in commands
        if command.strip()
    )


def _write_allowlist(
    path: pathlib.Path,
    commands: set[str],
) -> None:
    """Atomically write one owner-only allowlist JSON file."""
    allowlist = _prepare_allowlist_path(path)
    payload = sorted(
        command.strip()
        for command in commands
        if command.strip()
    )
    try:
        temporary = allowlist.with_name(
            f"{allowlist.name}.{os.getpid()}.tmp"
        )
        temporary.write_text(
            json.dumps(payload, indent=2, ensure_ascii=True) + "\n",
            encoding="utf-8",
        )
        temporary.chmod(0o600)
        temporary.replace(allowlist)
        allowlist.chmod(0o600)
    except OSError as error:
        raise BackupError(
            f"could not write autopilot allowlist: {error}"
        ) from error


def allow_command(command: str, path: pathlib.Path | None = None) -> bool:
    """Add one exact command and report whether it changed."""
    normalized = command.strip()
    if not normalized:
        raise BackupError("allowed command must not be empty")
    if "\n" in normalized or "\r" in normalized:
        raise BackupError("allowed command must be one line")
    if len(normalized) > MAX_COMMAND_CHARS:
        raise BackupError("allowed command is too long")
    for pattern in _DENIED_PATTERNS:
        if pattern.search(normalized):
            raise BackupError(
                "allowlist cannot approve a deterministically denied command"
            )
    allowlist = path or default_allowlist_path()
    commands = set(list_allowed_commands(allowlist))
    if normalized in commands:
        return False
    commands.add(normalized)
    _write_allowlist(allowlist, commands)
    return True


def deny_command(command: str, path: pathlib.Path | None = None) -> bool:
    """Remove one exact command and report whether it changed."""
    normalized = command.strip()
    if not normalized:
        raise BackupError("denied command must not be empty")
    allowlist = path or default_allowlist_path()
    commands = set(list_allowed_commands(allowlist))
    if normalized not in commands:
        return False
    commands.remove(normalized)
    _write_allowlist(allowlist, commands)
    return True


def clear_allowlist(path: pathlib.Path | None = None) -> bool:
    """Clear all exact allowed commands."""
    allowlist = path or default_allowlist_path()
    commands = list_allowed_commands(allowlist)
    if not commands:
        return False
    _write_allowlist(allowlist, set())
    return True


class SandboxError(RuntimeError):
    """Report an unavailable or failed Bubblewrap sandbox boundary."""


class BackupError(RuntimeError):
    """Report an incomplete or unsafe pre-autopilot backup."""


@dataclass(frozen=True)
class BackupResult:
    """One standalone owner-private workspace backup."""

    path: pathlib.Path
    repository: bool
    incremental: bool


@dataclass(frozen=True)
class ChangeReport:
    """One deterministic workspace comparison against its backup."""

    path: pathlib.Path
    added: tuple[str, ...]
    modified: tuple[str, ...]
    removed: tuple[str, ...]


@dataclass(frozen=True)
class Proposal:
    """One validated model proposal for the next autopilot state."""

    status: Literal["continue", "done", "blocked"]
    reason: str
    command: str
    label: str
    plan: tuple[str, ...] = ()


@dataclass(frozen=True)
class RiskDecision:
    """One validated System One risk choice and probability distribution."""

    choice: str
    probabilities: Mapping[str, float]

    def __post_init__(self) -> None:
        """Validate the fixed probability vocabulary and bounds."""
        if self.choice not in RISK_CHOICES:
            raise ValueError("risk choice is invalid")
        if set(self.probabilities) != set(RISK_CHOICES):
            raise ValueError("risk probability labels are invalid")
        for label in RISK_CHOICES:
            value = self.probabilities[label]
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise ValueError(f"risk probability is invalid: {label}")
            if not 0.0 <= float(value) <= 1.0:
                raise ValueError(f"risk probability is invalid: {label}")
        probability_sum = sum(
            float(self.probabilities[label]) for label in RISK_CHOICES
        )
        if not 0.98 <= probability_sum <= 1.02:
            raise ValueError("risk probabilities do not sum to 1")


@dataclass(frozen=True)
class PolicyDecision:
    """One deterministic and model-assisted execution decision."""

    allowed: bool
    reason: str


@dataclass(frozen=True)
class AutopilotPolicy:
    """Fail-closed policy for commands proposed during autopilot."""

    risk_threshold: float = DEFAULT_RISK_THRESHOLD
    allowlist: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        """Validate the minimum acceptable model confidence."""
        if not 0.5 < self.risk_threshold <= 1.0:
            raise ValueError("risk threshold must be greater than 0.5")

    def evaluate(
        self,
        command: str,
        risk: RiskDecision,
    ) -> PolicyDecision:
        """Return whether one command passes deterministic and risk gates."""
        normalized = command.strip()
        if not normalized:
            return PolicyDecision(False, "command is empty")
        if len(normalized) > MAX_COMMAND_CHARS:
            return PolicyDecision(False, "command is too long")
        for pattern in _DENIED_PATTERNS:
            if pattern.search(normalized):
                return PolicyDecision(
                    False,
                    "command matches the deterministic deny policy",
                )
        if normalized in self.allowlist:
            return PolicyDecision(
                True,
                "exactly allowed by the autopilot allowlist",
            )
        confidence = float(risk.probabilities[risk.choice])
        if (
            risk.choice in {"read_only", "mutating"}
            and confidence >= self.risk_threshold
        ):
            return PolicyDecision(True, "low risk")
        destructive_probability = float(
            risk.probabilities["destructive"]
        )
        if (
            deterministic_low_risk(normalized)
            and risk.choice != "destructive"
            and destructive_probability < (1.0 - self.risk_threshold)
        ):
            return PolicyDecision(
                True,
                "deterministically low risk with no destructive Kev verdict",
            )
        if risk.choice not in {"read_only", "mutating"}:
            return PolicyDecision(
                False,
                f"risk classification is {risk.choice}",
            )
        return PolicyDecision(
            False,
            (
                f"risk confidence {confidence:.2f} is below "
                f"{self.risk_threshold:.2f}"
            ),
        )


@dataclass
class RunGuard:
    """Track bounded autopilot progress and consecutive failures."""

    max_failures: int = DEFAULT_MAX_FAILURES
    max_steps: int = DEFAULT_MAX_STEPS
    steps: int = 0
    failures: int = 0
    last_command: str = ""

    def __post_init__(self) -> None:
        """Validate positive limits before a run starts."""
        if self.max_failures <= 0:
            raise ValueError("max failures must be positive")
        if self.max_steps <= 0:
            raise ValueError("max steps must be positive")

    def note_strike(self, command: str) -> bool:
        """Record one failed or blocked action and report strike exhaustion."""
        self.steps += 1
        self.failures += 1
        self.last_command = command
        return self.failures >= self.max_failures

    def note_success(self, command: str) -> None:
        """Record one successful action and reset the failure streak."""
        self.steps += 1
        self.failures = 0
        self.last_command = command

    def is_repeated_failure(self, command: str) -> bool:
        """Return whether a failed action repeats the last attempt."""
        return bool(command) and command == self.last_command

    def limit_reached(self) -> bool:
        """Return whether the configured step bound has been exhausted."""
        return self.steps >= self.max_steps


def _text_field(payload: Mapping[str, object], key: str) -> str:
    """Read one required nonempty text field from a JSON object."""
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} must be a nonempty string")
    return value.strip()


def parse_proposal(payload: object) -> Proposal:
    """Validate one strict next-action JSON response."""
    if not isinstance(payload, dict):
        raise ValueError("autopilot response is not a JSON object")
    allowed_keys = {"status", "reason", "action", "plan"}
    unknown_keys = set(payload) - allowed_keys
    if unknown_keys:
        raise ValueError(
            "autopilot response has unknown field(s): "
            + ", ".join(sorted(unknown_keys))
        )
    status = payload.get("status")
    if status not in {"continue", "done", "blocked"}:
        raise ValueError("autopilot status is invalid")
    reason = _text_field(payload, "reason")
    plan_raw = payload.get("plan", [])
    if not isinstance(plan_raw, list):
        raise ValueError("autopilot plan must be a string array")
    plan_steps: list[str] = []
    for step in plan_raw:
        if not isinstance(step, str) or not step.strip():
            raise ValueError("autopilot plan step is invalid")
        step_text = step.strip()
        if "\n" in step_text or "\r" in step_text:
            raise ValueError("autopilot plan step must be one line")
        if len(step_text) > 240:
            raise ValueError("autopilot plan step is too long")
        plan_steps.append(step_text)
        if len(plan_steps) == 10:
            break
    plan = tuple(plan_steps)
    action = payload.get("action")
    if status != "continue":
        if action is not None:
            raise ValueError("terminal autopilot response contains an action")
        return Proposal(
            status=status,
            reason=reason,
            command="",
            label="",
            plan=plan,
        )
    if not isinstance(action, dict):
        raise ValueError("continuing autopilot response has no action")
    if set(action) != {"label", "cmd"}:
        raise ValueError("autopilot action must contain label and cmd")
    label = _text_field(action, "label")
    command = _text_field(action, "cmd")
    if "\n" in command or "\r" in command:
        raise ValueError("autopilot action must be one shell command")
    if len(command) > MAX_COMMAND_CHARS:
        raise ValueError("autopilot command is too long")
    return Proposal(
        status="continue",
        reason=reason,
        command=command,
        label=label,
        plan=plan,
    )


def _readonly_system_binds() -> list[str]:
    """Build read-only system mounts required by common local tools."""
    arguments: list[str] = []
    for text in ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc"):
        path = pathlib.Path(text)
        if path.exists():
            arguments.extend(("--ro-bind", text, text))
    return arguments


def _private_directories(path: pathlib.Path) -> list[pathlib.Path]:
    """List hidden-mount ancestors needed for one nested bind."""
    hidden_roots = {
        pathlib.Path("/home"),
        pathlib.Path("/tmp"),
        pathlib.Path("/root"),
        pathlib.Path("/run"),
    }
    directories: list[pathlib.Path] = []
    parent = path.parent
    while parent != parent.parent:
        if parent in hidden_roots:
            break
        directories.append(parent)
        parent = parent.parent
    return list(reversed(directories))


def _safe_workspace(workspace: pathlib.Path) -> pathlib.Path:
    """Resolve one workspace that cannot expose the entire home directory."""
    resolved = workspace.expanduser().resolve()
    home = pathlib.Path.home().resolve()
    if resolved == home or home.is_relative_to(resolved):
        raise SandboxError(
            "workspace is too broad and would expose the home directory"
        )
    return resolved


def _read_git_dir_pointer(marker: pathlib.Path) -> pathlib.Path:
    """Read and resolve one `.git` file's administrative directory."""
    raw = marker.read_text(encoding="utf-8", errors="strict").strip()
    prefix = "gitdir:"
    if not raw.startswith(prefix):
        raise SandboxError(f"invalid Git directory pointer: {marker}")
    text = raw[len(prefix) :].strip()
    if not text:
        raise SandboxError(f"empty Git directory pointer: {marker}")
    git_dir = pathlib.Path(text)
    if not git_dir.is_absolute():
        git_dir = marker.parent / git_dir
    resolved = git_dir.resolve()
    if not resolved.is_dir():
        raise SandboxError(f"Git directory not found: {resolved}")
    return resolved


def _read_git_common_dir(git_dir: pathlib.Path) -> pathlib.Path | None:
    """Read one optional linked-worktree common Git directory."""
    pointer = git_dir / "commondir"
    if not pointer.is_file():
        return None
    text = pointer.read_text(
        encoding="utf-8",
        errors="strict",
    ).strip()
    if not text:
        raise SandboxError(f"empty Git common-dir pointer: {pointer}")
    common = pathlib.Path(text)
    if not common.is_absolute():
        common = git_dir / common
    resolved = common.resolve()
    if not resolved.is_dir():
        raise SandboxError(f"Git common directory not found: {resolved}")
    return resolved


def _git_workspace_mounts(
    cwd: pathlib.Path,
) -> tuple[pathlib.Path, list[pathlib.Path]]:
    """Find the nearest Git worktree and any external admin directories."""
    marker: pathlib.Path | None = None
    root = cwd
    for candidate in (cwd, *cwd.parents):
        possible = candidate / ".git"
        if possible.exists():
            marker = possible
            root = candidate
            break
    if marker is None:
        return cwd, []

    git_dir = (
        marker.resolve()
        if marker.is_dir()
        else _read_git_dir_pointer(marker)
    )
    external = {path for path in (git_dir, _read_git_common_dir(git_dir))
                if path is not None and not path.is_relative_to(root)}
    return root, sorted(external, key=lambda path: (len(path.parts), str(path)))


# Git exports these to hooks and to nested invocations. Backup commands always
# operate on an explicit repository path, so inherited discovery paths would
# only misdirect them (or corrupt the enclosing repository's index).
_GIT_ENV_OVERRIDE_KEYS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_NAMESPACE",
    "GIT_CEILING_DIRECTORIES",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM",
)


def _repository_environment() -> dict[str, str]:
    """Return an environment that scopes Git to explicit paths only."""
    environment = dict(os.environ)
    for key in _GIT_ENV_OVERRIDE_KEYS:
        environment.pop(key, None)
    return environment


def _run_backup_git(arguments: list[str]) -> subprocess.CompletedProcess[str]:
    """Run one Git backup command with bounded output and fail-closed status."""
    completed = subprocess.run(
        ["/usr/bin/git", *arguments],
        check=False,
        capture_output=True,
        text=True,
        timeout=300,
        env=_repository_environment(),
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip()
        raise BackupError(
            f"Git backup command failed: {detail or completed.returncode}"
        )
    return completed


def _run_backup_rsync(arguments: list[str]) -> None:
    """Run one local rsync snapshot command with fail-closed status."""
    completed = subprocess.run(
        ["/usr/bin/rsync", *arguments],
        check=False,
        capture_output=True,
        text=True,
        timeout=600,
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip()
        raise BackupError(
            f"rsync backup command failed: "
            f"{detail or completed.returncode}"
        )


def _git_head(repository: pathlib.Path) -> str:
    """Return one repository HEAD hash, or an empty value before first commit."""
    completed = subprocess.run(
        [
            "/usr/bin/git",
            "-C",
            str(repository),
            "rev-parse",
            "--verify",
            "HEAD",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
        env=_repository_environment(),
    )
    return completed.stdout.strip() if completed.returncode == 0 else ""


def _workspace_backup_area(
    backup_root: pathlib.Path,
    workspace: pathlib.Path,
) -> tuple[pathlib.Path, pathlib.Path]:
    """Return this workspace's private snapshot directory and latest marker."""
    digest = hashlib.sha256(
        str(workspace).encode("utf-8")
    ).hexdigest()[:16]
    safe_name = re.sub(
        r"[^A-Za-z0-9_.-]+",
        "-",
        workspace.name,
    ).strip("-.") or "workspace"
    project_area = backup_root / f"{safe_name}-{digest}"
    snapshots = project_area / "snapshots"
    snapshots.mkdir(parents=True, mode=0o700, exist_ok=True)
    snapshots.chmod(0o700)
    project_area.chmod(0o700)
    return snapshots, project_area / "latest"


def _previous_snapshot(latest: pathlib.Path, snapshots: pathlib.Path) -> pathlib.Path | None:
    """Resolve and validate one previous snapshot marker."""
    if not latest.exists() and not latest.is_symlink():
        return None
    if not latest.is_symlink():
        raise BackupError(f"latest snapshot marker is not a symlink: {latest}")
    previous = latest.resolve()
    if not previous.is_relative_to(snapshots.resolve()) or not previous.is_dir():
        raise BackupError(f"latest snapshot marker is invalid: {latest}")
    return previous


def _rsync_tree(
    source: pathlib.Path,
    destination: pathlib.Path,
    previous: pathlib.Path | None,
) -> None:
    """Copy one worktree through rsync, hardlinking unchanged prior files."""
    destination.mkdir(parents=True, mode=0o700, exist_ok=True)
    arguments = [
        "--archive",
        "--hard-links",
        "--delete",
        "--checksum",
        "--exclude=/.git",
    ]
    if previous is not None:
        arguments.append(f"--link-dest={previous}")
    arguments.extend((f"{source}/", f"{destination}/"))
    _run_backup_rsync(arguments)


def create_workspace_backup(
    *,
    workspace: pathlib.Path,
    backup_root: pathlib.Path,
) -> BackupResult:
    """Copy one Git worktree's exact files into a standalone private backup."""
    requested = _safe_workspace(workspace)
    project_root, _ = _git_workspace_mounts(requested)
    project_root = _safe_workspace(project_root)
    resolved_backup_root = backup_root.expanduser().resolve()
    if (
        project_root == resolved_backup_root
        or project_root.is_relative_to(resolved_backup_root)
        or resolved_backup_root.is_relative_to(project_root)
    ):
        raise BackupError(
            "backup directory must be outside the workspace"
        )

    try:
        resolved_backup_root.mkdir(parents=True, mode=0o700, exist_ok=True)
        resolved_backup_root.chmod(0o700)
        snapshots, latest = _workspace_backup_area(
            resolved_backup_root,
            project_root,
        )
        previous = _previous_snapshot(latest, snapshots)
        timestamp = datetime.datetime.now(
            datetime.UTC
        ).strftime("%Y%m%dT%H%M%SZ")
        prefix = f"{timestamp}-{os.getpid()}-"
        session = pathlib.Path(
            tempfile.mkdtemp(prefix=prefix, dir=snapshots)
        )
        session.chmod(0o700)
    except OSError as error:
        raise BackupError(f"could not create backup directory: {error}") from error

    destination = session / "workspace"
    marker = project_root / ".git"
    repository = marker.exists()
    incremental = previous is not None
    try:
        if (
            repository
            and previous is not None
            and (previous / ".git").is_dir()
            and _git_head(project_root) == _git_head(previous)
        ):
            (destination / ".git").mkdir(parents=True, exist_ok=True)
            _run_backup_rsync(
                [
                    "--archive",
                    "--hard-links",
                    "--delete",
                    "--checksum",
                    f"--link-dest={previous / '.git'}",
                    f"{previous / '.git'}/",
                    f"{destination / '.git'}/",
                ]
            )
        elif repository:
            _run_backup_git(
                [
                    "clone",
                    "--no-hardlinks",
                    "--no-checkout",
                    str(project_root),
                    str(destination),
                ]
            )
        if repository and _git_head(destination):
            _run_backup_git(
                ["-C", str(destination), "read-tree", "HEAD"]
            )
        _rsync_tree(
            project_root,
            destination,
            previous,
        )
        latest_temporary = latest.with_name(
            f"{latest.name}.{os.getpid()}.tmp"
        )
        latest_temporary.symlink_to(
            destination.relative_to(latest.parent),
            target_is_directory=True,
        )
        latest_temporary.replace(latest)
    except (
        BackupError,
        OSError,
        subprocess.SubprocessError,
        shutil.Error,
    ) as error:
        try:
            shutil.rmtree(session)
        except OSError as cleanup_error:
            raise BackupError(
                "backup failed and cleanup also failed: "
                f"{error}; {cleanup_error}"
            ) from error
        raise BackupError(f"workspace backup failed: {error}") from error
    return BackupResult(
        path=destination,
        repository=repository,
        incremental=incremental,
    )


def _workspace_files(root: pathlib.Path) -> dict[str, pathlib.Path]:
    """Index non-Git files and symlinks relative to one workspace."""
    files: dict[str, pathlib.Path] = {}
    for current, directories, names in os.walk(root, followlinks=False):
        current_path = pathlib.Path(current)
        for directory in list(directories):
            path = current_path / directory
            if directory == ".git":
                directories.remove(directory)
            elif path.is_symlink():
                directories.remove(directory)
                files[path.relative_to(root).as_posix()] = path
        for name in names:
            if name == ".git":
                continue
            path = current_path / name
            if path.is_symlink() or path.is_file():
                files[path.relative_to(root).as_posix()] = path
    return files


def _workspace_file_equal(left: pathlib.Path, right: pathlib.Path) -> bool:
    """Return whether two workspace entries have equal type and content."""
    left_link = left.is_symlink()
    right_link = right.is_symlink()
    if left_link or right_link:
        return (
            left_link
            and right_link
            and os.readlink(left) == os.readlink(right)
        )
    return filecmp.cmp(left, right, shallow=False)


def create_change_report(
    *,
    workspace: pathlib.Path,
    backup: pathlib.Path,
) -> ChangeReport:
    """Compare one current workspace with its pre-run backup and save JSON."""
    requested = _safe_workspace(workspace)
    project_root, _ = _git_workspace_mounts(requested)
    project_root = _safe_workspace(project_root)
    resolved_backup = backup.expanduser().resolve()
    if not resolved_backup.is_dir():
        raise BackupError(f"backup workspace not found: {resolved_backup}")

    current_files = _workspace_files(project_root)
    backup_files = _workspace_files(resolved_backup)
    added = tuple(sorted(current_files.keys() - backup_files.keys()))
    removed = tuple(sorted(backup_files.keys() - current_files.keys()))
    common = current_files.keys() & backup_files.keys()
    modified = tuple(
        sorted(
            relative
            for relative in common
            if not _workspace_file_equal(
                current_files[relative],
                backup_files[relative],
            )
        )
    )
    report_path = resolved_backup.parent / "change-report.json"
    payload = {
        "workspace": str(project_root),
        "backup": str(resolved_backup),
        "added": list(added),
        "modified": list(modified),
        "removed": list(removed),
    }
    try:
        temporary = report_path.with_name(
            f"{report_path.name}.{os.getpid()}.tmp"
        )
        temporary.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        temporary.chmod(0o600)
        temporary.replace(report_path)
        report_path.chmod(0o600)
    except OSError as error:
        raise BackupError(f"could not save change report: {error}") from error
    return ChangeReport(
        path=report_path,
        added=added,
        modified=modified,
        removed=removed,
    )


def build_bwrap_command(
    *,
    workspace: pathlib.Path,
    bwrap: pathlib.Path = pathlib.Path("/usr/bin/bwrap"),
    shell: pathlib.Path = pathlib.Path("/usr/bin/zsh"),
) -> list[str]:
    """Build a network-isolated Bubblewrap command for a workspace script."""
    requested_cwd = _safe_workspace(workspace)
    resolved_workspace, git_mounts = _git_workspace_mounts(requested_cwd)
    resolved_workspace = _safe_workspace(resolved_workspace)
    resolved_bwrap = bwrap.expanduser().resolve()
    resolved_shell = shell.expanduser().resolve()
    private_directories: list[pathlib.Path] = []
    seen_directories: set[pathlib.Path] = set()
    for path in (resolved_workspace, *git_mounts):
        for directory in _private_directories(path):
            if directory not in seen_directories:
                seen_directories.add(directory)
                private_directories.append(directory)

    command = [
        str(resolved_bwrap),
        "--unshare-all",
        "--new-session",
        "--die-with-parent",
        *_readonly_system_binds(),
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--tmpfs",
        "/run",
        "--tmpfs",
        "/root",
        "--tmpfs",
        "/home",
        "--dir",
        "/home/autopilot",
        *[
            value
            for directory in private_directories
            for value in ("--dir", str(directory))
        ],
        "--bind",
        str(resolved_workspace),
        str(resolved_workspace),
        *[
            value
            for git_mount in git_mounts
            for value in ("--bind", str(git_mount), str(git_mount))
        ],
        "--chdir",
        str(requested_cwd),
        "--clearenv",
        "--setenv",
        "HOME",
        "/home/autopilot",
        "--setenv",
        "USER",
        "autopilot",
        "--setenv",
        "LOGNAME",
        "autopilot",
        "--setenv",
        "PATH",
        "/usr/local/bin:/usr/bin:/bin",
        "--setenv",
        "LANG",
        os.environ.get("LANG", "C.UTF-8"),
        "--setenv",
        "CRAPSH_SANDBOX",
        "1",
        str(resolved_shell),
        "-e",
        "-s",
    ]
    return command


def run_sandboxed(
    script: str,
    *,
    workspace: pathlib.Path,
    bwrap: pathlib.Path = pathlib.Path("/usr/bin/bwrap"),
    shell: pathlib.Path = pathlib.Path("/usr/bin/zsh"),
) -> int:
    """Run script text through Bubblewrap and preserve its exit status."""
    resolved_bwrap = bwrap.expanduser().resolve()
    if not resolved_bwrap.is_file():
        raise SandboxError(f"Bubblewrap executable not found: {resolved_bwrap}")
    if not os.access(resolved_bwrap, os.X_OK):
        raise SandboxError(f"Bubblewrap executable is not runnable: {resolved_bwrap}")
    resolved_workspace = _safe_workspace(workspace)
    if not resolved_workspace.is_dir():
        raise SandboxError(f"workspace is not a directory: {resolved_workspace}")
    resolved_shell = shell.expanduser().resolve()
    if not resolved_shell.is_file() or not os.access(
        resolved_shell,
        os.X_OK,
    ):
        raise SandboxError(f"shell executable is not runnable: {resolved_shell}")
    command = build_bwrap_command(
        workspace=resolved_workspace,
        bwrap=resolved_bwrap,
        shell=resolved_shell,
    )
    try:
        completed = subprocess.run(
            command,
            input=script,
            text=True,
            check=False,
        )
    except OSError as error:
        raise SandboxError(f"Bubblewrap execution failed: {error}") from error
    return completed.returncode
