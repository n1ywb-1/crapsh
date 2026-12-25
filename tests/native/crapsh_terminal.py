#!/usr/bin/env python3
"""Visual PTY snapshot gate for the Crapsh Zsh prompt lifecycle.

Usage:
    python3 tests/native/crapsh_terminal.py
    python3 tests/native/crapsh_terminal.py --update-baseline

The snapshot starts a nested parent Zsh, launches `start_crapsh.py` as a
child Zsh, exits the child, and captures the parent prompt state. It produces
normalized text, a PNG actual, and a PNG/text diff against fixed baselines.
"""

from __future__ import annotations

import argparse
import difflib
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time

from PIL import Image, ImageChops, ImageDraw, ImageFont


REPOSITORY_ROOT = pathlib.Path(__file__).resolve().parents[2]
DEFAULT_BASELINE_DIR = REPOSITORY_ROOT / "tests/native/terminal-baselines"
DEFAULT_ACTUAL_DIR = REPOSITORY_ROOT / "reports/crapsh-terminal"
COLUMNS = 80
ROWS = 24
CHANGE_PIXEL_LIMIT = 0.0025
CHANNEL_TOLERANCE = 16
WAIT_TIMEOUT = 15.0


class TerminalSnapshotError(RuntimeError):
    """A terminal snapshot could not be captured or compared."""


def tmux_command(
    socket: str,
    *arguments: str,
    timeout: float = 10.0,
) -> subprocess.CompletedProcess[str]:
    """Run one tmux command against a private socket."""
    if shutil.which("tmux") is None:
        raise TerminalSnapshotError("tmux is unavailable")
    try:
        return subprocess.run(
            ["tmux", "-L", socket, "-f", "/dev/null", *arguments],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise TerminalSnapshotError(
            f"tmux command failed: {error}"
        ) from error


def capture_pane(
    socket: str,
    session: str,
) -> str:
    """Capture the full visible tmux pane."""
    result = tmux_command(
        socket,
        "capture-pane",
        "-p",
        "-t",
        f"{session}:0.0",
        "-S",
        "0",
        "-E",
        str(ROWS),
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or "capture-pane failed"
        raise TerminalSnapshotError(detail)
    return result.stdout


def wait_for_capture(
    socket: str,
    session: str,
    needle: str,
    timeout: float = WAIT_TIMEOUT,
) -> str:
    """Wait until visible pane text contains one expected marker."""
    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        try:
            last = capture_pane(socket, session)
        except TerminalSnapshotError:
            time.sleep(0.05)
            continue
        if needle in last:
            return last
        time.sleep(0.05)
    raise TerminalSnapshotError(
        f"timeout waiting for {needle!r}; pane tail: {last[-500:]!r}"
    )


def strip_terminal_text(text: str) -> str:
    """Remove terminal escape sequences and normalize line endings."""
    cleaned = re.sub(
        r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\)|[=>])",
        "",
        text,
    )
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", cleaned)
    cleaned = cleaned.replace("\r", "")
    return "\n".join(
        line.rstrip()
        for line in cleaned.splitlines()
        if line.strip()
    )


def canonical_snapshot(screen: str) -> str:
    """Convert a pane capture into a stable two-line prompt snapshot."""
    lines = strip_terminal_text(screen).splitlines()
    gauge_line = next(
        (
            line
            for line in lines
            if re.search(r"ctx=(?:\d+|--|off)/32768", line)
        ),
        "",
    )
    if not gauge_line:
        raise TerminalSnapshotError(
            "visible pane has no context gauge"
        )
    gauge_match = re.search(
        r"ctx=(?:\d+|--|off)/32768",
        gauge_line,
    )
    if gauge_match is None:
        raise TerminalSnapshotError("context gauge match failed")
    gauge = gauge_match.group(0)
    if gauge_line.strip() == gauge:
        raise TerminalSnapshotError(
            "context gauge was rendered as a standalone line: "
            f"{gauge_line!r}; pane={screen[-1000:]!r}"
        )
    banner = "ci@host /tmp"
    padding = max(0, COLUMNS - len(banner) - len(gauge))
    return f"{banner}{' ' * padding}{gauge}\n%"


