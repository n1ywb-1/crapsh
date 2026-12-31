#!/usr/bin/env python3
"""plan-check: deterministic + system1 gate checker for 3-stage planning mode.

Usage:
  plan-check <stage> <plan_dir> [--system1-url URL] [--system1-model MODEL]

Stages: requirements, spec, plan

Exit codes:
  0 = all checks pass
  1 = deterministic check failed
  2 = system1 check failed
  3 = usage error
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass
class CheckResult:
    stage: str
    file: str
    line: int
    column: int
    message: str
    severity: str  # "error" or "warning"


def sha256_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    content = path.read_text(encoding="utf-8")
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def read_lines(path: Path) -> list[str]:
    if not path.is_file():
        return []
    return path.read_text(encoding="utf-8").splitlines()


def find_ids(text: str, pattern: str) -> list[str]:
    """Find all IDs matching pattern (e.g., R1, S2, P3) in text."""
    return re.findall(pattern, text)


def find_q_markers(text: str) -> list[tuple[int, str]]:
    """Find [Q1], [Q2] markers and return (line_num, marker)."""
    results = []
    for i, line in enumerate(text.splitlines(), 1):
        for match in re.finditer(r"\[Q(\d+)\]", line):
            results.append((i, match.group(0)))
    return results


def check_requirements_deterministic(lines: list[str]) -> list[CheckResult]:
    """Deterministic checks for requirements stage."""
    errors = []
    text = "\n".join(lines)

    # Check for remaining [Q*] markers
    for line_num, marker in find_q_markers(text):
        errors.append(CheckResult(
            stage="requirements",
            file="01-requirements.md",
            line=line_num,
            column=0,
            message=f"Unresolved ambiguity marker {marker}",
            severity="error",
        ))

    # Check for at least one R\d+ item
    req_ids = find_ids(text, r"R\d+")
    if not req_ids:
        errors.append(CheckResult(
            stage="requirements",
            file="01-requirements.md",
            line=1,
            column=0,
            message="No numbered requirements (R1, R2, ...) found",
            severity="error",
        ))

    return errors


def check_spec_deterministic(lines: list[str], req_lines: list[str]) -> list[CheckResult]:
    """Deterministic checks for spec stage."""
    errors = []
    text = "\n".join(lines)
    req_text = "\n".join(req_lines)

    # Check for remaining [Q*] markers
    for line_num, marker in find_q_markers(text):
        errors.append(CheckResult(
            stage="spec",
            file="02-spec.md",
            line=line_num,
            column=0,
            message=f"Unresolved gap marker {marker}",
            severity="error",
        ))

    # Check every R* in requirements appears in a covers: tag in spec
    req_ids = set(find_ids(req_text, r"R\d+"))
    covers_ids = set()
    for line in lines:
        for match in re.finditer(r"covers:\s*([A-Z]\d+(?:\s*,\s*[A-Z]\d+)*)", line):
            for id_str in match.group(1).split(","):
                covers_ids.add(id_str.strip())

    missing = req_ids - covers_ids
    for req_id in sorted(missing):
        errors.append(CheckResult(
            stage="spec",
            file="02-spec.md",
            line=1,
            column=0,
            message=f"Requirement {req_id} not covered by any spec item (covers: tag)",
            severity="error",
        ))

    return errors


def check_plan_deterministic(lines: list[str], spec_lines: list[str]) -> list[CheckResult]:
    """Deterministic checks for plan stage."""
    errors = []
    text = "\n".join(lines)
    spec_text = "\n".join(spec_lines)

    # Check every S* in spec appears in an implements: tag in plan
    spec_ids = set(find_ids(spec_text, r"S\d+"))
    implements_ids = set()
    for line in lines:
        for match in re.finditer(r"implements:\s*([A-Z]\d+(?:\s*,\s*[A-Z]\d+)*)", line):
            for id_str in match.group(1).split(","):
                implements_ids.add(id_str.strip())

    missing = spec_ids - implements_ids
    for spec_id in sorted(missing):
        errors.append(CheckResult(
            stage="plan",
            file="03-plan.md",
            line=1,
            column=0,
            message=f"Spec item {spec_id} not implemented by any plan step (implements: tag)",
            severity="error",
        ))

    return errors


def call_system1(url: str, model: str, prompt: str, timeout: float = 30.0) -> str:
    """Call system1 endpoint and return response text."""
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": "You are a strict gate checker. Reply with exactly: PASS: <reason> or FAIL: <reason>"},
            {"role": "user", "content": prompt},
        ],
        "stream": False,
        "max_tokens": 100,
        "temperature": 0,
    }
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"{url.rstrip('/')}/v1/chat/completions",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        content = body.get("choices", [{}])[0].get("message", {}).get("content", "")
        return content.strip()
    except Exception as e:
        return f"ERROR: {e}"


def check_requirements_system1(lines: list[str], url: str, model: str) -> list[CheckResult]:
    """System1 checks for requirements: each R* must be testable and unambiguous."""
    errors = []
    text = "\n".join(lines)

    # Find all R* items with their content
    req_pattern = re.compile(r"(R\d+)[:\s]*(.+?)(?=\nR\d+|\n\n|\Z)", re.DOTALL)
    for match in req_pattern.finditer(text):
        req_id = match.group(1)
        req_content = match.group(2).strip()

        # Check for vague words
        vague_words = ["fast", "clean", "intuitive", "handle errors", "robust", "scalable",
                       "efficient", "user-friendly", "seamless", "modern", "best practices"]
        found_vague = [w for w in vague_words if w.lower() in req_content.lower()]

        prompt = f"""Requirement {req_id}: {req_content}

