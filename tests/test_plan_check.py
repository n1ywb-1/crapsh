#!/usr/bin/env python3
"""Tests for plan_check.py - the 3-stage gate checker."""

from __future__ import annotations

import json
import tempfile
import subprocess
import sys
from pathlib import Path


SCRIPT = Path(__file__).parent.parent / "scripts" / "plan_check.py"


def run_check(stage: str, plan_dir: Path, system1_model: str = "") -> tuple[int, list[str]]:
    """Run plan-check and return (exit_code, output_lines)."""
    cmd = [sys.executable, str(SCRIPT), stage, str(plan_dir)]
    if system1_model:
        cmd.extend(["--system1-model", system1_model])
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    return result.returncode, result.stdout.strip().splitlines()


def test_requirements_deterministic_pass():
    """Requirements with R1, R2 and no Q markers should pass deterministic check."""
    with tempfile.TemporaryDirectory() as tmp:
        plan_dir = Path(tmp)
        (plan_dir / "01-requirements.md").write_text("""# Requirements

R1: The system must accept user input via stdin.
R2: The system must output JSON to stdout.
""")
        (plan_dir / "02-spec.md").write_text("")
        (plan_dir / "03-plan.md").write_text("")

        code, out = run_check("requirements", plan_dir)
        assert code == 0, f"Expected 0, got {code}: {out}"
        assert out == ["PASS"], f"Expected ['PASS'], got {out}"


def test_requirements_deterministic_fail_no_requirements():
    """Requirements without any R* should fail."""
    with tempfile.TemporaryDirectory() as tmp:
        plan_dir = Path(tmp)
        (plan_dir / "01-requirements.md").write_text("""# Requirements

This is just prose with no numbered requirements.
""")
        (plan_dir / "02-spec.md").write_text("")
        (plan_dir / "03-plan.md").write_text("")

        code, out = run_check("requirements", plan_dir)
        assert code == 1, f"Expected 1, got {code}: {out}"
        assert any("No numbered requirements" in line for line in out)


def test_requirements_deterministic_fail_q_marker():
    """Requirements with [Q1] should fail."""
    with tempfile.TemporaryDirectory() as tmp:
        plan_dir = Path(tmp)
        (plan_dir / "01-requirements.md").write_text("""# Requirements

R1: The system must do something. [Q1]
""")
        (plan_dir / "02-spec.md").write_text("")
        (plan_dir / "03-plan.md").write_text("")

        code, out = run_check("requirements", plan_dir)
        assert code == 1, f"Expected 1, got {code}: {out}"
        assert any("[Q1]" in line for line in out)


def test_spec_deterministic_pass():
    """Spec covering all requirements should pass."""
    with tempfile.TemporaryDirectory() as tmp:
        plan_dir = Path(tmp)
        (plan_dir / "01-requirements.md").write_text("""# Requirements

R1: The system must accept user input via stdin.
R2: The system must output JSON to stdout.
""")
        (plan_dir / "02-spec.md").write_text("""# Spec

S1: Read from stdin using sys.stdin.read(). (covers: R1)
S2: Write JSON using json.dumps() to stdout. (covers: R2)
""")
        (plan_dir / "03-plan.md").write_text("")

        code, out = run_check("spec", plan_dir)
        assert code == 0, f"Expected 0, got {code}: {out}"
        assert out == ["PASS"]


def test_spec_deterministic_fail_missing_cover():
    """Spec missing covers for R1 should fail."""
    with tempfile.TemporaryDirectory() as tmp:
        plan_dir = Path(tmp)
        (plan_dir / "01-requirements.md").write_text("""# Requirements

R1: The system must accept user input via stdin.
R2: The system must output JSON to stdout.
""")
        (plan_dir / "02-spec.md").write_text("""# Spec

S1: Write JSON using json.dumps() to stdout. (covers: R2)
""")
        (plan_dir / "03-plan.md").write_text("")

        code, out = run_check("spec", plan_dir)
        assert code == 1, f"Expected 1, got {code}: {out}"
        assert any("R1" in line and "not covered" in line for line in out)


def test_spec_deterministic_fail_q_marker():
    """Spec with [Q1] should fail."""
    with tempfile.TemporaryDirectory() as tmp:
        plan_dir = Path(tmp)
        (plan_dir / "01-requirements.md").write_text("""# Requirements

R1: The system must accept user input via stdin.
""")
        (plan_dir / "02-spec.md").write_text("""# Spec

S1: Something something. (covers: R1) [Q1]
""")
        (plan_dir / "03-plan.md").write_text("")

        code, out = run_check("spec", plan_dir)
        assert code == 1, f"Expected 1, got {code}: {out}"
        assert any("[Q1]" in line for line in out)


def test_plan_deterministic_pass():
    """Plan implementing all spec items should pass."""
    with tempfile.TemporaryDirectory() as tmp:
        plan_dir = Path(tmp)
        (plan_dir / "01-requirements.md").write_text("""# Requirements

R1: The system must accept user input via stdin.
""")
        (plan_dir / "02-spec.md").write_text("""# Spec

S1: Read from stdin using sys.stdin.read(). (covers: R1)
""")
        (plan_dir / "03-plan.md").write_text("""# Plan

P1: Create main.py with read_stdin() function. (implements: S1)
    File: main.py
    Symbol: read_stdin
    Action: Implement function reading from sys.stdin
    Verify: python3 -c "import main; print(main.read_stdin())"
""")

        code, out = run_check("plan", plan_dir)
        assert code == 0, f"Expected 0, got {code}: {out}"
        assert out == ["PASS"]


def test_plan_deterministic_fail_missing_implements():
    """Plan missing implements for S1 should fail."""
    with tempfile.TemporaryDirectory() as tmp:
        plan_dir = Path(tmp)
        (plan_dir / "01-requirements.md").write_text("""# Requirements

R1: The system must accept user input via stdin.
""")
        (plan_dir / "02-spec.md").write_text("""# Spec

S1: Read from stdin using sys.stdin.read(). (covers: R1)
""")
        (plan_dir / "03-plan.md").write_text("""# Plan

P1: Do something unrelated.
""")

        code, out = run_check("plan", plan_dir)
        assert code == 1, f"Expected 1, got {code}: {out}"
        assert any("S1" in line and "not implemented" in line for line in out)


def test_json_output_format():
    """JSON output should be valid JSONL for quickfix."""
    with tempfile.TemporaryDirectory() as tmp:
        plan_dir = Path(tmp)
        (plan_dir / "01-requirements.md").write_text("""# Requirements

R1: Something. [Q1]
""")
        (plan_dir / "02-spec.md").write_text("")
        (plan_dir / "03-plan.md").write_text("")

        cmd = [sys.executable, str(SCRIPT), "requirements", str(plan_dir), "--json"]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        assert result.returncode == 1

        # Each line should be valid JSON
        for line in result.stdout.strip().splitlines():
            if line:
                data = json.loads(line)
                assert "file" in data
                assert "line" in data
                assert "col" in data
                assert "text" in data


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-v"]))