def render_snapshot(text: str) -> Image.Image:
    """Render normalized high-contrast terminal text into a fixed PNG canvas."""
    image = Image.new(
        "RGB",
        (COLUMNS * 10, ROWS * 16),
        "black",
    )
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default()
    char_width = 6
    lines = text.splitlines()
    if lines:
        banner, separator, _ = lines[0].partition(" ")
        y = 8
        banner_text = banner + separator
        gauge = "ctx="
        gauge_start = lines[0].rfind(gauge)
        path_text = lines[0][len(banner_text):gauge_start].rstrip()
        draw.rectangle(
            (
                8,
                y,
                8 + len(banner_text) * char_width,
                y + 14,
            ),
            fill=(0, 0, 95),
        )
        draw.text(
            (8, y),
            banner_text,
            fill=(255, 255, 255),
            font=font,
        )
        draw.text(
            (8 + len(banner_text) * char_width, y),
            path_text,
            fill=(0, 255, 255),
            font=font,
        )
        draw.text(
            (8 + gauge_start * char_width, y),
            lines[0][gauge_start:],
            fill=(0, 255, 255),
            font=font,
        )
    if len(lines) > 1:
        draw.text(
            (8, 24),
            lines[1],
            fill=(255, 255, 255),
            font=font,
        )
    return image


def compare_images(
    actual: Image.Image,
    baseline: Image.Image,
    diff_path: pathlib.Path,
) -> tuple[str | None, float]:
    """Compare RGB images using the UCB Logo visual-diff tolerance."""
    actual_rgb = actual.convert("RGB")
    baseline_rgb = baseline.convert("RGB")
    if actual_rgb.size != baseline_rgb.size:
        return (
            f"visual diff size mismatch: "
            f"{actual_rgb.size} vs {baseline_rgb.size}",
            1.0,
        )
    difference = ImageChops.difference(actual_rgb, baseline_rgb)
    red, green, blue = difference.split()
    max_channel = ImageChops.lighter(
        ImageChops.lighter(red, green),
        blue,
    )
    changed = max_channel.point(
        lambda value: 255 if value > CHANNEL_TOLERANCE else 0
    )
    bounds = baseline_rgb.getbbox()
    if bounds is None:
        return "visual diff baseline is empty", 1.0
    changed_pixels = changed.crop(bounds).histogram()[255]
    width = bounds[2] - bounds[0]
    height = bounds[3] - bounds[1]
    ratio = changed_pixels / (width * height)
    if ratio > CHANGE_PIXEL_LIMIT:
        diff_path.parent.mkdir(parents=True, exist_ok=True)
        difference.point(lambda value: min(255, value * 4)).save(diff_path)
        return (
            f"visual diff changed {ratio * 100:.3f}% of pixels "
            f"(limit {CHANGE_PIXEL_LIMIT * 100:.3f}%; see {diff_path})",
            ratio,
        )
    return None, ratio


def write_baseline_or_compare(
    snapshot: str,
    name: str,
    *,
    baseline_dir: pathlib.Path,
    actual_dir: pathlib.Path,
    update_baseline: bool,
) -> str | None:
    """Write or compare text/PNG visual evidence."""
    baseline_dir.mkdir(parents=True, exist_ok=True)
    actual_dir.mkdir(parents=True, exist_ok=True)
    text_path = baseline_dir / f"{name}.txt"
    image_path = baseline_dir / f"{name}.png"
    actual_text_path = actual_dir / f"{name}.txt"
    actual_image_path = actual_dir / f"{name}.png"
    diff_text_path = actual_dir / f"{name}-diff.txt"
    diff_image_path = actual_dir / f"{name}-diff.png"

    actual_text_path.write_text(snapshot, encoding="utf-8")
    actual_image = render_snapshot(snapshot)
    actual_image.save(actual_image_path)

    if update_baseline:
        text_path.write_text(snapshot, encoding="utf-8")
        actual_image.save(image_path)
        diff_text_path.write_text("", encoding="utf-8")
        return None
    if not text_path.is_file() or not image_path.is_file():
        return f"missing visual baseline: {name}"

    expected = text_path.read_text(encoding="utf-8").rstrip("\n")
    if snapshot != expected:
        diff = difflib.unified_diff(
            expected.splitlines(),
            snapshot.splitlines(),
            fromfile=str(text_path),
            tofile=str(actual_text_path),
            lineterm="",
        )
        diff_text_path.write_text("\n".join(diff), encoding="utf-8")
        return f"textual terminal snapshot mismatch: see {diff_text_path}"

    with Image.open(image_path) as image:
        baseline_image = image.convert("RGB")
    diff_error, _ = compare_images(
        actual_image,
        baseline_image,
        diff_image_path,
    )
    if diff_error:
        return diff_error
    diff_text_path.write_text("", encoding="utf-8")
    return None