Does this requirement contain vague/untestable wording (e.g., fast, clean, intuitive, handle errors) or lack a clear pass/fail condition? Reply PASS or FAIL: <1-line reason>."""

        response = call_system1(url, model, prompt)
        if response.startswith("FAIL"):
            # Find line number
            line_num = text[:match.start()].count("\n") + 1
            errors.append(CheckResult(
                stage="requirements",
                file="01-requirements.md",
                line=line_num,
                column=0,
                message=f"[{req_id}] {response}",
                severity="error",
            ))

    return errors


def check_spec_system1(req_lines: list[str], spec_lines: list[str], url: str, model: str) -> list[CheckResult]:
    """System1 checks for spec: each (R_i, S_covered) pair must actually specify how to satisfy R."""
    errors = []
    req_text = "\n".join(req_lines)
    spec_text = "\n".join(spec_lines)

    # Find R* in requirements
    req_items = {}
    req_pattern = re.compile(r"(R\d+)[:\s]*(.+?)(?=\nR\d+|\n\n|\Z)", re.DOTALL)
    for match in req_pattern.finditer(req_text):
        req_items[match.group(1)] = match.group(2).strip()

    # Find S* items in spec with their covers: tags
    spec_pattern = re.compile(r"(S\d+)[:\s]*(.+?)(?=\nS\d+|\n\n|\Z)", re.DOTALL)
    for match in spec_pattern.finditer(spec_text):
        spec_id = match.group(1)
        spec_content = match.group(2).strip()

        # Extract covers: tags
        covers_match = re.search(r"covers:\s*([A-Z]\d+(?:\s*,\s*[A-Z]\d+)*)", spec_content)
        if not covers_match:
            continue
        covered_reqs = [r.strip() for r in covers_match.group(1).split(",")]

        for req_id in covered_reqs:
            if req_id not in req_items:
                continue
            req_content = req_items[req_id]

            prompt = f"""Requirement {req_id}: {req_content}
Spec {spec_id} (covers {req_id}): {spec_content}

Does {spec_id} actually specify how to satisfy {req_id}, or just mention it? Reply PASS or FAIL: <1-line reason>."""

            response = call_system1(url, model, prompt)
            if response.startswith("FAIL"):
                line_num = spec_text[:match.start()].count("\n") + 1
                errors.append(CheckResult(
                    stage="spec",
                    file="02-spec.md",
                    line=line_num,
                    column=0,
                    message=f"[{spec_id} covers {req_id}] {response}",
                    severity="error",
                ))

    return errors


def check_plan_system1(spec_lines: list[str], plan_lines: list[str], url: str, model: str) -> list[CheckResult]:
    """System1 checks for plan: each P* step must be dumb-agent-ready."""
    errors = []
    plan_text = "\n".join(plan_lines)

    # Find P* steps
    step_pattern = re.compile(r"(P\d+)[:\s]*(.+?)(?=\nP\d+|\n\n|\Z)", re.DOTALL)
    for match in step_pattern.finditer(plan_text):
        step_id = match.group(1)
        step_content = match.group(2).strip()

        prompt = f"""Plan step {step_id}: {step_content}

