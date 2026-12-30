#!/usr/bin/env python3
"""Focused safety and sandbox tests for Crapsh autopilot."""

from __future__ import annotations

import pathlib
import subprocess
import textwrap
import tempfile
import unittest
from unittest import mock
import argparse
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
import shutil

import autopilot
import crapsh
import planui
import start_crapsh


def bubblewrap_available() -> bool:
    """Return whether Bubblewrap can create an isolated test namespace."""
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        return False
    try:
        probe = subprocess.run(
            [bwrap, "--ro-bind", "/", "/", "true"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return probe.returncode == 0


# Git exports these to pre-commit hooks. Throwaway repositories created by the
# tests below must not resolve against the enclosing repository, or Git would
# rewrite that repository's config and index.
_INHERITED_GIT_VARS = (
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


def hermetic_git_env() -> dict[str, str]:
    """Return an environment that isolates Git from the enclosing repository."""
    environment = dict(os.environ)
    for name in _INHERITED_GIT_VARS:
        environment.pop(name, None)
    return environment


class TestAutopilotPolicy(unittest.TestCase):
    """Verify deterministic policy around model risk output."""

    def test_parse_proposal_accepts_one_strict_action(self) -> None:
        proposal = autopilot.parse_proposal(
            {
                "status": "continue",
                "reason": "Run the focused test",
                "action": {
                    "label": "Test parser",
                    "cmd": "python3 -m unittest -v test_parser.py",
                },
            }
        )
        self.assertEqual(proposal.status, "continue")
        self.assertEqual(
            proposal.command,
            "python3 -m unittest -v test_parser.py",
        )

    def test_parse_proposal_accepts_visible_internal_plan(self) -> None:
        proposal = autopilot.parse_proposal(
            {
                "status": "continue",
                "reason": "Inspect then verify",
                "plan": [
                    "Inspect the staged diff",
                    "Run the focused parser tests",
                ],
                "action": {
                    "label": "Diff staged files",
                    "cmd": "git diff --cached",
                },
            }
        )
        self.assertEqual(
            proposal.plan,
            (
                "Inspect the staged diff",
                "Run the focused parser tests",
            ),
        )

    def test_parse_proposal_rejects_multiple_actions_and_unsafe_shapes(
        self,
    ) -> None:
        invalid_payloads: list[object] = [
            {"status": "continue", "actions": [{"cmd": "git status"}]},
            {
                "status": "continue",
                "action": {"cmd": ""},
            },
            {
                "status": "continue",
                "action": {"cmd": "git status\nmake"},
            },
            {"status": "done"},
            {"status": "blocked", "reason": ""},
        ]
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    autopilot.parse_proposal(payload)

    def test_policy_accepts_confident_read_only_and_mutating_actions(
        self,
    ) -> None:
        policy = autopilot.AutopilotPolicy(risk_threshold=0.75)
        read_only = autopilot.RiskDecision(
            choice="read_only",
            probabilities={
                "read_only": 0.91,
                "mutating": 0.05,
                "destructive": 0.02,
                "unclear": 0.02,
            },
        )
        mutating = autopilot.RiskDecision(
            choice="mutating",
            probabilities={
                "read_only": 0.08,
                "mutating": 0.84,
                "destructive": 0.04,
                "unclear": 0.04,
            },
        )
        self.assertTrue(policy.evaluate("git status", read_only).allowed)
        self.assertTrue(
            policy.evaluate(
                "python3 -m compileall -q src",
                mutating,
            ).allowed
        )

    def test_policy_rejects_destructive_unclear_low_confidence_and_denied(
        self,
    ) -> None:
        policy = autopilot.AutopilotPolicy(risk_threshold=0.75)
        destructive = autopilot.RiskDecision(
            choice="destructive",
            probabilities={
                "read_only": 0.01,
                "mutating": 0.03,
                "destructive": 0.95,
                "unclear": 0.01,
            },
        )
        low_confidence = autopilot.RiskDecision(
            choice="read_only",
            probabilities={
                "read_only": 0.51,
                "mutating": 0.21,
                "destructive": 0.14,
                "unclear": 0.14,
            },
        )
        decisions = (
            policy.evaluate("rm -rf build", destructive),
            policy.evaluate("do something ambiguous", low_confidence),
            policy.evaluate("sudo reboot", low_confidence),
            policy.evaluate("git reset --hard HEAD", low_confidence),
            policy.evaluate("curl http://example.test", low_confidence),
            policy.evaluate("git clean -fdx", low_confidence),
        )
        self.assertTrue(
            all(not decision.allowed for decision in decisions)
        )

    def test_policy_allows_deterministically_safe_uncertain_commands(
        self,
    ) -> None:
        policy = autopilot.AutopilotPolicy(risk_threshold=0.75)
        uncertain = autopilot.RiskDecision(
            choice="unclear",
            probabilities={
                "read_only": 0.33,
                "mutating": 0.15,
                "destructive": 0.14,
                "unclear": 0.38,
            },
        )
        self.assertTrue(policy.evaluate("git status", uncertain).allowed)
        self.assertTrue(
            policy.evaluate(
                "python3 -m unittest -v test_parser.py",
                uncertain,
            ).allowed
        )
        self.assertFalse(
            policy.evaluate("do something ambiguous", uncertain).allowed
        )

    def test_policy_allows_safe_find_pipeline_as_uncertain_unclear(
        self,
    ) -> None:
        policy = autopilot.AutopilotPolicy(risk_threshold=0.75)
        uncertain = autopilot.RiskDecision(
            choice="unclear",
            probabilities={
                "read_only": 0.33,
                "mutating": 0.15,
                "destructive": 0.14,
                "unclear": 0.38,
            },
        )
        command = (
            "find . -maxdepth 2 -name '*.py' "
            "-not -path '*/.*' | head -50"
        )
        self.assertTrue(policy.evaluate(command, uncertain).allowed)

    def test_exact_allowlist_bypasses_unclear_but_not_denylist(
        self,
    ) -> None:
        policy = autopilot.AutopilotPolicy(
            risk_threshold=0.75,
            allowlist=frozenset(
                {
                    "find . -type d -name '.*' "
                    "-prune -o -type f -name '*.py' -print",
                }
            ),
        )
        uncertain = autopilot.RiskDecision(
            choice="unclear",
            probabilities={
                "read_only": 0.30,
                "mutating": 0.12,
                "destructive": 0.15,
                "unclear": 0.43,
            },
        )
        allowed = "find . -type d -name '.*' -prune -o -type f -name '*.py' -print"
        self.assertTrue(policy.evaluate(allowed, uncertain).allowed)
        denied = "rm -rf build"
        denied_policy = autopilot.AutopilotPolicy(
            risk_threshold=0.75,
            allowlist=frozenset({denied}),
        )
        self.assertFalse(denied_policy.evaluate(denied, uncertain).allowed)

    def test_allowlist_add_list_remove_and_clear_persist_owner_only(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            allowlist = pathlib.Path(tmp) / "autopilot.allow.json"
            command = "git diff --cached"
            added = autopilot.allow_command(command, allowlist)
            self.assertTrue(added)
            self.assertEqual(
                autopilot.list_allowed_commands(allowlist),
                (command,),
            )
            self.assertEqual(
                allowlist.stat().st_mode & 0o777,
                0o600,
            )
            removed = autopilot.deny_command(command, allowlist)
            self.assertTrue(removed)
            self.assertEqual(
                autopilot.list_allowed_commands(allowlist),
                (),
            )

    def test_top_level_command_flag_does_not_hijack_subcommand(
        self,
    ) -> None:
        """The top-level -c/--command one-shot flag must not shadow subcommand args."""
        args = crapsh.build_parser().parse_args(
            [
                "autopilot-allow",
                "--allowlist",
                "/tmp/unused-allowlist.json",
                "--cmd",
                "git diff --cached",
            ]
        )
        self.assertEqual(args.subcmd, "autopilot-allow")
        self.assertIsNone(getattr(args, "command", None))
        self.assertEqual(args.cmd, "git diff --cached")

    def test_crapsh_allow_command_cli_persists_and_lists(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            allowlist = pathlib.Path(tmp) / "autopilot.allow.json"
            args = crapsh.build_parser().parse_args(
                [
                    "autopilot-allow",
                    "--allowlist",
                    str(allowlist),
                    "--cmd",
                    "git diff --cached",
                ]
            )
            self.assertEqual(args.subcmd, "autopilot-allow")
            rc = crapsh.main(
                [
                    "autopilot-allow",
                    "--allowlist",
                    str(allowlist),
                    "--cmd",
                    "git diff --cached",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(
                autopilot.list_allowed_commands(allowlist),
                ("git diff --cached",),
            )
            autopilot.allow_command("git status", allowlist)
            autopilot.allow_command("git diff --cached", allowlist)
            autopilot.clear_allowlist(allowlist)
            self.assertEqual(
                autopilot.list_allowed_commands(allowlist),
                (),
            )

    def test_policy_never_overrides_high_destructive_probability(
        self,
    ) -> None:
        policy = autopilot.AutopilotPolicy(risk_threshold=0.75)
        uncertain = autopilot.RiskDecision(
            choice="unclear",
            probabilities={
                "read_only": 0.32,
                "mutating": 0.10,
                "destructive": 0.40,
                "unclear": 0.18,
            },
        )
        self.assertFalse(
            policy.evaluate("git status", uncertain).allowed
        )

    def test_run_guard_stops_after_three_strikes_and_repeated_action(
        self,
    ) -> None:
        guard = autopilot.RunGuard(max_failures=3, max_steps=20)
        self.assertFalse(guard.note_strike("python3 -m unittest"))
        self.assertFalse(guard.note_strike("python3 -m unittest"))
        self.assertTrue(guard.note_strike("python3 -m unittest"))
        self.assertEqual(guard.failures, 3)

    def test_run_guard_resets_failures_after_success(self) -> None:
        guard = autopilot.RunGuard(max_failures=3, max_steps=20)
        guard.note_strike("first attempt")
        guard.note_success("git diff --check")
        self.assertEqual(guard.failures, 0)
        self.assertFalse(guard.limit_reached())

    def test_autopilot_next_returns_ready_after_confident_risk(
        self,
    ) -> None:
        node = crapsh.Node(
            "lemur",
            "http://127.0.0.1:8080",
            "qwen4-swift-iq4-xs",
            30.0,
        )
        args = argparse.Namespace(
            cwd=".",
            goal="verify the parser",
            last_cmd="",
            exit_code=0,
            git_status="",
            history="",
            output_tail="",
            step=0,
        )
        generated = json.dumps(
            {
                "status": "continue",
                "reason": "Run the focused parser test",
                "action": {
                    "label": "Test parser",
                    "cmd": "python3 -m unittest -v test_parser.py",
                },
            }
        )
        probabilities = {
            "read_only": 0.91,
            "mutating": 0.05,
            "destructive": 0.02,
            "unclear": 0.02,
        }
        with (
            mock.patch(
                "crapsh.generate_local",
                return_value=(generated, "lemur"),
            ) as generate,
            mock.patch(
                "crapsh.call_risk",
                return_value=("read_only", probabilities),
            ),
        ):
            output = io.StringIO()
            with redirect_stdout(output):
                rc = crapsh.cmd_autopilot_next(node, args)
        result = json.loads(output.getvalue())
        self.assertEqual(rc, 0)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(
            result["action"]["cmd"],
            "python3 -m unittest -v test_parser.py",
        )
        self.assertEqual(result["risk"]["choice"], "read_only")
        self.assertTrue(generate.call_args.kwargs["reasoning"])
        self.assertEqual(generate.call_args.kwargs["max_tokens"], 1024)

    def test_autopilot_next_blocks_destructive_or_deterministically_denied(
        self,
    ) -> None:
        node = crapsh.Node(
            "lemur",
            "http://127.0.0.1:8080",
            "qwen4-swift-iq4-xs",
            30.0,
        )
        args = argparse.Namespace(
            cwd=".",
            goal="repair the project",
            last_cmd="",
            exit_code=0,
            git_status="",
            history="",
            output_tail="",
            step=0,
        )
        cases = (
            (
                "rm -rf build",
                "destructive",
                {
                    "read_only": 0.01,
                    "mutating": 0.02,
                    "destructive": 0.96,
                    "unclear": 0.01,
                },
            ),
            (
                "sudo apt upgrade",
                "read_only",
                {
                    "read_only": 0.98,
                    "mutating": 0.01,
                    "destructive": 0.005,
                    "unclear": 0.005,
                },
            ),
        )
        for command, choice, probabilities in cases:
            with self.subTest(command=command):
                generated = json.dumps(
                    {
                        "status": "continue",
                        "reason": "Try this command",
                        "action": {"label": "Next", "cmd": command},
                    }
                )
                with (
                    mock.patch(
                        "crapsh.generate_local",
                        return_value=(generated, "lemur"),
                    ),
                    mock.patch(
                        "crapsh.call_risk",
                        return_value=(choice, probabilities),
                    ),
                ):
                    output = io.StringIO()
                    with redirect_stdout(output):
                        rc = crapsh.cmd_autopilot_next(node, args)
                result = json.loads(output.getvalue())
                self.assertEqual(rc, 0)
                self.assertEqual(result["status"], "blocked")

    def test_autopilot_next_accepts_terminal_model_status_without_risk(
        self,
    ) -> None:
        node = crapsh.Node(
            "lemur",
            "http://127.0.0.1:8080",
            "qwen4-swift-iq4-xs",
            30.0,
        )
        args = argparse.Namespace(
            cwd=".",
            goal="verify the parser",
            last_cmd="python3 -m unittest",
            exit_code=0,
            git_status="",
            history="",
            output_tail="OK",
            step=1,
        )
        generated = json.dumps(
            {
                "status": "done",
                "reason": "The focused suite passes",
            }
        )
        with (
            mock.patch(
                "crapsh.generate_local",
                return_value=(generated, "lemur"),
            ),
            mock.patch("crapsh.call_risk") as risk,
        ):
            output = io.StringIO()
            with redirect_stdout(output):
                rc = crapsh.cmd_autopilot_next(node, args)
        result = json.loads(output.getvalue())
        self.assertEqual(rc, 0)
        self.assertEqual(result["status"], "done")
        risk.assert_not_called()

    def test_autopilot_next_risks_a_planner_script_as_one_action(
        self,
    ) -> None:
        node = crapsh.Node(
            "lemur",
            "http://127.0.0.1:8080",
            "qwen4-swift-iq4-xs",
            30.0,
        )
        with tempfile.TemporaryDirectory() as tmp:
            script_file = pathlib.Path(tmp) / "plan.zsh"
            script_file.write_text(
                "#!/usr/bin/env zsh\ngit status\n"
                "python3 -m unittest -v test_parser.py\n",
                encoding="utf-8",
            )
            args = argparse.Namespace(
                cwd=tmp,
                goal="execute the planner script",
                last_cmd="",
                exit_code=0,
                git_status="",
                history="",
                output_tail="",
                step=0,
                script_file=script_file,
            )
            probabilities = {
                "read_only": 0.15,
                "mutating": 0.80,
                "destructive": 0.02,
                "unclear": 0.03,
            }
            with (
                mock.patch("crapsh.generate_local") as generate,
                mock.patch(
                    "crapsh.call_risk",
                    return_value=("mutating", probabilities),
                ) as risk,
            ):
                output = io.StringIO()
                with redirect_stdout(output):
                    rc = crapsh.cmd_autopilot_next(node, args)
        result = json.loads(output.getvalue())
        self.assertEqual(rc, 0)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(
            pathlib.Path(result["script_file"]),
            script_file.resolve(),
        )
        generate.assert_not_called()
        self.assertIn(
            "python3 -m unittest",
            risk.call_args.args[1]["state"],
        )

    def test_launcher_exposes_autopilot_safety_defaults_and_overrides(
        self,
    ) -> None:
        defaults = start_crapsh.build_environment({})
        self.assertEqual(defaults["CRAPSH_AUTOPILOT_DELAY"], "5")
        self.assertEqual(defaults["CRAPSH_AUTOPILOT_MAX_STEPS"], "50")
        self.assertEqual(defaults["CRAPSH_AUTOPILOT_TIMEOUT"], "3600")
        self.assertEqual(defaults["CRAPSH_AUTOPILOT_MAX_FAILURES"], "3")
        self.assertEqual(
            defaults["CRAPSH_AUTOPILOT_RISK_THRESHOLD"],
            "0.75",
        )
        self.assertEqual(
            defaults["CRAPSH_AUTOPILOT_REASONING"],
            "1",
        )
        self.assertEqual(
            defaults["CRAPSH_AUTOPILOT_MAX_TOKENS"],
            "1024",
        )
        self.assertEqual(
            defaults["CRAPSH_AUTOPILOT_REASONING_STREAM"],
            "1",
        )
        self.assertEqual(defaults["CRAPSH_AUTOPILOT_KEY"], "^Xa")

        parsed = start_crapsh.parse_arguments(
            [
                "--autopilot-delay",
                "7",
                "--autopilot-max-steps",
                "9",
                "--autopilot-timeout",
                "120",
                "--autopilot-max-failures",
                "2",
                "--autopilot-risk-threshold",
                "0.9",
                "--no-autopilot-reasoning",
                "--no-stream-autopilot-reasoning",
                "--autopilot-max-tokens",
                "1024",
                "--no-autopilot-backup",
                "--autopilot-backup-dir",
                "/tmp/crapsh-custom-backups",
                "--autopilot-allowlist",
                "/tmp/crapsh-autopilot.allow.json",
                "--autopilot-key",
                "^Xq",
            ]
        )
        settings = start_crapsh.load_settings(parsed, {})
        environment = start_crapsh.build_environment({}, settings)
        self.assertEqual(environment["CRAPSH_AUTOPILOT_DELAY"], "7")
        self.assertEqual(environment["CRAPSH_AUTOPILOT_MAX_STEPS"], "9")
        self.assertEqual(environment["CRAPSH_AUTOPILOT_TIMEOUT"], "120")
        self.assertEqual(environment["CRAPSH_AUTOPILOT_MAX_FAILURES"], "2")
        self.assertEqual(
            environment["CRAPSH_AUTOPILOT_RISK_THRESHOLD"],
            "0.9",
        )
        self.assertEqual(
            environment["CRAPSH_AUTOPILOT_REASONING"],
            "0",
        )
        self.assertEqual(
            environment["CRAPSH_AUTOPILOT_MAX_TOKENS"],
            "1024",
        )
        self.assertEqual(
            environment["CRAPSH_AUTOPILOT_REASONING_STREAM"],
            "0",
        )
        self.assertEqual(
            defaults["CRAPSH_AUTOPILOT_BACKUP"],
            "1",
        )
        self.assertTrue(
            environment["CRAPSH_AUTOPILOT_BACKUP_DIR"].startswith("/")
        )
        self.assertEqual(environment["CRAPSH_AUTOPILOT_BACKUP"], "0")
        self.assertEqual(
            environment["CRAPSH_AUTOPILOT_BACKUP_DIR"],
            "/tmp/crapsh-custom-backups",
        )
        self.assertEqual(
            environment["CRAPSH_AUTOPILOT_ALLOWLIST"],
            "/tmp/crapsh-autopilot.allow.json",
        )
        self.assertEqual(environment["CRAPSH_AUTOPILOT_KEY"], "^Xq")


class TestAutopilotSandbox(unittest.TestCase):
    """Verify Bubblewrap confinement and execution failure behavior."""

    def test_bwrap_command_is_network_isolated_and_workspace_only(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = pathlib.Path(tmp).resolve()
            command = autopilot.build_bwrap_command(
                workspace=workspace,
                bwrap=pathlib.Path("/usr/bin/bwrap"),
                shell=pathlib.Path("/usr/bin/zsh"),
            )
        self.assertIn("--unshare-all", command)
        self.assertIn("--clearenv", command)
        self.assertIn("--new-session", command)
        self.assertIn("--die-with-parent", command)
        self.assertIn("--ro-bind", command)
        self.assertIn("--bind", command)
        self.assertNotIn("--share-net", command)
        bind_index = command.index("--bind")
        self.assertEqual(command[bind_index + 1], str(workspace))
        self.assertEqual(command[bind_index + 2], str(workspace))
        self.assertEqual(command[-3:], ["/usr/bin/zsh", "-e", "-s"])

    def test_missing_bwrap_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = pathlib.Path(tmp)
            with mock.patch(
                "autopilot.subprocess.run",
            ) as run:
                with self.assertRaises(autopilot.SandboxError):
                    autopilot.run_sandboxed(
                        "printf 'never run\\n'",
                        workspace=workspace,
                        bwrap=pathlib.Path("/missing/bwrap"),
                    )
            run.assert_not_called()

    def test_workspace_backup_preserves_dirty_and_untracked_files(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            source = root / "source"
            backups = root / "backups"
            source.mkdir()
            subprocess.run(
                ["/usr/bin/git", "init", str(source)],
                check=True,
                capture_output=True,
                text=True,
                env=hermetic_git_env(),
            )
            subprocess.run(
                [
                    "/usr/bin/git",
                    "-C",
                    str(source),
                    "config",
                    "user.email",
                    "test@example.invalid",
                ],
                check=True,
                env=hermetic_git_env(),
            )
            subprocess.run(
                [
                    "/usr/bin/git",
                    "-C",
                    str(source),
                    "config",
                    "user.name",
                    "Test User",
                ],
                check=True,
                env=hermetic_git_env(),
            )
            tracked = source / "tracked.txt"
            tracked.write_text("before\n", encoding="utf-8")
            subprocess.run(
                ["/usr/bin/git", "-C", str(source), "add", "."],
                check=True,
                env=hermetic_git_env(),
            )
            subprocess.run(
                [
                    "/usr/bin/git",
                    "-C",
                    str(source),
                    "commit",
                    "-m",
                    "initial",
                ],
                check=True,
                capture_output=True,
                text=True,
                env=hermetic_git_env(),
            )
            tracked.write_text("after\n", encoding="utf-8")
            (source / "untracked.txt").write_text(
                "private workspace data\n",
                encoding="utf-8",
            )

            result = autopilot.create_workspace_backup(
                workspace=source,
                backup_root=backups,
            )

            backup = result.path
            self.assertTrue((backup / ".git").is_dir())
            self.assertEqual(
                (backup / "tracked.txt").read_text(encoding="utf-8"),
                "after\n",
            )
            self.assertEqual(
                (backup / "untracked.txt").read_text(encoding="utf-8"),
                "private workspace data\n",
            )
            status = subprocess.run(
                [
                    "/usr/bin/git",
                    "-C",
                    str(backup),
                    "status",
                    "--short",
                ],
                check=True,
                capture_output=True,
                text=True,
                env=hermetic_git_env(),
            )
            self.assertIn(" M tracked.txt", status.stdout)
            self.assertIn("?? untracked.txt", status.stdout)
            self.assertEqual(
                backups.stat().st_mode & 0o777,
                0o700,
            )
            second = autopilot.create_workspace_backup(
                workspace=source,
                backup_root=backups,
            )
            self.assertTrue(second.incremental)
            self.assertEqual(
                (backup / "tracked.txt").stat().st_ino,
                (second.path / "tracked.txt").stat().st_ino,
            )
            self.assertEqual(
                (backup / ".git" / "HEAD").stat().st_ino,
                (second.path / ".git" / "HEAD").stat().st_ino,
            )

    def test_workspace_backup_rejects_destination_inside_workspace(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = pathlib.Path(tmp) / "project"
            workspace.mkdir()
            with self.assertRaises(autopilot.BackupError):
                autopilot.create_workspace_backup(
                    workspace=workspace,
                    backup_root=workspace / "backups",
                )

    def test_workspace_backup_is_incremental_after_first_snapshot(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            workspace = root / "workspace"
            backups = root / "backups"
            workspace.mkdir()
            unchanged = workspace / "unchanged.txt"
            changed = workspace / "changed.txt"
            unchanged.write_text("stable\n", encoding="utf-8")
            changed.write_text("before\n", encoding="utf-8")

            first = autopilot.create_workspace_backup(
                workspace=workspace,
                backup_root=backups,
            )
            changed.write_text("after\n", encoding="utf-8")
            second = autopilot.create_workspace_backup(
                workspace=workspace,
                backup_root=backups,
            )

            self.assertFalse(first.incremental)
            self.assertTrue(second.incremental)
            self.assertEqual(
                (first.path / "unchanged.txt").stat().st_ino,
                (second.path / "unchanged.txt").stat().st_ino,
            )
            self.assertNotEqual(
                (first.path / "changed.txt").stat().st_ino,
                (second.path / "changed.txt").stat().st_ino,
            )
            self.assertEqual(
                hashlib.sha256(
                    (first.path / "changed.txt").read_bytes()
                ).hexdigest(),
                hashlib.sha256(b"before\n").hexdigest(),
            )
            self.assertEqual(
                hashlib.sha256(
                    (second.path / "changed.txt").read_bytes()
                ).hexdigest(),
                hashlib.sha256(b"after\n").hexdigest(),
            )

    def test_workspace_change_report_compares_backup_to_current_files(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            workspace = root / "workspace"
            workspace.mkdir()
            (workspace / "modified.txt").write_text(
                "before\n",
                encoding="utf-8",
            )
            (workspace / "removed.txt").write_text(
                "remove\n",
                encoding="utf-8",
            )
            backup = autopilot.create_workspace_backup(
                workspace=workspace,
                backup_root=root / "backups",
            )
            (workspace / "modified.txt").write_text(
                "after\n",
                encoding="utf-8",
            )
            (workspace / "removed.txt").unlink()
            (workspace / "added.txt").write_text(
                "added\n",
                encoding="utf-8",
            )
            report = autopilot.create_change_report(
                workspace=workspace,
                backup=backup.path,
            )
            self.assertEqual(report.added, ("added.txt",))
            self.assertEqual(report.modified, ("modified.txt",))
            self.assertEqual(report.removed, ("removed.txt",))
            self.assertTrue(report.path.is_file())
            report_payload = json.loads(
                report.path.read_text(encoding="utf-8")
            )
            self.assertEqual(
                report_payload["modified"],
                ["modified.txt"],
            )

    def test_workspace_must_not_contain_the_home_directory(self) -> None:
        with mock.patch("autopilot.subprocess.run") as run:
            for workspace in (pathlib.Path("/"), pathlib.Path.home()):
                with self.subTest(workspace=workspace):
                    with self.assertRaises(autopilot.SandboxError):
                        autopilot.run_sandboxed(
                            "printf 'never run\\n'",
                            workspace=workspace,
                            bwrap=pathlib.Path("/usr/bin/bwrap"),
                        )
        run.assert_not_called()

    def test_sandbox_preserves_process_exit_status(self) -> None:
        completed: subprocess.CompletedProcess[str] = (
            subprocess.CompletedProcess(["bwrap"], 23)
        )
        with tempfile.TemporaryDirectory() as tmp:
            workspace = pathlib.Path(tmp)
            with mock.patch(
                "autopilot.subprocess.run",
                return_value=completed,
            ) as run:
                rc = autopilot.run_sandboxed(
                    "exit 23\n",
                    workspace=workspace,
                    bwrap=pathlib.Path("/usr/bin/bwrap"),
                    shell=pathlib.Path("/usr/bin/zsh"),
                )
        self.assertEqual(rc, 23)
        self.assertEqual(run.call_args.kwargs["input"], "exit 23\n")

    def test_crapsh_autopilot_run_preserves_sandbox_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            script = root / "step.zsh"
            script.write_text("printf 'step\\n'\n", encoding="utf-8")
            args = argparse.Namespace(
                script_file=script,
                cwd=str(root),
                bwrap=pathlib.Path("/usr/bin/bwrap"),
                shell=pathlib.Path("/usr/bin/zsh"),
            )
            with mock.patch(
                "autopilot.run_sandboxed",
                return_value=17,
            ) as run:
                rc = crapsh.cmd_autopilot_run(args)
        self.assertEqual(rc, 17)
        run.assert_called_once_with(
            "printf 'step\\n'\n",
            workspace=root.resolve(),
            bwrap=pathlib.Path("/usr/bin/bwrap"),
            shell=pathlib.Path("/usr/bin/zsh"),
        )

    def test_crapsh_parser_exposes_autopilot_run(self) -> None:
        args = crapsh.build_parser().parse_args(
            [
                "autopilot-run",
                "--script-file",
                "step.zsh",
                "--cwd",
                ".",
            ]
        )
        self.assertEqual(args.subcmd, "autopilot-run")
        self.assertEqual(args.script_file, pathlib.Path("step.zsh"))

    def test_crapsh_parser_exposes_backup_and_report_commands(
        self,
    ) -> None:
        backup = crapsh.build_parser().parse_args(
            ["autopilot-backup", "--cwd", "."]
        )
        report = crapsh.build_parser().parse_args(
            [
                "autopilot-report",
                "--cwd",
                ".",
                "--backup",
                "/tmp/backup",
            ]
        )
        self.assertEqual(backup.subcmd, "autopilot-backup")
        self.assertEqual(report.subcmd, "autopilot-report")

    def test_crapsh_parser_exposes_autopilot_next(self) -> None:
        args = crapsh.build_parser().parse_args(
            [
                "autopilot-next",
                "--cwd",
                ".",
                "--goal",
                "verify the parser",
            ]
        )
        self.assertEqual(args.subcmd, "autopilot-next")
        self.assertEqual(args.goal, "verify the parser")

    def test_planui_launches_saved_plan_through_autopilot_command(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            command = root / "command.zsh"
            command.write_text("git status\n", encoding="utf-8")
            completed: subprocess.CompletedProcess[str] = (
                subprocess.CompletedProcess([], 0)
            )
            with mock.patch(
                "planui.subprocess.run",
                return_value=completed,
            ) as run:
                rc = planui._run_autopilot_script(
                    command,
                    cwd=root,
                    shell=pathlib.Path("/usr/bin/zsh"),
                )
        self.assertEqual(rc, 0)
        argv = run.call_args.args[0]
        self.assertEqual(argv[0:3], ["/usr/bin/zsh", "-f", "-c"])
        self.assertIn('source "$1"', argv[3])
        self.assertIn('autopilot --script "$2"', argv[3])
        self.assertEqual(
            pathlib.Path(argv[-2:][1]),
            command,
        )

    def test_plan_nvim_exposes_autopilot_action(self) -> None:
        source = pathlib.Path(__file__).with_name(
            "plan_nvim.lua"
        ).read_text(encoding="utf-8")
        self.assertIn('"<F3>"', source)
        self.assertIn("autopilot_translated", source)
        self.assertIn('writefile({ "autopilot" }', source)

    @unittest.skipUnless(
        bubblewrap_available(),
        "Bubblewrap is unavailable",
    )
    def test_live_bwrap_allows_only_workspace_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = pathlib.Path(tmp)
            host_ssh = pathlib.Path.home() / ".ssh"
            rc = autopilot.run_sandboxed(
                "printf 'sandboxed\\n' > result.txt\n"
                f"test ! -e {host_ssh.as_posix()!r}\n",
                workspace=workspace,
            )
            self.assertEqual(
                (workspace / "result.txt").read_text(encoding="utf-8"),
                "sandboxed\n",
            )
        self.assertEqual(rc, 0)

    @unittest.skipUnless(
        bubblewrap_available(),
        "Bubblewrap is unavailable",
    )
    def test_live_bwrap_supports_a_home_workspace_mount(self) -> None:
        with tempfile.TemporaryDirectory(
            prefix="crapsh-sandbox-",
            dir=pathlib.Path.home(),
        ) as tmp:
            workspace = pathlib.Path(tmp)
            rc = autopilot.run_sandboxed(
                "printf 'home-workspace\\n' > result.txt\n",
                workspace=workspace,
            )
            self.assertEqual(
                (workspace / "result.txt").read_text(encoding="utf-8"),
                "home-workspace\n",
            )
        self.assertEqual(rc, 0)

    @unittest.skipUnless(
        bubblewrap_available()
        and pathlib.Path("/usr/bin/git").is_file(),
        "Bubblewrap or Git is unavailable",
    )
    def test_live_bwrap_supports_a_separate_git_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            workspace = root / "project"
            git_dir = root / "administration" / "git"
            workspace.mkdir()
            git_dir.parent.mkdir()
            initialized = subprocess.run(
                [
                    "/usr/bin/git",
                    "init",
                    "--separate-git-dir",
                    str(git_dir),
                    str(workspace),
                ],
                capture_output=True,
                text=True,
                check=False,
                env=hermetic_git_env(),
            )
            self.assertEqual(
                initialized.returncode,
                0,
                initialized.stderr,
            )
            rc = autopilot.run_sandboxed(
                "git status --short\n",
                workspace=workspace,
            )
        self.assertEqual(rc, 0)

    def test_zsh_autopilot_is_explicit_and_bound_to_a_widget(
        self,
    ) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        proc = subprocess.run(
            [
                "zsh",
                "-f",
                "-c",
                (
                    f'source "{zsh_file}"; '
                    "whence -w autopilot; "
                    'bindkey "^Xa"'
                ),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("autopilot: function", proc.stdout)
        self.assertIn("_crapsh_autopilot_widget", proc.stdout)

    def test_zsh_spinner_keeps_reasoning_output_outside_clear_path(
        self,
    ) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        source_text = zsh_file.read_text(encoding="utf-8")
        self.assertIn(
            "reasoning_started=0",
            source_text,
        )
        self.assertIn(
            "if (( reasoning_started == 0));",
            source_text,
        )
        self.assertIn(
            '"crapsh: autopilot planning" ]]',
            source_text,
        )
        self.assertIn(
            "else\n    printf '\\r\\033[2K'",
            source_text,
        )

    def test_zsh_spinner_runs_during_prefill_until_reasoning_marker(
        self,
    ) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            marker = pathlib.Path(tmp) / "reasoning.started"
            code = (
                f'source "{zsh_file}"\n'
                f'CRAPSH_AUTOPILOT_REASONING_STREAM=1\n'
                f'CRAPSH_AUTOPILOT_REASONING_MARKER="{marker}"\n'
                '_crapsh_run_spinner '
                f'"{tmp}/spinner.out" '
                '"crapsh: autopilot planning" '
                'zsh -c '
                "'sleep 0.3; printf started > "
                f'"{marker}"\'\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
            )
            marker_exists = marker.is_file()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(marker_exists)
        self.assertIn("⠋", proc.stderr)
        self.assertNotIn("[crapsh autopilot] reasoning:", proc.stderr)

    def test_zsh_autopilot_turn_status_includes_timestamp_context_and_plan(
        self,
    ) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        code = (
            f'source "{zsh_file}"\n'
            '_crapsh_autopilot_turn_status 2 '
            '\'{"plan":["Inspect staged diff","Run focused tests"]}\'\n'
        )
        proc = subprocess.run(
            ["zsh", "-f", "-c", code],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("[crapsh autopilot 2]", proc.stdout)
        self.assertRegex(proc.stdout, r"20\d{2}-\d{2}-\d{2}")
        self.assertIn("ctx=", proc.stdout)
        self.assertIn("1. Inspect staged diff", proc.stdout)
        self.assertIn("2. Run focused tests", proc.stdout)

    def test_zsh_autopilot_allow_and_deny_commands_persist(
        self,
    ) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            allowlist = root / "autopilot.allow.json"
            real_client = pathlib.Path(__file__).with_name("crapsh.py")
            code = (
                f'source "{zsh_file}"\n'
                f'CRAPSH_PY="{real_client}"\n'
                f'CRAPSH_AUTOPILOT_ALLOWLIST="{allowlist}"\n'
                'autopilot allow "git diff --cached"\n'
                'autopilot allow --show\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
                cwd=tmp,
            )
            allowlist_exists = allowlist.exists()
        self.assertEqual(
            proc.returncode,
            0,
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
        )
        self.assertIn(
            "git diff --cached",
            proc.stdout,
        )
        self.assertTrue(
            allowlist_exists,
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
        )

    def test_zsh_autopilot_creates_backup_and_prints_end_report(
        self,
    ) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            fake_client = root / "fake_crapsh.py"
            backup_marker = root / "backup-called"
            report_marker = root / "report-called"
            memory_marker = root / "memory-called"
            backup_path = root / "snapshot"
            fake_client.write_text(
                textwrap.dedent(
                    f"""\
                    import json
                    import pathlib
                    import sys

                    if sys.argv[1] == "autopilot-backup":
                        pathlib.Path({str(backup_marker)!r}).write_text("yes")
                        print(json.dumps({{
                            "path": {str(backup_path)!r},
                            "repository": True,
                        }}))
                    elif sys.argv[1] == "autopilot-next":
                        print(json.dumps({{
                            "status": "done",
                            "reason": "No changes needed",
                        }}))
                    elif sys.argv[1] == "autopilot-report":
                        pathlib.Path({str(report_marker)!r}).write_text("yes")
                        print(json.dumps({{
                            "path": {str(root / "report.json")!r},
                            "added": ["new.txt"],
                            "modified": ["changed.txt"],
                            "removed": [],
                        }}))
                    elif sys.argv[1] == "memory":
                        pathlib.Path({str(memory_marker)!r}).write_text(
                            " ".join(sys.argv)
                        )
                    """
                ),
                encoding="utf-8",
            )
            code = (
                f'source "{zsh_file}"\n'
                f'CRAPSH_PY="{fake_client}"\n'
                f'CRAPSH_STATE_DIR="{root}"\n'
                f'CRAPSH_AUTOPILOT_BACKUP_DIR="{root / "backups"}"\n'
                "CRAPSH_AUTOPILOT_DELAY=0\n"
                'autopilot "inspect changes"\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
                cwd=tmp,
            )
            backup_called = backup_marker.exists()
            report_called = report_marker.exists()
            memory_called = memory_marker.exists()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(
            backup_called,
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
        )
        self.assertTrue(
            report_called,
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
        )
        self.assertTrue(
            memory_called,
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
        )
        self.assertIn("Backup (full):", proc.stdout)
        self.assertIn("Changes: added=1  modified=1  removed=0", proc.stdout)
        self.assertIn("added: new.txt", proc.stdout)

    def test_zsh_autopilot_stops_when_backup_fails(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            fake_client = root / "fake_crapsh.py"
            planned = root / "planned"
            fake_client.write_text(
                textwrap.dedent(
                    f"""\
                    import pathlib
                    import sys

                    if sys.argv[1] == "autopilot-backup":
                        print("backup unavailable")
                        raise SystemExit(1)
                    if sys.argv[1] == "autopilot-next":
                        pathlib.Path({str(planned)!r}).write_text("yes")
                    """
                ),
                encoding="utf-8",
            )
            code = (
                f'source "{zsh_file}"\n'
                f'CRAPSH_PY="{fake_client}"\n'
                f'CRAPSH_STATE_DIR="{root}"\n'
                f'CRAPSH_AUTOPILOT_BACKUP_DIR="{root / "backups"}"\n'
                'autopilot "inspect changes"\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
                cwd=tmp,
            )
            planned_called = planned.exists()
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(planned_called)
        self.assertIn("Workspace backup failed", proc.stderr)

    def test_zsh_autopilot_executes_only_ready_actions_through_sf(
        self,
    ) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            fake_client = root / "fake_crapsh.py"
            marker = root / "executed"
            count = root / "next-count"
            fake_client.write_text(
                textwrap.dedent(
                    f"""\
                    import json
                    import pathlib
                    import sys

                    command = sys.argv[1]
                    if command == "autopilot-run":
                        pathlib.Path({str(marker)!r}).write_text(
                            "executed", encoding="utf-8"
                        )
                        print("sandbox run")
                    elif command == "autopilot-next":
                        count_path = pathlib.Path({str(count)!r})
                        count = int(count_path.read_text()
                                    if count_path.exists() else 0) + 1
                        count_path.write_text(str(count))
                        if count == 1:
                            print(json.dumps({{
                                "node": "test",
                                "status": "ready",
                                "reason": "Run a harmless command",
                                "action": {{
                                    "label": "Harmless",
                                    "cmd": "printf harmless",
                                }},
                                "risk": {{
                                    "choice": "read_only",
                                    "probabilities": {{
                                        "read_only": 1.0,
                                        "mutating": 0.0,
                                        "destructive": 0.0,
                                        "unclear": 0.0,
                                    }},
                                }},
                            }}))
                        else:
                            print(json.dumps({{
                                "node": "test",
                                "status": "done",
                                "reason": "Goal verified",
                            }}))
                    """
                ),
                encoding="utf-8",
            )
            code = (
                f'source "{zsh_file}"\n'
                f'CRAPSH_PY="{fake_client}"\n'
                f'CRAPSH_STATE_DIR="{root}"\n'
                "CRAPSH_AUTOPILOT_BACKUP=0\n"
                "CRAPSH_AUTOPILOT_DELAY=0\n"
                "CRAPSH_AUTOPILOT_MAX_STEPS=5\n"
                'autopilot "verify harmless operation"\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
                cwd=tmp,
            )
            self.assertTrue(
                marker.exists(),
                f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
            )
            executed = marker.read_text(encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(executed, "executed")
        self.assertIn("Goal verified", proc.stdout)
        self.assertIn("sandbox run", proc.stdout)

    def test_zsh_autopilot_stops_after_three_blocked_actions(
        self,
    ) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            fake_client = root / "fake_crapsh.py"
            count = root / "next-count"
            marker = root / "executed"
            fake_client.write_text(
                textwrap.dedent(
                    f"""\
                    import json
                    import pathlib
                    import sys

                    if sys.argv[1] == "autopilot-run":
                        pathlib.Path({str(marker)!r}).write_text("executed")
                    elif sys.argv[1] == "autopilot-next":
                        count_path = pathlib.Path({str(count)!r})
                        count = int(count_path.read_text()
                                    if count_path.exists() else 0) + 1
                        count_path.write_text(str(count))
                        print(json.dumps({{
                            "node": "test",
                            "status": "blocked",
                            "reason": "No safe action",
                        }}))
                    """
                ),
                encoding="utf-8",
            )
            code = (
                f'source "{zsh_file}"\n'
                f'CRAPSH_PY="{fake_client}"\n'
                f'CRAPSH_STATE_DIR="{root}"\n'
                "CRAPSH_AUTOPILOT_BACKUP=0\n"
                "CRAPSH_AUTOPILOT_DELAY=0\n"
                "CRAPSH_AUTOPILOT_MAX_STEPS=10\n"
                "CRAPSH_AUTOPILOT_MAX_FAILURES=3\n"
                'autopilot "blocked goal"\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
                cwd=tmp,
            )
            self.assertTrue(
                count.exists(),
                f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
            )
            attempts = count.read_text(encoding="utf-8")
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(attempts, "3")
        self.assertFalse(marker.exists())
        self.assertIn("three strikes", proc.stderr)

    def test_zsh_autopilot_prints_blocked_proposed_command(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            fake_client = root / "fake_crapsh.py"
            fake_client.write_text(
                textwrap.dedent(
                    f"""\
                    import json
                    import sys

                    if sys.argv[1] == "autopilot-next":
                        print(json.dumps({{
                            "node": "test",
                            "status": "blocked",
                            "reason": "risk classification is unclear",
                            "action": {{
                                "label": "Check staged files",
                                "cmd": "git diff --cached",
                            }},
                        }}))
                    """
                ),
                encoding="utf-8",
            )
            code = (
                f'source "{zsh_file}"\n'
                f'CRAPSH_PY="{fake_client}"\n'
                f'CRAPSH_STATE_DIR="{root}"\n'
                "CRAPSH_AUTOPILOT_BACKUP=0\n"
                "CRAPSH_AUTOPILOT_DELAY=0\n"
                "CRAPSH_AUTOPILOT_MAX_STEPS=10\n"
                "CRAPSH_AUTOPILOT_MAX_FAILURES=3\n"
                'autopilot "inspect staged changes"\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
                cwd=tmp,
            )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(
            "Blocked: risk classification is unclear",
            proc.stderr,
        )
        self.assertIn(
            "git diff --cached",
            proc.stderr,
        )

    def test_zsh_autopilot_does_not_reexecute_a_repeated_failure(
        self,
    ) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            fake_client = root / "fake_crapsh.py"
            next_count = root / "next-count"
            run_count = root / "run-count"
            fake_client.write_text(
                textwrap.dedent(
                    f"""\
                    import json
                    import pathlib
                    import sys

                    if sys.argv[1] == "autopilot-run":
                        path = pathlib.Path({str(run_count)!r})
                        count = int(path.read_text() if path.exists() else 0)
                        path.write_text(str(count + 1))
                        raise SystemExit(7)
                    if sys.argv[1] == "autopilot-next":
                        path = pathlib.Path({str(next_count)!r})
                        count = int(path.read_text() if path.exists() else 0)
                        path.write_text(str(count + 1))
                        print(json.dumps({{
                            "status": "ready",
                            "reason": "Retry the focused test",
                            "action": {{
                                "label": "Retry",
                                "cmd": "python3 -m unittest -v test_parser.py",
                            }},
                        }}))
                    """
                ),
                encoding="utf-8",
            )
            code = (
                f'source "{zsh_file}"\n'
                f'CRAPSH_PY="{fake_client}"\n'
                f'CRAPSH_STATE_DIR="{root}"\n'
                "CRAPSH_AUTOPILOT_BACKUP=0\n"
                "CRAPSH_AUTOPILOT_DELAY=0\n"
                "CRAPSH_AUTOPILOT_MAX_STEPS=10\n"
                "CRAPSH_AUTOPILOT_MAX_FAILURES=3\n"
                'autopilot "repair parser"\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
                cwd=tmp,
            )
            runs = run_count.read_text(encoding="utf-8")
            proposals = next_count.read_text(encoding="utf-8")
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(runs, "1")
        self.assertEqual(proposals, "3")
        self.assertIn("Repeated failed action", proc.stderr)
        self.assertIn("three strikes", proc.stderr)

    def test_sf_does_not_summarize_interrupts(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            fake_client = root / "fake_crapsh.py"
            marker = root / "summarized"
            fake_client.write_text(
                textwrap.dedent(
                    f"""\
                    import pathlib
                    import sys

                    pathlib.Path({str(marker)!r}).write_text(
                        " ".join(sys.argv), encoding="utf-8"
                    )
                    """
                ),
                encoding="utf-8",
            )
            code = (
                f'source "{zsh_file}"\n'
                f'CRAPSH_PY="{fake_client}"\n'
                f'CRAPSH_STATE_DIR="{root}"\n'
                'sf python3 -c "raise SystemExit(130)"\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
                cwd=tmp,
            )
        self.assertEqual(proc.returncode, 130)
        self.assertFalse(marker.exists())

    def test_zsh_autopilot_passes_planner_script_to_sf(
        self,
    ) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            script = root / "planner.zsh"
            script.write_text("printf 'planner\\n'\n", encoding="utf-8")
            fake_client = root / "fake_crapsh.py"
            marker = root / "script-arg"
            count = root / "next-count"
            fake_client.write_text(
                textwrap.dedent(
                    f"""\
                    import json
                    import pathlib
                    import sys

                    if sys.argv[1] == "autopilot-run":
                        value = sys.argv[
                            sys.argv.index("--script-file") + 1
                        ]
                        pathlib.Path({str(marker)!r}).write_text(value)
                    elif sys.argv[1] == "autopilot-next":
                        count_path = pathlib.Path({str(count)!r})
                        count = int(count_path.read_text()
                                    if count_path.exists() else 0) + 1
                        count_path.write_text(str(count))
                        if count == 1:
                            print(json.dumps({{
                                "node": "planner-script",
                                "status": "ready",
                                "reason": "Run approved script",
                                "action": {{
                                    "label": "Run planner script",
                                    "cmd": "autopilot-run planner.zsh",
                                }},
                                "script_file": {str(script)!r},
                            }}))
                        else:
                            print(json.dumps({{
                                "status": "done",
                                "reason": "Planner script verified",
                            }}))
                    """
                ),
                encoding="utf-8",
            )
            code = (
                f'source "{zsh_file}"\n'
                f'CRAPSH_PY="{fake_client}"\n'
                f'CRAPSH_STATE_DIR="{root}"\n'
                "CRAPSH_AUTOPILOT_BACKUP=0\n"
                "CRAPSH_AUTOPILOT_DELAY=0\n"
                f'autopilot --script "{script}"\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
                cwd=tmp,
            )
            self.assertTrue(
                marker.exists(),
                f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
            )
            used_script = marker.read_text(encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(pathlib.Path(used_script), script.resolve())
        self.assertIn("Planner script verified", proc.stdout)


if __name__ == "__main__":
    unittest.main()