def run_live_snapshot(
    *,
    baseline_dir: pathlib.Path,
    actual_dir: pathlib.Path,
    update_baseline: bool,
) -> str | None:
    """Run the nested parent/child Zsh PTY snapshot."""
    tmux_name = (
        f"crapsh-{os.getpid()}-{int(time.monotonic() * 1000)}"
    )
    session = "crapsh"
    with tempfile.TemporaryDirectory(
        prefix="crapsh-terminal-",
    ) as tmp:
        temp = pathlib.Path(tmp)
        state_dir = temp / "state"
        state_dir.mkdir(mode=0o700)
        (state_dir / "context.cache").write_text(
            "ctx=42/32768\n",
            encoding="utf-8",
        )
        fake_client = temp / "fake_crapsh.py"
        fake_client.write_text(
            "import os\n"
            "import sys\n"
            "if sys.argv[1:2] == ['context']:\n"
            "    print(os.environ.get('CRAPSH_TEST_CONTEXT', "
            "'ctx=42/32768'))\n",
            encoding="utf-8",
        )
        fake_client.chmod(0o700)
        isolated_zsh = temp / "isolated_zsh"
        isolated_zsh.write_text(
            "#!/bin/sh\n"
            "exec /usr/bin/zsh -d \"$@\"\n",
            encoding="utf-8",
        )
        isolated_zsh.chmod(0o700)

        parent_zdotdir = temp / "parent-zdotdir"
        parent_zdotdir.mkdir(mode=0o700)
        parent_zshrc = parent_zdotdir / ".zshrc"
        parent_zshrc.write_text(
            "autoload -Uz promptinit\n"
            "promptinit\n"
            "prompt adam1\n"
            "COLUMNS=80\n"
            "LINES=24\n"
            f'export CRAPSH_PY="{fake_client}"\n'
            f'export CRAPSH_STATE_DIR="{state_dir}"\n'
            "export CRAPSH_CONTEXT_GAUGE=1\n"
            "export CRAPSH_CONTEXT_MAX=32768\n"
            "export CRAPSH_CONTEXT_TIMEOUT=0.1\n"
            "export CRAPSH_WARM_ON_START=0\n"
            "export CRAPSH_TEST_CONTEXT=ctx=42/32768\n"
            f'source "{REPOSITORY_ROOT / "crapsh.zsh"}"\n',
            encoding="utf-8",
        )

        tmux_command(
            tmux_name,
            "kill-server",
            timeout=5,
        )
        environment = os.environ.copy()
        environment.update(
            {
                "TERM": "xterm-256color",
                "COLUMNS": "80",
                "LINES": "24",
                "ZDOTDIR": str(parent_zdotdir),
                "CRAPSH_PY": str(fake_client),
                "CRAPSH_STATE_DIR": str(state_dir),
                "CRAPSH_CONTEXT_GAUGE": "1",
                "CRAPSH_CONTEXT_MAX": "32768",
                "CRAPSH_CONTEXT_TIMEOUT": "0.1",
                "CRAPSH_WARM_ON_START": "0",
                "CRAPSH_TEST_CONTEXT": "ctx=42/32768",
            }
        )
        start_command = [
            "env",
            "ZDOTDIR=" + str(parent_zdotdir),
            "TERM=xterm-256color",
            "COLUMNS=80",
            "LINES=24",
            "CRAPSH_PY=" + str(fake_client),
            "CRAPSH_STATE_DIR=" + str(state_dir),
            "CRAPSH_CONTEXT_GAUGE=1",
            "CRAPSH_CONTEXT_MAX=32768",
            "CRAPSH_CONTEXT_TIMEOUT=0.1",
            "CRAPSH_WARM_ON_START=0",
            "CRAPSH_TEST_CONTEXT=ctx=42/32768",
            "zsh",
            "-d",
            "-i",
        ]
        result = tmux_command(
            tmux_name,
            "new-session",
            "-d",
            "-x",
            str(COLUMNS),
            "-y",
            str(ROWS),
            "-s",
            session,
            *start_command,
        )
        if result.returncode != 0:
            detail = result.stderr.strip() or "tmux new-session failed"
            raise TerminalSnapshotError(detail)

        try:
            wait_for_capture(
                tmux_name,
                session,
                "ctx=42/32768",
            )
            child_command = (
                f'python3 "{REPOSITORY_ROOT / "start_crapsh.py"}" '
                "--no-user-zshrc "
                "--no-warm-on-start "
                "--context-gauge-on "
                f'--py "{fake_client}" '
                f'--plugin "{REPOSITORY_ROOT / "crapsh.zsh"}" '
                f'--shell "{isolated_zsh}" '
                f'--state-dir "{state_dir}"'
            )
            tmux_command(
                tmux_name,
                "send-keys",
                "-t",
                f"{session}:0.0",
                "-l",
                child_command,
            )
            tmux_command(
                tmux_name,
                "send-keys",
                "-t",
                f"{session}:0.0",
                "Enter",
            )
            child_screen = wait_for_capture(
                tmux_name,
                session,
                "ctx=42/32768",
            )
            tmux_command(
                tmux_name,
                "send-keys",
                "-t",
                f"{session}:0.0",
                "-l",
                "exit",
            )
            tmux_command(
                tmux_name,
                "send-keys",
                "-t",
                f"{session}:0.0",
                "Enter",
            )
            time.sleep(0.5)
            parent_screen = capture_pane(tmux_name, session)
            tmux_command(
                tmux_name,
                "send-keys",
                "-t",
                f"{session}:0.0",
                "-l",
                "exit",
            )
            tmux_command(
                tmux_name,
                "send-keys",
                "-t",
                f"{session}:0.0",
                "Enter",
            )
        finally:
            tmux_command(
                tmux_name,
                "kill-server",
                timeout=5,
            )

    snapshot = canonical_snapshot(parent_screen)
    return write_baseline_or_compare(
        snapshot,
        "live",
        baseline_dir=baseline_dir,
        actual_dir=actual_dir,
        update_baseline=update_baseline,
    )