Check this step for a dumb coding agent:
(1) exact file/symbol named?
(2) no guesswork required?
(3) concrete verification command included?
Reply PASS or FAIL: <1-line reason>."""

        response = call_system1(url, model, prompt)
        if response.startswith("FAIL"):
            line_num = plan_text[:match.start()].count("\n") + 1
            errors.append(CheckResult(
                stage="plan",
                file="03-plan.md",
                line=line_num,
                column=0,
                message=f"[{step_id}] {response}",
                severity="error",
            ))

    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description="plan-check: 3-stage gate checker")
    parser.add_argument("stage", choices=["requirements", "spec", "plan"])
    parser.add_argument("plan_dir", type=Path)
    parser.add_argument("--system1-url", default=os.environ.get("CRAPSH_SYSTEM1_URL", "http://127.0.0.1:8083"))
    parser.add_argument("--system1-model", default=os.environ.get("CRAPSH_SYSTEM1_MODEL", ""))
    parser.add_argument("--json", action="store_true", help="Output JSONL for quickfix")
    args = parser.parse_args()

    plan_dir = args.plan_dir
    if not plan_dir.is_dir():
        print(f"Plan directory not found: {plan_dir}", file=sys.stderr)
        return 3

    all_errors: list[CheckResult] = []

    # Deterministic checks
    if args.stage == "requirements":
        req_lines = read_lines(plan_dir / "01-requirements.md")
        all_errors.extend(check_requirements_deterministic(req_lines))
    elif args.stage == "spec":
        req_lines = read_lines(plan_dir / "01-requirements.md")
        spec_lines = read_lines(plan_dir / "02-spec.md")
        all_errors.extend(check_spec_deterministic(spec_lines, req_lines))
    elif args.stage == "plan":
        spec_lines = read_lines(plan_dir / "02-spec.md")
        plan_lines = read_lines(plan_dir / "03-plan.md")
        all_errors.extend(check_plan_deterministic(plan_lines, spec_lines))

    # If deterministic checks fail, don't run system1
    if all_errors:
        if args.json:
            for e in all_errors:
                print(json.dumps({
                    "file": e.file,
                    "line": e.line,
                    "col": e.column,
                    "text": f"[{e.severity.upper()}] {e.message}",
                }))
        else:
            for e in all_errors:
                print(f"{e.file}:{e.line}:{e.column}: [{e.severity.upper()}] {e.message}")
        return 1

    # System1 checks (only if model is provided)
    if args.system1_model:
        if args.stage == "requirements":
            req_lines = read_lines(plan_dir / "01-requirements.md")
            all_errors.extend(check_requirements_system1(req_lines, args.system1_url, args.system1_model))
        elif args.stage == "spec":
            req_lines = read_lines(plan_dir / "01-requirements.md")
            spec_lines = read_lines(plan_dir / "02-spec.md")
            all_errors.extend(check_spec_system1(req_lines, spec_lines, args.system1_url, args.system1_model))
        elif args.stage == "plan":
            spec_lines = read_lines(plan_dir / "02-spec.md")
            plan_lines = read_lines(plan_dir / "03-plan.md")
            all_errors.extend(check_plan_system1(spec_lines, plan_lines, args.system1_url, args.system1_model))

    if all_errors:
        if args.json:
            for e in all_errors:
                print(json.dumps({
                    "file": e.file,
                    "line": e.line,
                    "col": e.column,
                    "text": f"[{e.severity.upper()}] {e.message}",
                }))
        else:
            for e in all_errors:
                print(f"{e.file}:{e.line}:{e.column}: [{e.severity.upper()}] {e.message}")
        return 2

    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())