def parse_arguments(arguments: list[str] | None = None) -> argparse.Namespace:
    """Parse terminal snapshot CLI arguments."""
    parser = argparse.ArgumentParser(
        description="Run visual Crapsh terminal snapshots.",
    )
    parser.add_argument(
        "--baseline-dir",
        type=pathlib.Path,
        default=DEFAULT_BASELINE_DIR,
    )
    parser.add_argument(
        "--actual-dir",
        type=pathlib.Path,
        default=DEFAULT_ACTUAL_DIR,
    )
    parser.add_argument(
        "--update-baseline",
        action="store_true",
        help="replace baseline text and PNG artifacts",
    )
    return parser.parse_args(arguments)


def main(arguments: list[str] | None = None) -> int:
    """Run the terminal snapshot gate."""
    args = parse_arguments(arguments)
    try:
        error = run_live_snapshot(
            baseline_dir=args.baseline_dir,
            actual_dir=args.actual_dir,
            update_baseline=args.update_baseline,
        )
    except (TerminalSnapshotError, OSError, subprocess.SubprocessError) as exc:
        print(f"terminal snapshot failed: {exc}", file=sys.stderr)
        return 1
    if error:
        print(f"terminal snapshot live: Failed: {error}")
        return 1
    print("terminal snapshot live ... Ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
