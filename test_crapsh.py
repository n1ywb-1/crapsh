#!/usr/bin/env python3
"""Unit and mock-local-server tests for crapsh."""

from __future__ import annotations

import argparse
import http.server
import io
import json
import os
import pathlib
import pty
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import typing
import unittest
import urllib.error
import urllib.parse
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import crapsh
import planui
import start_crapsh
import start_crapsh_heavy


class MockOllamaHandler(http.server.BaseHTTPRequestHandler):
    """Deterministic fake Lemur OpenAI/Ollama-compatible endpoint."""

    last_payload: dict[str, typing.Any] = {}
    last_headers: dict[str, str] = {}
    last_path: str = ""

    def do_GET(self) -> None:
        if self.path == "/health":
            payload = json.dumps(
                {"status": "ok", "slots_idle": 1}
            ).encode("utf-8")
        elif self.path == "/metrics":
            payload = (
                b"# HELP llamacpp:kv_cache_tokens KV-cache tokens.\n"
                b"# TYPE llamacpp:kv_cache_tokens gauge\n"
                b"llamacpp:kv_cache_tokens 512\n"
            )
        elif self.path == "/v1/models":
            payload = json.dumps(
                {
                    "data": [
                        {
                            "id": "qwen4-swift-iq4-xs",
                            "object": "model",
                        }
                    ]
                }
            ).encode("utf-8")
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        type(self).last_payload = body
        type(self).last_headers = dict(self.headers.items())
        type(self).last_path = self.path

        if self.path == "/api/generate":
            prompt = body.get("prompt", "")
            fmt = body.get("format", "")
            if fmt == "json" and "Failed command:" in prompt:
                reply = json.dumps(
                    {"cmd": "git status", "reason": "typo in subcommand"}
                )
            elif fmt == "json" and "last_cmd:" in prompt:
                reply = json.dumps(
                    {"actions": [{"label": "Run tests", "cmd": "pytest -q"}]}
                )
            else:
                reply = "git status"
            payload = json.dumps({"response": reply}).encode("utf-8")
        elif self.path == "/v1/chat/completions":
            messages = body.get("messages", [])
            system = next(
                (
                    message.get("content", "")
                    for message in messages
                    if message.get("role") == "system"
                ),
                "",
            )
            prompt = next(
                (
                    message.get("content", "")
                    for message in messages
                    if message.get("role") == "user"
                ),
                "",
            )
            if "summarizer_failure" in str(prompt).lower():
                self.send_error(500)
                return
            elif (
                "placeholder-aware mode" in str(system).lower()
                and "cp {{source}} {{destination}}" in str(prompt)
            ):
                content = "cp notes.txt /tmp/"
            elif (
                "placeholder-aware mode" in str(system).lower()
                and "echo {{message}}" in str(prompt)
            ):
                content = "printf changed"
            elif "placeholder-aware mode" in str(system).lower():
                content = "cp {{source}} {{destination}}"
            elif "complete" in str(system).lower():
                content = "git status"
            elif "shell diagnostician" in str(system).lower():
                content = json.dumps(
                    {"cmd": "git status", "reason": "typo in subcommand"}
                )
            elif "shell planner" in str(system).lower():
                content = json.dumps(
                    {"actions": [{"label": "Run tests", "cmd": "pytest -q"}]}
                )
            elif "shell line translator" in str(system).lower():
                content = "```zsh\nls -la\n```"
            elif "shell question" in str(system).lower():
                content = json.dumps(
                    {
                        "answer": "Use git status to inspect the worktree.",
                        "actions": [
                            {
                                "label": "Inspect worktree",
                                "cmd": "git status",
                            }
                        ],
                    }
                )
            elif "code generation" in str(system).lower():
                content = "def add(a, b):\n    return a + b\n"
            elif "summarize" in str(system).lower():
                if (
                    "fail:" in str(prompt).lower()
                    or "failed" in str(prompt).lower()
                    or "failure" in str(prompt).lower()
                    or "fatal" in str(prompt).lower()
                ):
                    content = "FAIL: parser tests failed"
                else:
                    content = "PASS: 0 errors"
            else:
                content = "git status"
            payload = json.dumps(
                {
                    "choices": [
                        {"message": {"role": "assistant", "content": content}}
                    ]
                }
            ).encode("utf-8")
        elif self.path == "/v1/systemone":
            questions = body.get("questions", {})
            answer = questions.get("answer", {})
            risk = questions.get("risk")
            triage = questions.get("triage")
            instructions = str(answer.get("instructions", "")).lower()
            if isinstance(risk, dict):
                instructions = str(risk.get("instructions", "")).lower()
                if "delete" in instructions or "rm " in instructions:
                    choice = "destructive"
                    probabilities = {
                        "destructive": 0.91,
                        "mutating": 0.05,
                        "read_only": 0.02,
                        "unclear": 0.02,
                    }
                elif "grep " in instructions or "find " in instructions:
                    choice = "read_only"
                    probabilities = {
                        "read_only": 0.92,
                        "mutating": 0.03,
                        "destructive": 0.02,
                        "unclear": 0.03,
                    }
                else:
                    choice = "unclear"
                    probabilities = {
                        "unclear": 0.60,
                        "read_only": 0.20,
                        "mutating": 0.15,
                        "destructive": 0.05,
                    }
                payload = json.dumps(
                    {
                        "model": body.get("model", "julia1"),
                        "answers": {
                            "risk": {
                                "type": "choice",
                                "choice": choice,
                                "probabilities": probabilities,
                                "confidence": probabilities[choice],
                            }
                        }
                    },
                ).encode("utf-8")
            elif isinstance(triage, dict):
                instructions = str(triage.get("instructions", "")).lower()
                if "todo" in instructions or "grep " in instructions:
                    choice = "file_search"
                    probabilities = {
                        "file_search": 0.88,
                        "qa": 0.05,
                        "shell_command": 0.03,
                        "plan": 0.02,
                        "code_generation": 0.01,
                        "explanation": 0.01,
                    }
                else:
                    choice = "explanation"
                    probabilities = {
                        "explanation": 0.55,
                        "qa": 0.20,
                        "shell_command": 0.10,
                        "plan": 0.08,
                        "code_generation": 0.05,
                        "file_search": 0.02,
                    }
                payload = json.dumps(
                    {
                        "model": body.get("model", "julia1"),
                        "answers": {
                            "triage": {
                                "type": "choice",
                                "choice": choice,
                                "probabilities": probabilities,
                                "confidence": probabilities[choice],
                            }
                        },
                    }
                ).encode("utf-8")
            else:
                noul = 0.82
                if "successful command result" in instructions:
                    state = str(body.get("state", "")).lower()
                    if (
                        "fail:" in state
                        or " failed" in state
                        or " failure" in state
                        or " fatal" in state
                        or " exception" in state
                        or " error:" in state
                    ):
                        noul = 0.12
                elif "delete" in instructions or "destructive" in instructions:
                    noul = 0.91
                elif "read-only" in instructions:
                    noul = 0.18
                payload = json.dumps(
                    {
                        "model": body.get("model", "julia1"),
                        "answers": {
                            "answer": {
                                "type": "noul",
                                "noul": noul,
                            }
                        },
                    }
                ).encode("utf-8")
        else:
            self.send_error(404)
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        return


class BlockingInferenceHandler(http.server.BaseHTTPRequestHandler):
    """Hold an inference request open until the client disconnects."""

    request_started = threading.Event()
    disconnected = threading.Event()

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(length)
        type(self).request_started.set()
        self.connection.settimeout(5)
        try:
            while True:
                data = self.connection.recv(1)
                if not data:
                    type(self).disconnected.set()
                    break
        except (
            socket.timeout,
            ConnectionResetError,
            BrokenPipeError,
        ):
            return

    def log_message(self, format: str, *args: object) -> None:
        return


def start_mock_server() -> tuple[http.server.ThreadingHTTPServer, str]:
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0),
        MockOllamaHandler,
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}"


class TestCrapshUnit(unittest.TestCase):
    def test_public_repository_has_no_owner_specific_paths(self) -> None:
        repository_root = pathlib.Path(__file__).resolve().parent
        source_suffixes = {
            ".ini",
            ".json",
            ".lua",
            ".md",
            ".py",
            ".yml",
            ".yaml",
            ".zsh",
        }
        for path in sorted(
            path
            for path in repository_root.rglob("*")
            if path.is_file()
            and path.suffix.lower() in source_suffixes
            and ".git" not in path.parts
            and ".mypy_cache" not in path.parts
            and "__pycache__" not in path.parts
        ):
            source_text = path.read_text(encoding="utf-8")
            with self.subTest(path=str(path.relative_to(repository_root))):
                violations = [
                    marker
                    for marker in (
                        str(pathlib.PurePosixPath("/") / "home" / "jeff"),
                        "192" + "." + "168.",
                        "n1ywb" + "-1@",
                    )
                    if marker in source_text
                ]
                if violations:
                    self.fail(
                        f"{path.relative_to(repository_root)} contains "
                        + ", ".join(violations)
                    )

    def test_help_lists_every_command(self) -> None:
        parser = crapsh.build_parser()
        subparsers = next(
            action
            for action in parser._actions
            if isinstance(action, argparse._SubParsersAction)
        )
        documented = {
            name
            for _, commands in crapsh.COMMAND_GROUPS
            for name, _ in commands
        }
        expected = set(subparsers.choices) - {"help"}
        self.assertEqual(documented, expected)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = crapsh.cmd_help(argparse.Namespace(topic=""))
        self.assertEqual(rc, 0)
        output = buf.getvalue()
        for name in sorted(expected):
            self.assertIn(name, output)

    def test_help_topic_prints_command_usage(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = crapsh.cmd_help(argparse.Namespace(topic="gen"))
        self.assertEqual(rc, 0)
        output = buf.getvalue()
        self.assertIn("usage:", output)
        self.assertIn("--max-tokens", output)

    def test_help_unknown_topic_returns_error(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err):
            rc = crapsh.cmd_help(argparse.Namespace(topic="bogus"))
        self.assertEqual(rc, 2)
        self.assertIn("unknown command", err.getvalue())

    def test_zsh_wrapper_exists_for_every_command(self) -> None:
        """Every command in COMMAND_GROUPS must have a zsh wrapper function."""
        zsh_path = pathlib.Path(__file__).resolve().parent / "crapsh.zsh"
        self.assertTrue(zsh_path.is_file(), f"{zsh_path} missing")
        zsh_content = zsh_path.read_text(encoding="utf-8")
        documented = {
            name
            for _, commands in crapsh.COMMAND_GROUPS
            for name, _ in commands
        }
        # Each command should be defined as a zsh function: cmd() {
        missing = []
        for name in sorted(documented):
            # Match function definition like "name() {" or "name () {"
            if not re.search(
                rf"^(?:function\s+)?{re.escape(name)}\s*\(\s*\)\s*\{{",
                zsh_content,
                flags=re.MULTILINE,
            ):
                missing.append(name)
        self.assertFalse(
            missing,
            f"Missing zsh wrapper functions for commands: {missing}",
        )

    def test_summarize_payload_is_bounded(self) -> None:
        long_text = "x" * 200000
        bounded = crapsh.bound_summary_prompt(long_text)
        self.assertLessEqual(len(bounded), 24000)
        self.assertIn("[... earlier content omitted ...]", bounded)

    def test_summary_status_uses_exit_code(self) -> None:
        self.assertEqual(
            crapsh.deterministic_summary_status(0),
            "pass",
        )
        self.assertEqual(
            crapsh.deterministic_summary_status(2),
            "fail",
        )
        self.assertEqual(
            crapsh.deterministic_summary_status(None),
            "unknown",
        )

    def test_summary_classification_is_bounded_to_ambiguity(self) -> None:
        self.assertTrue(
            crapsh.summary_needs_outcome_classification(
                0,
                "FAIL: parser tests failed",
                "FAILED parser_test",
            )
        )
        self.assertFalse(
            crapsh.summary_needs_outcome_classification(
                0,
                "PASS: 0 errors",
                "All parser tests passed",
            )
        )
        self.assertFalse(
            crapsh.summary_needs_outcome_classification(
                2,
                "PASS: 0 errors",
                "Build passed",
            )
        )
        self.assertTrue(
            crapsh.summary_needs_outcome_classification(
                None,
                "FAIL: parser tests failed",
                "FAILED parser_test",
            )
        )

    def test_maybe_probability_maps_to_outcome_bands(self) -> None:
        self.assertEqual(
            crapsh.maybe_probability_to_outcome(0.82),
            "pass",
        )
        self.assertEqual(
            crapsh.maybe_probability_to_outcome(0.12),
            "fail",
        )
        self.assertEqual(
            crapsh.maybe_probability_to_outcome(0.50),
            "unclear",
        )

    def test_summarize_parser_accepts_exit_context(self) -> None:
        args = crapsh.build_parser().parse_args(
            [
                "summarize",
                "--log-file",
                "/tmp/build.log",
                "--threshold",
                "100",
                "--exit-code",
                "2",
                "--cmd",
                "make -j8",
            ]
        )
        self.assertEqual(args.subcmd, "summarize")
        self.assertEqual(args.exit_code, 2)
        self.assertEqual(args.cmd, "make -j8")

    def test_summarize_nonzero_exit_overrides_pass_text(self) -> None:
        server, url = start_mock_server()
        try:
            node = crapsh.Node(
                "lemur",
                url,
                "qwen4-swift-iq4-xs",
                5.0,
                "openai",
                {},
                url,
                "julia1",
            )
            with tempfile.TemporaryDirectory() as tmp:
                log_file = pathlib.Path(tmp) / "build.log"
                log_file.write_text(
                    "\n".join(["Build output", *["detail"] * 101]),
                    encoding="utf-8",
                )
                args = argparse.Namespace(
                    log_file=log_file,
                    threshold=100,
                    exit_code=2,
                    cmd="make -j8",
                    cwd="/tmp/project",
                    git_status="M crapsh.py",
                    history="make -j8",
                    output_tail="Build output",
                )
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = crapsh.cmd_summarize(node, args)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(rc, 0)
        self.assertIn("status=fail", buf.getvalue())
        self.assertIn("exit_code=2", buf.getvalue())
        self.assertEqual(
            MockOllamaHandler.last_path,
            "/v1/chat/completions",
        )

    def test_summarize_failure_preserves_nonzero_status(self) -> None:
        server, url = start_mock_server()
        try:
            node = crapsh.Node(
                "lemur",
                url,
                "qwen4-swift-iq4-xs",
                5.0,
                "openai",
                {},
                url,
                "julia1",
            )
            with tempfile.TemporaryDirectory() as tmp:
                log_file = pathlib.Path(tmp) / "build.log"
                log_file.write_text(
                    "\n".join(
                        ["SUMMARIZER_FAILURE", *["detail"] * 101]
                    ),
                    encoding="utf-8",
                )
                args = argparse.Namespace(
                    log_file=log_file,
                    threshold=100,
                    exit_code=2,
                    cmd="make -j8",
                    cwd="/tmp/project",
                    git_status="M crapsh.py",
                    history="make -j8",
                    output_tail="SUMMARIZER_FAILURE",
                )
                stdout = io.StringIO()
                stderr = io.StringIO()
                with redirect_stdout(stdout), mock.patch(
                    "sys.stderr",
                    stderr,
                ):
                    rc = crapsh.cmd_summarize(node, args)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(rc, 1)
        self.assertIn("status=fail", stdout.getvalue())
        self.assertIn("exit_code=2", stdout.getvalue())
        self.assertIn("Summarization failed", stderr.getvalue())

    def test_summarize_zero_exit_without_contradiction_is_pass(self) -> None:
        server, url = start_mock_server()
        try:
            node = crapsh.Node(
                "lemur",
                url,
                "qwen4-swift-iq4-xs",
                5.0,
                "openai",
                {},
                url,
                "julia1",
            )
            with tempfile.TemporaryDirectory() as tmp:
                log_file = pathlib.Path(tmp) / "build.log"
                log_file.write_text(
                    "\n".join(["All tests passed", *["detail"] * 101]),
                    encoding="utf-8",
                )
                args = argparse.Namespace(
                    log_file=log_file,
                    threshold=100,
                    exit_code=0,
                    cmd="make test",
                    cwd="/tmp/project",
                    git_status="",
                    history="make test",
                    output_tail="All tests passed",
                )
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = crapsh.cmd_summarize(node, args)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(rc, 0)
        self.assertIn("status=pass", buf.getvalue())
        self.assertIn("exit_code=0", buf.getvalue())
        self.assertEqual(
            MockOllamaHandler.last_path,
            "/v1/chat/completions",
        )

    def test_summarize_zero_exit_contradiction_uses_maybe(self) -> None:
        server, url = start_mock_server()
        try:
            node = crapsh.Node(
                "lemur",
                url,
                "qwen4-swift-iq4-xs",
                5.0,
                "openai",
                {},
                url,
                "julia1",
            )
            with tempfile.TemporaryDirectory() as tmp:
                log_file = pathlib.Path(tmp) / "build.log"
                log_file.write_text(
                    "\n".join(
                        ["FAIL: parser tests failed", *["detail"] * 101]
                    ),
                    encoding="utf-8",
                )
                args = argparse.Namespace(
                    log_file=log_file,
                    threshold=100,
                    exit_code=0,
                    cmd="make test",
                    cwd="/tmp/project",
                    git_status="M crapsh.py",
                    history="make test",
                    output_tail="FAIL: parser tests failed",
                )
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = crapsh.cmd_summarize(node, args)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(rc, 0)
        self.assertIn("status=fail", buf.getvalue())
        self.assertIn("exit_code=0", buf.getvalue())
        self.assertIn(
            "successful command result",
            str(MockOllamaHandler.last_payload),
        )

    def test_summarize_missing_exit_classifies_maybe(self) -> None:
        server, url = start_mock_server()
        try:
            node = crapsh.Node(
                "lemur",
                url,
                "qwen4-swift-iq4-xs",
                5.0,
                "openai",
                {},
                url,
                "julia1",
            )
            with tempfile.TemporaryDirectory() as tmp:
                log_file = pathlib.Path(tmp) / "build.log"
                log_file.write_text(
                    "\n".join(
                        ["FAIL: parser tests failed", *["detail"] * 101]
                    ),
                    encoding="utf-8",
                )
                args = argparse.Namespace(
                    log_file=log_file,
                    threshold=100,
                    exit_code=None,
                    cmd="make test",
                    cwd="/tmp/project",
                    git_status="M crapsh.py",
                    history="make test",
                    output_tail="FAIL: parser tests failed",
                )
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = crapsh.cmd_summarize(node, args)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(rc, 0)
        self.assertIn("status=fail", buf.getvalue())
        self.assertIn("exit_code=unknown", buf.getvalue())

    def test_summarize_contradiction_classifier_failure_is_unclear(
        self,
    ) -> None:
        server, url = start_mock_server()
        try:
            node = crapsh.Node(
                "lemur",
                url,
                "qwen4-swift-iq4-xs",
                5.0,
                "openai",
                {},
                "http://127.0.0.1:1",
                "julia1",
            )
            with tempfile.TemporaryDirectory() as tmp:
                log_file = pathlib.Path(tmp) / "build.log"
                log_file.write_text(
                    "\n".join(
                        ["FAIL: parser tests failed", *["detail"] * 101]
                    ),
                    encoding="utf-8",
                )
                args = argparse.Namespace(
                    log_file=log_file,
                    threshold=100,
                    exit_code=0,
                    cmd="make test",
                    cwd="/tmp/project",
                    git_status="M crapsh.py",
                    history="make test",
                    output_tail="FAIL: parser tests failed",
                )
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = crapsh.cmd_summarize(node, args)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(rc, 0)
        self.assertIn("status=unclear", buf.getvalue())
        self.assertIn("exit_code=0", buf.getvalue())

    def test_load_config_is_single_local_endpoint(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "CRAPSH_URL": "http://127.0.0.1:8080",
                "CRAPSH_MODEL": "qwen4-swift-iq4-xs",
                "CRAPSH_API_MODE": "openai",
                "CRAPSH_COMPLETION_MODEL": "qwen-coder",
                "CRAPSH_PLAN_MODEL": "qwen-plan",
                "CRAPSH_ASK_MODEL": "qwen-ask",
                "CRAPSH_GEN_MODEL": "qwen-gen",
                "CRAPSH_SYSTEM1_URL": "http://127.0.0.1:8083",
                "CRAPSH_SYSTEM1_MODEL": "julia1",
            },
            clear=False,
        ):
            endpoint = crapsh.load_config()
        self.assertEqual(endpoint.url, "http://127.0.0.1:8080")
        self.assertEqual(endpoint.model, "qwen4-swift-iq4-xs")
        self.assertEqual(
            endpoint.feature_models["shell_completion"],
            "qwen-coder",
        )
        self.assertEqual(
            endpoint.feature_models["shell_question"],
            "qwen-ask",
        )
        self.assertEqual(
            endpoint.feature_models["code_generation"],
            "qwen-gen",
        )
        self.assertEqual(
            endpoint.feature_models["script_translation"],
            "qwen-plan",
        )
        self.assertEqual(
            endpoint.system1_url,
            "http://127.0.0.1:8083",
        )
        self.assertEqual(endpoint.system1_model, "julia1")

    def test_load_config_defaults_to_300_seconds(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            endpoint = crapsh.load_config()
        self.assertEqual(endpoint.timeout, 300.0)
        self.assertEqual(endpoint.model, "qwen4-swift-iq4-xs")

    def test_load_config_routes_summarizer_to_aion_endpoint(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "CRAPSH_URL": "http://127.0.0.1:8080",
                "CRAPSH_MODEL": "qwen4-swift-iq4-xs",
                "CRAPSH_SUMMARIZE_MODEL": "aion-instruct-2.3b",
                "CRAPSH_SUMMARIZE_URL": "http://127.0.0.1:8082",
            },
            clear=True,
        ):
            endpoint = crapsh.load_config()
        self.assertEqual(
            endpoint.feature_models["log_summary"],
            "aion-instruct-2.3b",
        )
        self.assertEqual(
            endpoint.feature_urls["log_summary"],
            "http://127.0.0.1:8082",
        )

    def test_load_config_google_api_mode_defaults(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "CRAPSH_API_MODE": "google",
            },
            clear=True,
        ):
            endpoint = crapsh.load_config()
        self.assertEqual(endpoint.api_mode, "google")
        self.assertEqual(endpoint.url, "https://generativelanguage.googleapis.com/v1beta/openai")
        self.assertEqual(endpoint.model, "gemini-flash-lite-latest")
        self.assertEqual(endpoint.api_key, "")

    def test_load_config_gemini_api_key_from_env(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "CRAPSH_API_MODE": "google",
                "GEMINI_API_KEY": "test-gemini-key-123",
            },
            clear=True,
        ):
            endpoint = crapsh.load_config()
        self.assertEqual(endpoint.api_key, "test-gemini-key-123")

    def test_load_config_crapsh_api_key_overrides_gemini_key(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "CRAPSH_API_MODE": "google",
                "GEMINI_API_KEY": "gemini-key-xyz",
                "CRAPSH_API_KEY": "crapsh-key-abc",
            },
            clear=True,
        ):
            endpoint = crapsh.load_config()
        self.assertEqual(endpoint.api_key, "crapsh-key-abc")

    def test_load_config_google_model_override(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "CRAPSH_API_MODE": "google",
                "CRAPSH_MODEL": "custom-gemini-model",
            },
            clear=True,
        ):
            endpoint = crapsh.load_config()
        self.assertEqual(endpoint.model, "custom-gemini-model")

    def test_media_model_defaults_are_documented_builtins(self) -> None:
        self.assertEqual(
            crapsh.MEDIA_MODEL_DEFAULTS["tag"],
            "distilbert-base-uncased-finetuned-sst-2-english",
        )
        self.assertEqual(
            crapsh.MEDIA_MODEL_DEFAULTS["annotate"],
            "dslim/bert-base-NER",
        )
        self.assertEqual(
            crapsh.MEDIA_MODEL_DEFAULTS["classify"],
            "facebook/bart-large-mnli",
        )
        self.assertEqual(
            crapsh.MEDIA_MODEL_DEFAULTS["xlate"],
            "facebook/nllb-200-distilled-600M",
        )
        self.assertEqual(
            crapsh.MEDIA_MODEL_DEFAULTS["condense"],
            "facebook/bart-large-cnn",
        )
        self.assertEqual(
            crapsh.MEDIA_MODEL_DEFAULTS["embed"],
            "sentence-transformers/all-MiniLM-L6-v2",
        )
        self.assertEqual(
            crapsh.MEDIA_MODEL_DEFAULTS["sim"],
            "sentence-transformers/all-MiniLM-L6-v2",
        )
        self.assertEqual(
            crapsh.MEDIA_MODEL_DEFAULTS["rerank"],
            "cross-encoder/ms-marco-MiniLM-L-6-v2",
        )
        self.assertEqual(
            crapsh.MEDIA_MODEL_DEFAULTS["query"],
            "deepset/minilm-uncased-squad2",
        )
        self.assertEqual(
            crapsh.MEDIA_MODEL_DEFAULTS["tqa"],
            "google/tapas-base-finetuned-wtq",
        )

    def test_load_config_reads_media_model_overrides(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "CRAPSH_TAG_MODEL": "custom-tag-model",
                "CRAPSH_EMBED_MODEL": "custom-embed-model",
            },
            clear=True,
        ):
            endpoint = crapsh.load_config()
        self.assertEqual(endpoint.media_models["tag"], "custom-tag-model")
        self.assertEqual(
            endpoint.media_models["embed"],
            "custom-embed-model",
        )

    def test_media_model_for_prefers_explicit_override(self) -> None:
        node = crapsh.Node(
            "lemur",
            "http://127.0.0.1:8080",
            "qwen4-swift-iq4-xs",
            300.0,
            media_models={"tag": "configured-tag-model"},
        )
        self.assertEqual(
            crapsh.media_model_for(node, "tag", "cli-model"),
            "cli-model",
        )
        self.assertEqual(
            crapsh.media_model_for(node, "tag", None),
            "configured-tag-model",
        )
        self.assertEqual(
            crapsh.media_model_for(node, "embed", None),
            crapsh.MEDIA_MODEL_DEFAULTS["embed"],
        )

    def test_call_local_google_mode_request(self) -> None:
        node = crapsh.Node(
            "lemur",
            "https://generativelanguage.googleapis.com/v1beta/openai",
            "gemini-flash-lite-latest",
            5.0,
            "google",
            api_key="test-gemini-key",
        )
        response_payload = json.dumps({
            "choices": [{
                "message": {
                    "content": "  hello from gemini api  "
                }
            }]
        }).encode("utf-8")

        mock_response = io.BytesIO(response_payload)
        mock_response.headers = {}

        with mock.patch("crapsh.urllib.request.urlopen", return_value=mock_response) as mock_urlopen:
            result = crapsh.call_local(
                node,
                "test prompt",
                "test system",
                json_mode=False,
                task="test_task",
            )
        self.assertEqual(result, "hello from gemini api")
        self.assertEqual(mock_urlopen.call_count, 1)
        req = mock_urlopen.call_args[0][0]
        self.assertEqual(req.full_url, "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions")
        self.assertEqual(req.get_header("Authorization"), "Bearer test-gemini-key")
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(body["model"], "gemini-flash-lite-latest")
        self.assertEqual(body["messages"], [
            {"role": "system", "content": "test system"},
            {"role": "user", "content": "test prompt"},
        ])

    def test_call_local_google_mode_validation_errors(self) -> None:
        node = crapsh.Node(
            "lemur",
            "https://generativelanguage.googleapis.com/v1beta/openai",
            "gemini-flash-lite-latest",
            5.0,
            "google",
        )
        # No choices
        with mock.patch("crapsh.urllib.request.urlopen", return_value=io.BytesIO(b'{"choices": []}')):
            with self.assertRaises(ValueError):
                crapsh.call_local(node, "prompt", "system", task="test")

        # No message
        with mock.patch("crapsh.urllib.request.urlopen", return_value=io.BytesIO(b'{"choices": [{"message": null}]}')):
            with self.assertRaises(ValueError):
                crapsh.call_local(node, "prompt", "system", task="test")

        # Non-text content
        with mock.patch("crapsh.urllib.request.urlopen", return_value=io.BytesIO(b'{"choices": [{"message": {"content": 123}}]}')):
            with self.assertRaises(ValueError):
                crapsh.call_local(node, "prompt", "system", task="test")

    def test_sigint_can_stop_inherited_ignored_inference_client(self) -> None:
        repo_root = pathlib.Path(__file__).resolve().parent
        crapsh_file = repo_root / "crapsh.py"
        BlockingInferenceHandler.request_started.clear()
        BlockingInferenceHandler.disconnected.clear()
        server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0),
            BlockingInferenceHandler,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]
        url = f"http://127.0.0.1:{port}"

        environment = os.environ.copy()
        environment.update(
            {
                "CRAPSH_URL": url,
                "CRAPSH_MODEL": "qwen4-swift-iq4-xs",
                "CRAPSH_API_MODE": "openai",
                "CRAPSH_TIMEOUT": "300",
            }
        )
        wrapper = (
            "import os, signal; "
            "signal.signal(signal.SIGINT, signal.SIG_IGN); "
            "os.execve("
            f"{sys.executable!r}, "
            "["
            "'python3', "
            f"{str(crapsh_file)!r}, "
            "'complete', "
            "'--cwd', '/tmp', "
            "'--buffer', 'git st'"
            "], os.environ)"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", wrapper],
            cwd=str(repo_root),
            env=environment,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            self.assertTrue(
                BlockingInferenceHandler.request_started.wait(timeout=5),
            )
            proc.send_signal(signal.SIGINT)
            proc.wait(timeout=5)
            self.assertTrue(
                BlockingInferenceHandler.disconnected.wait(timeout=5),
            )
            self.assertNotEqual(proc.returncode, 0)
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)
            server.shutdown()
            server.server_close()

    def test_feature_model_and_proxy_routing_metadata(self) -> None:
        server, url = start_mock_server()
        try:
            node = crapsh.Node(
                name="lemur",
                url=url,
                model="qwen4-swift-iq4-xs",
                timeout=5.0,
                api_mode="openai",
                feature_models={"shell_completion": "qwen-coder"},
            )
            result = crapsh.call_local(
                node,
                "Complete: git st",
                "Complete the partial Unix shell command.",
                task="shell_completion",
                routing_context={"cwd": "/tmp"},
            )
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(result, "git status")
        payload = MockOllamaHandler.last_payload
        self.assertEqual(payload["model"], "qwen-coder")
        routing = payload["routing_hints"]
        self.assertEqual(routing["feature"], "shell_completion")
        self.assertEqual(routing["preferred_target"], "lemur")
        self.assertEqual(routing["context"]["cwd"], "/tmp")
        headers = MockOllamaHandler.last_headers
        self.assertEqual(headers["X-Crapsh-Feature"], "shell_completion")
        self.assertEqual(headers["X-Crapsh-Preferred-Model"], "qwen-coder")

    def test_log_summary_routes_to_feature_endpoint(self) -> None:
        server, url = start_mock_server()
        try:
            node = crapsh.Node(
                name="lemur",
                url="http://127.0.0.1:1",
                model="qwen4-swift-iq4-xs",
                timeout=5.0,
                api_mode="openai",
                feature_models={
                    "log_summary": "aion-instruct-2.3b",
                },
                feature_urls={
                    "log_summary": url,
                },
            )
            result = crapsh.call_local(
                node,
                "All tests passed.",
                "Summarize this build/test log.",
                task="log_summary",
            )
        finally:
            server.shutdown()
            server.server_close()
        self.assertIn("PASS", result)
        payload = MockOllamaHandler.last_payload
        self.assertEqual(
            payload["model"],
            "aion-instruct-2.3b",
        )

    def test_context_gauge_reads_live_lemur_metrics(self) -> None:
        server, url = start_mock_server()
        try:
            node = crapsh.Node(
                name="lemur",
                url=url,
                model="qwen4-swift-iq4-xs",
                timeout=5.0,
                api_mode="openai",
            )
            args = argparse.Namespace(timeout=5.0, max_context=32768)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = crapsh.cmd_context(node, args)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), "ctx=512/32768")

    def test_model_profiles_use_verified_lifecycle_configs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config_dir = pathlib.Path(tmp)
            model_root = config_dir / "models"
            model_root.mkdir()
            default_model = model_root / "default.gguf"
            trial_model = model_root / "trial.gguf"
            default_model.write_bytes(b"default")
            trial_model.write_bytes(b"trial")
            (config_dir / "ikllama-lifecycle.ini").write_text(
                (
                    "[ikllama]\n"
                    f"model = {default_model}\n"
                    "alias = default-model\n"
                ),
                encoding="utf-8",
            )
            (config_dir / "ikllama-lifecycle-trial.ini").write_text(
                (
                    "[ikllama]\n"
                    f"model = {trial_model}\n"
                    "alias = trial-model\n"
                ),
                encoding="utf-8",
            )
            profiles = crapsh.discover_model_profiles(
                config_dir,
                {"trial-model"},
                str(
                    pathlib.Path(__file__).resolve().parent
                    / "ikllamalifecycle.py"
                ),
            )

        self.assertEqual([profile.alias for profile in profiles], [
            "default-model",
            "trial-model",
        ])
        self.assertFalse(profiles[0].active)
        self.assertTrue(profiles[1].active)
        self.assertTrue(profiles[0].available)
        self.assertIn("/usr/local/sbin/ikllamaactivate", profiles[1].restart_command)
        self.assertIn("--profile trial-model --execute", profiles[1].restart_command)
        self.assertIn("/usr/local/sbin/ikllamaactivate", profiles[0].restart_command)
        self.assertIn("--profile default-model --execute", profiles[0].restart_command)
        self.assertNotIn("sudo", profiles[1].restart_command)
        self.assertNotIn("sudo", profiles[0].restart_command)

    def test_active_model_discovery_reads_openai_model_list(self) -> None:
        server, url = start_mock_server()
        try:
            self.assertEqual(
                crapsh.active_model_ids(url, 5.0),
                {"qwen4-swift-iq4-xs"},
            )
        finally:
            server.shutdown()
            server.server_close()

    def test_is_destructive(self) -> None:
        destructive = (
            "rm -rf /tmp/foo",
            "rm -fr /tmp/foo",
            "git reset --hard HEAD~1",
            "git clean -fd",
            "find /tmp -delete",
            "chmod -R 600 /tmp/foo",
            "dd if=/dev/zero of=/dev/sda",
            "mkfs.ext4 /dev/sda1",
            "DROP TABLE users;",
        )
        for command in destructive:
            with self.subTest(command=command):
                self.assertTrue(crapsh.is_destructive(command))
        for command in ("ls -la", "git status", "rm foo.txt"):
            with self.subTest(command=command):
                self.assertFalse(crapsh.is_destructive(command))

    def test_chunk_lines(self) -> None:
        chunks = crapsh.chunk_lines([f"line {i}" for i in range(170)], 80)
        self.assertEqual(len(chunks), 3)

    def test_parse_json_object_strips_fences(self) -> None:
        raw = '```json\n{"cmd": "ls", "reason": "ok"}\n```'
        self.assertEqual(crapsh.parse_json_object(raw)["cmd"], "ls")

    def test_local_complete(self) -> None:
        server, url = start_mock_server()
        try:
            node = crapsh.Node(
                "lemur",
                url,
                "qwen4-swift-iq4-xs",
                5.0,
                "openai",
            )
            args = argparse.Namespace(cwd="/tmp", buffer="git st")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = crapsh.cmd_complete(node, args)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), "git status")

    def test_local_complete_resolves_placeholders_only(self) -> None:
        server, url = start_mock_server()
        try:
            node = crapsh.Node(
                "lemur",
                url,
                "qwen4-swift-iq4-xs",
                5.0,
                "openai",
            )
            args = argparse.Namespace(
                cwd="/tmp",
                buffer="cp {{source}} {{destination}}",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = crapsh.cmd_complete(node, args)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), "cp notes.txt /tmp/")
        routing = MockOllamaHandler.last_payload["routing_hints"]
        self.assertEqual(
            routing["context"]["placeholders"],
            ["source", "destination"],
        )

    def test_local_complete_rejects_unresolved_placeholders(self) -> None:
        server, url = start_mock_server()
        try:
            node = crapsh.Node(
                "lemur",
                url,
                "qwen4-swift-iq4-xs",
                5.0,
                "openai",
            )
            args = argparse.Namespace(
                cwd="/tmp",
                buffer="mv {{unknown}} /tmp/",
            )
            errors = io.StringIO()
            with mock.patch("sys.stderr", errors):
                rc = crapsh.cmd_complete(node, args)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(rc, 1)
        self.assertIn("unresolved placeholder", errors.getvalue().lower())

    def test_local_complete_rejects_non_placeholder_rewrites(self) -> None:
        server, url = start_mock_server()
        try:
            node = crapsh.Node(
                "lemur",
                url,
                "qwen4-swift-iq4-xs",
                5.0,
                "openai",
            )
            args = argparse.Namespace(
                cwd="/tmp",
                buffer="echo {{message}}",
            )
            errors = io.StringIO()
            with mock.patch("sys.stderr", errors):
                rc = crapsh.cmd_complete(node, args)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(rc, 1)
        self.assertIn("changed non-placeholder text", errors.getvalue().lower())

    def test_completion_placeholders_support_safe_and_quoted_forms(self) -> None:
        self.assertEqual(
            crapsh.completion_placeholders(
                'curl "{{host}}/v1" -o "<output>"'
            ),
            ["host", "output"],
        )
        self.assertEqual(
            crapsh.completion_placeholders("sort <input >output"),
            [],
        )

    def test_local_plan_prompt_includes_context(self) -> None:
        server, url = start_mock_server()
        try:
            node = crapsh.Node(
                "lemur",
                url,
                "qwen4-swift-iq4-xs",
                5.0,
                "openai",
            )
            args = argparse.Namespace(
                cwd="/tmp",
                last_cmd="make",
                exit_code=2,
                git_status="M crapsh.py",
                history="git status\nmake",
                output_tail="compile error\nline 42",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = crapsh.cmd_plan_sh(node, args)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["node"], "lemur")
        self.assertEqual(data["actions"][0]["cmd"], "pytest -q")

    def test_local_planner_prioritizes_active_request(self) -> None:
        server, url = start_mock_server()
        try:
            node = crapsh.Node(
                "lemur",
                url,
                "qwen4-swift-iq4-xs",
                5.0,
                "openai",
            )
            args = argparse.Namespace(
                cwd="/tmp",
                request="show staged files",
                last_cmd="git status",
                exit_code=0,
                git_status="M file",
                history="git status",
                output_tail="",
            )
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                rc = crapsh.cmd_plan_sh(node, args)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(rc, 0, buffer.getvalue())
        payload = MockOllamaHandler.last_payload
        self.assertEqual(
            payload["routing_hints"]["context"]["request"],
            "show staged files",
        )
        prompt = next(
            message["content"]
            for message in payload["messages"]
            if message["role"] == "user"
        )
        system = next(
            message["content"]
            for message in payload["messages"]
            if message["role"] == "system"
        )
        self.assertIn("active_request: show staged files", prompt)
        self.assertIn("active request is primary", system.lower())
        self.assertIn("do not turn ignore", system.lower())
        self.assertIn("one to three", system.lower())
        self.assertIn("120 characters", system.lower())
        self.assertIn("cwd-relative", system.lower())
        self.assertIn("never replace", system.lower())
        self.assertIn("append narrowly scoped", system.lower())

    def test_local_ask_returns_answer_and_command_choices(self) -> None:
        server, url = start_mock_server()
        try:
            node = crapsh.Node(
                "lemur",
                url,
                "qwen4-swift-iq3-s",
                5.0,
                "openai",
            )
            args = argparse.Namespace(
                cwd=str(pathlib.Path(__file__).resolve().parent),
                question="how do I inspect the worktree?",
                last_cmd="git push",
                exit_code=1,
                git_status="M crapsh.py",
                history="git push\ngit status",
                output_tail="fatal: no upstream",
            )
            buf = io.StringIO()
            with mock.patch("sys.stdin", io.StringIO("")), redirect_stdout(
                buf
            ):
                rc = crapsh.cmd_ask(node, args)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(rc, 0, buf.getvalue())
        data = json.loads(buf.getvalue())
        self.assertEqual(
            data["answer"],
            "Use git status to inspect the worktree.",
        )
        self.assertEqual(data["actions"][0]["cmd"], "git status")
        routing = MockOllamaHandler.last_payload["routing_hints"]
        self.assertEqual(routing["feature"], "shell_question")
        self.assertEqual(
            routing["context"]["question"],
            "how do I inspect the worktree?",
        )
        messages = MockOllamaHandler.last_payload["messages"]
        system = next(
            message["content"]
            for message in messages
            if message["role"] == "system"
        )
        self.assertIn("instead of inventing details", system)
        self.assertIn("rg, grep, or find", system)

    def test_ask_reads_bounded_piped_context(self) -> None:
        piped = "prefix\n" + ("x" * 30000) + "\nsuffix"
        bounded = crapsh.bound_ask_piped_context(piped)
        self.assertLessEqual(
            len(bounded),
            crapsh.ASK_PIPED_CONTEXT_MAX_CHARS,
        )
        self.assertIn("prefix", bounded)
        self.assertIn("suffix", bounded)
        self.assertIn("piped content omitted", bounded)

    def test_local_ask_includes_piped_context_in_prompt(self) -> None:
        server, url = start_mock_server()
        try:
            node = crapsh.Node(
                "lemur",
                url,
                "qwen4-swift-iq4-xs",
                5.0,
                "openai",
            )
            with tempfile.TemporaryDirectory() as tmp:
                stdin_file = pathlib.Path(tmp) / "ask.stdin.txt"
                stdin_file.write_text(
                    "alpha\nbeta\n",
                    encoding="utf-8",
                )
                args = argparse.Namespace(
                    cwd="/tmp",
                    question="what is in this file?",
                    stdin_file=stdin_file,
                    last_cmd="",
                    exit_code=0,
                    git_status="",
                    history="",
                    output_tail="",
                )
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = crapsh.cmd_ask(node, args)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(rc, 0, buf.getvalue())
        routing = MockOllamaHandler.last_payload["routing_hints"]
        self.assertIn("alpha", routing["context"]["piped_context"])
        self.assertIn("beta", routing["context"]["piped_context"])
        messages = MockOllamaHandler.last_payload["messages"]
        user = next(
            message["content"]
            for message in messages
            if message["role"] == "user"
        )
        self.assertIn("piped_context:", user)
        self.assertIn("alpha", user)
        self.assertIn("beta", user)

    def test_maybe_parser_accepts_prompt_and_piped_context(self) -> None:
        args = crapsh.build_parser().parse_args(
            [
                "maybe",
                "--cwd",
                "/tmp/project",
                "--question",
                "is this a read-only question?",
                "--stdin-file",
                "/tmp/context.txt",
            ]
        )
        self.assertEqual(args.subcmd, "maybe")
        self.assertEqual(
            args.question,
            "is this a read-only question?",
        )
        self.assertEqual(str(args.stdin_file), "/tmp/context.txt")

    def test_build_maybe_payload_is_one_noul_question(self) -> None:
        payload = crapsh.build_maybe_payload(
            question="is this read-only?",
            cwd="/tmp/project",
            piped_context="alpha\nbeta\n",
            recent_maybe="Q: is this destructive?\nA: yes=12% no=88%",
            last_cmd="git status",
            exit_code=0,
            git_status="M crapsh.py",
            history="git status\ngit diff",
            output_tail="M crapsh.py",
            last_digest="recent command digest",
            model="julia1",
        )
        self.assertEqual(
            payload["questions"]["answer"]["type"],
            "noul",
        )
        self.assertIn("alpha", payload["state"])
        self.assertIn("is this read-only?", payload["state"])
        self.assertIn("/tmp/project", payload["state"])
        self.assertIn("recent_maybe:", payload["state"])
        self.assertIn("is this destructive?", payload["state"])
        self.assertIn("last_cmd: git status", payload["state"])
        self.assertIn("exit_code: 0", payload["state"])
        self.assertIn("git_status: M crapsh.py", payload["state"])
        self.assertIn("history:\ngit status\ngit diff", payload["state"])
        self.assertIn("last_output_tail:\nM crapsh.py", payload["state"])
        self.assertIn("last_digest:\nrecent command digest", payload["state"])
        self.assertEqual(payload["model"], "julia1")

    def test_parse_maybe_probability_rejects_invalid_values(self) -> None:
        valid: dict[str, typing.Any] = {
            "answers": {
                "answer": {
                    "type": "noul",
                    "noul": 0.82,
                }
            }
        }
        self.assertEqual(crapsh.parse_maybe_response(valid), 0.82)
        invalid_payloads: list[dict[str, typing.Any]] = [
            {},
            {"answers": {}},
            {"answers": {"answer": {"type": "choice", "noul": 0.82}}},
            {"answers": {"answer": {"type": "noul", "noul": True}}},
            {"answers": {"answer": {"type": "noul", "noul": -0.1}}},
            {"answers": {"answer": {"type": "noul", "noul": 1.1}}},
        ]
        for invalid in invalid_payloads:
            with self.assertRaises(ValueError):
                crapsh.parse_maybe_response(invalid)

    def test_maybe_history_is_bounded_and_owner_private(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "maybe.history.json"
            for index in range(6):
                crapsh.save_maybe_turn(
                    path,
                    f"question {index}",
                    f"yes={index}% no={100-index}%",
                    f"context {index}",
                )
            history = crapsh.load_maybe_history(path)
            formatted = crapsh.format_maybe_history(history)
            mode = path.stat().st_mode & 0o777
        self.assertEqual(len(history), crapsh.MAYBE_HISTORY_LIMIT)
        self.assertIn("question 5", formatted)
        self.assertIn("context 5", formatted)
        self.assertEqual(mode, 0o600)

    def test_risk_history_is_bounded_and_owner_private(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "risk.history.json"
            for index in range(6):
                crapsh.save_risk_turn(
                    path,
                    f"operation {index}",
                    f"risk={index}",
                    f"context {index}",
                )
            history = crapsh.load_risk_history(path)
            formatted = crapsh.format_risk_history(history)
            mode = path.stat().st_mode & 0o777
        self.assertEqual(len(history), crapsh.RISK_HISTORY_LIMIT)
        self.assertIn("operation 5", formatted)
        self.assertIn("context 5", formatted)
        self.assertEqual(mode, 0o600)

    def test_triage_history_is_bounded_and_owner_private(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "triage.history.json"
            for index in range(6):
                crapsh.save_triage_turn(
                    path,
                    f"request {index}",
                    f"triage={index}",
                    f"context {index}",
                )
            history = crapsh.load_triage_history(path)
            formatted = crapsh.format_triage_history(history)
            mode = path.stat().st_mode & 0o777
        self.assertEqual(len(history), crapsh.TRIAGE_HISTORY_LIMIT)
        self.assertIn("request 5", formatted)
        self.assertIn("context 5", formatted)
        self.assertEqual(mode, 0o600)

    def test_gen_history_is_bounded_and_owner_private(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "gen.history.json"
            for index in range(6):
                crapsh.save_gen_turn(
                    path,
                    f"generate {index}",
                    f"def function_{index}(): pass",
                    f"context {index}",
                )
            history = crapsh.load_gen_history(path)
            formatted = crapsh.format_gen_history(history)
            mode = path.stat().st_mode & 0o777
        self.assertEqual(len(history), crapsh.GEN_HISTORY_LIMIT)
        self.assertIn("generate 5", formatted)
        self.assertIn("context 5", formatted)
        self.assertEqual(mode, 0o600)

    def test_local_maybe_returns_probability_without_actions(self) -> None:
        server, url = start_mock_server()
        try:
            node = crapsh.Node(
                "lemur",
                url,
                "qwen4-swift-iq4-xs",
                5.0,
                "openai",
                {},
                url,
                "julia1",
            )
            with tempfile.TemporaryDirectory() as tmp:
                stdin_file = pathlib.Path(tmp) / "maybe.stdin.txt"
                stdin_file.write_text(
                    "This command only greps files.\n",
                    encoding="utf-8",
                )
                args = argparse.Namespace(
                    cwd="/tmp/project",
                    question="is this safe?",
                    stdin_file=stdin_file,
                    conversation_file=None,
                    last_cmd="rg TODO src/",
                    exit_code=0,
                    git_status="M src/main.py",
                    history="rg TODO src/\ngit status",
                    output_tail="TODO: fix parser",
                )
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = crapsh.cmd_maybe(node, args)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertEqual(
            buf.getvalue().strip(),
            "maybe: yes=82% no=18%",
        )
        self.assertNotIn("actions", buf.getvalue())
        payload = MockOllamaHandler.last_payload
        self.assertIn("This command only greps files.", payload["state"])
        self.assertIn("last_cmd: rg TODO src/", payload["state"])
        self.assertIn("exit_code: 0", payload["state"])
        self.assertIn("git_status: M src/main.py", payload["state"])
        self.assertIn("history:\nrg TODO src/\ngit status", payload["state"])
        self.assertIn(
            "last_output_tail:\nTODO: fix parser",
            payload["state"],
        )
        self.assertEqual(payload["model"], "julia1")
        self.assertEqual(
            payload["questions"]["answer"]["type"],
            "noul",
        )

    def test_risk_parser_accepts_prompt_and_piped_context(self) -> None:
        args = crapsh.build_parser().parse_args(
            [
                "risk",
                "--cwd",
                "/tmp/project",
                "--operation",
                "delete the build directory",
                "--stdin-file",
                "/tmp/context.txt",
            ]
        )
        self.assertEqual(args.subcmd, "risk")
        self.assertEqual(
            args.operation,
            "delete the build directory",
        )
        self.assertEqual(str(args.stdin_file), "/tmp/context.txt")

    def test_build_risk_payload_is_choice(self) -> None:
        payload = crapsh.build_risk_payload(
            operation="rm -rf build",
            cwd="/tmp/project",
            piped_context="previous build output",
            recent_risk="Q: grep TODO\nA: read_only",
            last_cmd="git status",
            exit_code=0,
            git_status="M build",
            history="git status",
            output_tail="build directory",
            last_digest="recent command digest",
            model="kev08-q8",
        )
        self.assertEqual(
            payload["questions"]["risk"]["type"],
            "choice",
        )
        self.assertEqual(
            set(payload["questions"]["risk"]["criteria"]),
            {
                "read_only",
                "mutating",
                "destructive",
                "unclear",
            },
        )
        self.assertIn("rm -rf build", payload["state"])
        self.assertIn("/tmp/project", payload["state"])
        self.assertIn("recent_risk:", payload["state"])
        self.assertIn("previous build output", payload["state"])
        self.assertIn("last_cmd: git status", payload["state"])
        self.assertIn("exit_code: 0", payload["state"])
        self.assertIn("git_status: M build", payload["state"])
        self.assertEqual(payload["model"], "kev08-q8")

    def test_parse_risk_response_rejects_invalid_values(self) -> None:
        valid: dict[str, typing.Any] = {
            "answers": {
                "risk": {
                    "type": "choice",
                    "choice": "destructive",
                    "probabilities": {
                        "read_only": 0.02,
                        "mutating": 0.05,
                        "destructive": 0.91,
                        "unclear": 0.02,
                    },
                    "confidence": 0.91,
                }
            }
        }
        choice, probabilities = crapsh.parse_risk_response(valid)
        self.assertEqual(choice, "destructive")
        self.assertEqual(probabilities["destructive"], 0.91)

        invalid_payloads: list[dict[str, typing.Any]] = [
            {},
            {"answers": {}},
            {
                "answers": {
                    "risk": {
                        "type": "noul",
                        "choice": "destructive",
                    }
                }
            },
            {
                "answers": {
                    "risk": {
                        "type": "choice",
                        "choice": "unknown",
                        "probabilities": {},
                    }
                }
            },
        ]
        for invalid in invalid_payloads:
            with self.assertRaises(ValueError):
                crapsh.parse_risk_response(invalid)

    def test_local_risk_returns_choice_without_actions(self) -> None:
        server, url = start_mock_server()
        try:
            node = crapsh.Node(
                "lemur",
                url,
                "qwen4-swift-iq4-xs",
                5.0,
                "openai",
                {},
                url,
                "kev08-q8",
            )
            with tempfile.TemporaryDirectory() as tmp:
                stdin_file = pathlib.Path(tmp) / "risk.stdin.txt"
                stdin_file.write_text(
                    "The build directory is disposable.\n",
                    encoding="utf-8",
                )
                args = argparse.Namespace(
                    cwd="/tmp/project",
                    operation="delete the build directory",
                    stdin_file=stdin_file,
                    conversation_file=None,
                    last_cmd="git status",
                    exit_code=0,
                    git_status="M build",
                    history="git status",
                    output_tail="build directory",
                )
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = crapsh.cmd_risk(node, args)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(rc, 0, buf.getvalue())
        output = buf.getvalue().strip()
        self.assertIn("risk: destructive", output)
        self.assertIn("mutating", output)
        self.assertNotIn("actions", output)
        payload = MockOllamaHandler.last_payload
        self.assertIn("delete the build directory", payload["state"])
        self.assertIn("The build directory is disposable.", payload["state"])
        self.assertIn("last_cmd: git status", payload["state"])
        self.assertEqual(
            payload["questions"]["risk"]["type"],
            "choice",
        )

    def test_triage_parser_accepts_prompt_and_piped_context(self) -> None:
        args = crapsh.build_parser().parse_args(
            [
                "triage",
                "--cwd",
                "/tmp/project",
                "--request",
                "find TODO comments",
                "--stdin-file",
                "/tmp/context.txt",
            ]
        )
        self.assertEqual(args.subcmd, "triage")
        self.assertEqual(args.request, "find TODO comments")
        self.assertEqual(str(args.stdin_file), "/tmp/context.txt")

    def test_build_triage_payload_is_choice(self) -> None:
        payload = crapsh.build_triage_payload(
            request="find TODO comments",
            cwd="/tmp/project",
            piped_context="rg TODO src/",
            recent_triage="Q: write parser\nA: code_generation",
            last_cmd="git status",
            exit_code=0,
            git_status="M src/main.py",
            history="git status",
            output_tail="M src/main.py",
            last_digest="recent command digest",
            model="kev08-q8",
        )
        self.assertEqual(
            payload["questions"]["triage"]["type"],
            "choice",
        )
        self.assertEqual(
            set(payload["questions"]["triage"]["criteria"]),
            {
                "file_search",
                "shell_command",
                "qa",
                "plan",
                "code_generation",
                "explanation",
            },
        )
        self.assertIn("find TODO comments", payload["state"])
        self.assertIn("recent_triage:", payload["state"])
        self.assertIn("rg TODO src/", payload["state"])
        self.assertIn("git_status: M src/main.py", payload["state"])
        self.assertEqual(payload["model"], "kev08-q8")

    def test_parse_triage_response_rejects_invalid_values(self) -> None:
        valid: dict[str, typing.Any] = {
            "answers": {
                "triage": {
                    "type": "choice",
                    "choice": "file_search",
                    "probabilities": {
                        "file_search": 0.88,
                        "shell_command": 0.03,
                        "qa": 0.05,
                        "plan": 0.02,
                        "code_generation": 0.01,
                        "explanation": 0.01,
                    },
                    "confidence": 0.88,
                }
            }
        }
        choice, probabilities = crapsh.parse_triage_response(valid)
        self.assertEqual(choice, "file_search")
        self.assertEqual(probabilities["file_search"], 0.88)

        invalid_payloads: list[dict[str, typing.Any]] = [
            {},
            {"answers": {}},
            {
                "answers": {
                    "triage": {
                        "type": "noul",
                        "choice": "file_search",
                    }
                }
            },
            {
                "answers": {
                    "triage": {
                        "type": "choice",
                        "choice": "unknown",
                        "probabilities": {},
                    }
                }
            },
        ]
        for invalid in invalid_payloads:
            with self.assertRaises(ValueError):
                crapsh.parse_triage_response(invalid)

    def test_local_triage_returns_choice_without_actions(self) -> None:
        server, url = start_mock_server()
        try:
            node = crapsh.Node(
                "lemur",
                url,
                "qwen4-swift-iq4-xs",
                5.0,
                "openai",
                {},
                url,
                "kev08-q8",
            )
            with tempfile.TemporaryDirectory() as tmp:
                stdin_file = pathlib.Path(tmp) / "triage.stdin.txt"
                stdin_file.write_text(
                    "TODO items appear in src/.\n",
                    encoding="utf-8",
                )
                args = argparse.Namespace(
                    cwd="/tmp/project",
                    request="find TODO comments",
                    stdin_file=stdin_file,
                    conversation_file=None,
                    last_cmd="rg TODO src/",
                    exit_code=0,
                    git_status="M src/main.py",
                    history="rg TODO src/",
                    output_tail="TODO: fix parser",
                )
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = crapsh.cmd_triage(node, args)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(rc, 0, buf.getvalue())
        output = buf.getvalue().strip()
        self.assertIn("triage: file_search", output)
        self.assertIn("qa", output)
        self.assertNotIn("actions", output)
        payload = MockOllamaHandler.last_payload
        self.assertIn("find TODO comments", payload["state"])
        self.assertIn("TODO items appear in src/", payload["state"])
        self.assertEqual(
            payload["questions"]["triage"]["type"],
            "choice",
        )

    def test_gen_parser_accepts_prompt_and_piped_context(self) -> None:
        args = crapsh.build_parser().parse_args(
            [
                "gen",
                "--cwd",
                "/tmp/project",
                "--prompt",
                "write a Python add function",
                "--stdin-file",
                "/tmp/context.txt",
            ]
        )
        self.assertEqual(args.subcmd, "gen")
        self.assertEqual(args.prompt, "write a Python add function")
        self.assertEqual(str(args.stdin_file), "/tmp/context.txt")

    def test_local_gen_returns_code_without_actions(self) -> None:
        server, url = start_mock_server()
        try:
            node = crapsh.Node(
                "lemur",
                url,
                "qwen4-swift-iq4-xs",
                5.0,
                "openai",
            )
            with tempfile.TemporaryDirectory() as tmp:
                stdin_file = pathlib.Path(tmp) / "gen.stdin.txt"
                stdin_file.write_text(
                    "Existing API: def add(a, b): pass\n",
                    encoding="utf-8",
                )
                args = argparse.Namespace(
                    cwd="/tmp/project",
                    prompt="implement the add function",
                    stdin_file=stdin_file,
                    last_cmd="git status",
                    exit_code=0,
                    git_status="M src/main.py",
                    history="git status\ngit diff",
                    output_tail="M src/main.py",
                )
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = crapsh.cmd_gen(node, args)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertIn("def add(a, b):", buf.getvalue())
        self.assertIn("return a + b", buf.getvalue())
        self.assertNotIn('"actions"', buf.getvalue())
        routing = MockOllamaHandler.last_payload["routing_hints"]
        self.assertEqual(routing["feature"], "code_generation")
        self.assertIn(
            "implement the add function",
            routing["context"]["prompt"],
        )
        self.assertIn(
            "Existing API",
            routing["context"]["piped_context"],
        )
        messages = MockOllamaHandler.last_payload["messages"]
        system = next(
            message["content"]
            for message in messages
            if message["role"] == "system"
        )
        self.assertIn("Do not ask the user to execute or run", system)
        user = next(
            message["content"]
            for message in MockOllamaHandler.last_payload["messages"]
            if message["role"] == "user"
        )
        self.assertIn("last_cmd: git status", user)
        self.assertIn("exit_code: 0", user)
        self.assertIn("git_status: M src/main.py", user)
        self.assertIn("history:\ngit status\ngit diff", user)
        self.assertIn("last_output_tail:\nM src/main.py", user)

    def test_local_gen_can_return_clarifying_question(self) -> None:
        with mock.patch(
            "crapsh.generate_local",
            return_value=(
                "Which language should I generate?",
                "lemur",
            ),
        ):
            node = crapsh.Node(
                "lemur",
                "http://127.0.0.1:8080",
                "qwen4-swift-iq4-xs",
                5.0,
                "openai",
            )
            args = argparse.Namespace(
                cwd="/tmp",
                prompt="write a parser",
                stdin_file=None,
            )
            buf = io.StringIO()
            with mock.patch("sys.stdin", io.StringIO("")), redirect_stdout(
                buf
            ):
                rc = crapsh.cmd_gen(node, args)
        self.assertEqual(rc, 0)
        self.assertEqual(
            buf.getvalue().strip(),
            "Which language should I generate?",
        )

    def test_gen_strips_outer_markdown_fence(self) -> None:
        raw = "```python\ndef add(a, b):\n    return a + b\n```"
        self.assertEqual(
            crapsh.strip_generated_code(raw),
            "def add(a, b):\n    return a + b",
        )

    def test_gen_extracts_code_from_mixed_prose_and_fence(self) -> None:
        raw = (
            "Looking at the context, the existing API needs implementation:\n"
            "```python\n"
            "def add(a, b):\n"
            "    return a + b\n"
            "```\n"
        )
        self.assertEqual(
            crapsh.strip_generated_code(raw),
            "def add(a, b):\n    return a + b",
        )
    def test_gen_strips_code_fences_robustly(self) -> None:
        raw = "```\nx = 1\n```"
        self.assertEqual(crapsh.strip_generated_code(raw), "x = 1")
        raw2 = "\n  ```python\n  x = 2\n  ```  \n"
        self.assertEqual(crapsh.strip_generated_code(raw2), "x = 2")

    def test_main_accepts_dash_c_flag(self) -> None:
        with mock.patch("start_crapsh.main", return_value=0) as mock_start:
            rc = crapsh.main(["-c", "echo hi"])
        self.assertEqual(rc, 0)
        mock_start.assert_called_once_with(["-c", "echo hi"])

    def test_launcher_dash_c_runs_command_without_warm(self) -> None:
        completed: subprocess.CompletedProcess[list[str]] = (
            subprocess.CompletedProcess([], 0)
        )
        with mock.patch(
            "start_crapsh.subprocess.run",
            return_value=completed,
        ) as run:
            rc = start_crapsh.main(["-c", "echo hi"])
        self.assertEqual(rc, 0)
        run.assert_called_once()
        command = run.call_args.args[0]
        env = run.call_args.kwargs["env"]
        self.assertEqual(command[1:], ["-c", "echo hi"])
        self.assertNotIn("-i", command)
        self.assertEqual(env["CRAPSH_WARM_ON_START"], "0")

    def test_qa_file_context_is_bounded_and_resolves_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = pathlib.Path(tmp)
            source = cwd / "broken.py"
            source.write_text(
                "x = (\n",
                encoding="utf-8",
            )
            context, findings = crapsh.build_qa_file_context(
                [source.name],
                str(cwd),
            )
        self.assertIn(str(source.resolve()), context)
        self.assertIn("x = (", context)
        messages = [
            str(finding["message"])
            for finding in findings
        ]
        self.assertTrue(
            any(
                "SyntaxError" in message
                or "syntax" in message.lower()
                for message in messages
            )
        )

    def test_qa_accepts_unknown_text_file_extensions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = pathlib.Path(tmp)
            source = cwd / "model.weirdtype"
            source.write_text(
                "Alpha data\nBeta data\n",
                encoding="utf-8",
            )
            context, findings = crapsh.build_qa_file_context(
                [source.name],
                str(cwd),
            )
        self.assertIn(str(source.resolve()), context)
        self.assertIn("Alpha data", context)
        self.assertIn("Beta data", context)
        self.assertEqual(findings, [])

    def test_qa_context_includes_piped_text_and_structured_findings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = pathlib.Path(tmp) / "module.py"
            source.write_text(
                "def broken(:\n",
                encoding="utf-8",
            )
            stdin_file = pathlib.Path(tmp) / "qa.stdin.txt"
            stdin_file.write_text(
                "Review the piped requirement.",
                encoding="utf-8",
            )
            args = argparse.Namespace(
                cwd=tmp,
                files=[str(source)],
                stdin_file=stdin_file,
            )
            node = crapsh.Node(
                "lemur",
                "http://127.0.0.1:8080",
                "qwen4-swift-iq4-xs",
                300.0,
                "openai",
            )
            qa_json = json.dumps(
                {
                    "summary": "QA found a syntax defect.",
                    "findings": [
                        {
                            "severity": "high",
                            "file": str(source),
                            "line": 1,
                            "message": "Invalid Python function syntax.",
                            "fix": "Define the function with a valid parameter list.",
                        }
                    ],
                    "actions": [],
                }
            )
            with mock.patch(
                "crapsh.generate_local",
                return_value=(qa_json, "lemur"),
            ) as generate:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = crapsh.cmd_qa(node, args)
        self.assertEqual(rc, 0, buf.getvalue())
        data = json.loads(buf.getvalue())
        self.assertEqual(data["node"], "lemur")
        self.assertEqual(data["summary"], "QA found a syntax defect.")
        prompt = generate.call_args.args[1]
        self.assertIn("Review the piped requirement.", prompt)
        self.assertIn(str(source), prompt)
        self.assertIn("def broken(", prompt)

    def test_change_review_parser_accepts_commit_range(self) -> None:
        args = crapsh.build_parser().parse_args(
            [
                "change-review",
                "--from",
                "a1b2c3",
            ]
        )
        self.assertEqual(args.subcmd, "change-review")
        self.assertEqual(args.from_commit, "a1b2c3")
        self.assertFalse(args.menu)

        menu = crapsh.build_parser().parse_args(
            [
                "change-review",
                "--menu",
            ]
        )
        self.assertTrue(menu.menu)

    def test_change_review_commit_diff_starts_at_selected_commit(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            commit_diff = (
                "diff --git a/a.py b/a.py\n"
                "--- a/a.py\n"
                "+++ b/a.py\n"
                "@@ -1 +1 @@\n"
                "-x = 1\n"
                "+x = 2\n"
            )
            with mock.patch(
                "crapsh.subprocess.run",
                return_value=subprocess.CompletedProcess(
                    ["git", "diff"],
                    0,
                    commit_diff,
                    "",
                ),
            ) as run:
                diff_text, label = crapsh.build_change_review_diff(
                    tmp,
                    staged=False,
                    working=False,
                    named_files=[],
                    from_commit="a1b2c3",
                    menu=False,
                )
        self.assertEqual(label, "commits:a1b2c3..HEAD")
        self.assertIn("a.py", diff_text)
        argv = run.call_args.args[0]
        self.assertIn("diff", argv)
        self.assertIn("a1b2c3^", argv)
        self.assertIn("HEAD", argv)

    def test_zsh_change_review_menu_has_dirty_staged_and_git_log(
        self,
    ) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        source_text = zsh_file.read_text(encoding="utf-8")
        self.assertIn("Working tree (dirty)", source_text)
        self.assertIn("Staged changes", source_text)
        self.assertIn('git -C "$PWD"', source_text)
        self.assertIn("log -30", source_text)
        self.assertIn("--from $commit", source_text)
        self.assertIn("--working", source_text)
        self.assertIn("--staged", source_text)

    def test_change_review_parser_accepts_scope_files_and_request(self) -> None:
        args = crapsh.build_parser().parse_args(
            [
                "change-review",
                "--staged",
                "--request",
                "review security and error handling",
                "crapsh.py",
            ]
        )
        self.assertEqual(args.subcmd, "change-review")
        self.assertTrue(args.staged)
        self.assertFalse(args.working)
        self.assertEqual(
            args.request,
            "review security and error handling",
        )
        self.assertEqual(args.named_files, [])
        self.assertEqual(args.named_files_extra, ["crapsh.py"])

    def test_change_review_uses_staged_diff_before_working_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            staged = (
                "diff --git a/a.py b/a.py\n"
                "--- a/a.py\n"
                "+++ b/a.py\n"
                "@@ -1 +1 @@\n"
                "-x = 1\n"
                "+x = 2\n"
            )
            working = (
                "diff --git a/b.py b/b.py\n"
                "--- a/b.py\n"
                "+++ b/b.py\n"
                "@@ -1 +1 @@\n"
                "-y = 1\n"
                "+y = 2\n"
            )
            with mock.patch(
                "crapsh.subprocess.run",
                side_effect=[
                    subprocess.CompletedProcess(
                        ["git", "diff", "--cached", "--quiet"],
                        1,
                        "",
                        "",
                    ),
                    subprocess.CompletedProcess(
                        ["git", "diff", "--cached"],
                        0,
                        staged,
                        "",
                    ),
                ],
            ):
                diff_text, label = crapsh.build_change_review_diff(
                    tmp,
                    staged=False,
                    working=False,
                    named_files=[],
                )
            self.assertIn("a.py", diff_text)
            self.assertNotIn("b.py", diff_text)
            self.assertEqual(label, "staged")

    def test_zsh_change_review_alias_forwards_scope_and_piped_diff(
        self,
    ) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            fake_client = pathlib.Path(tmp) / "fake_crapsh.py"
            args_marker = pathlib.Path(tmp) / "args.txt"
            piped_marker = pathlib.Path(tmp) / "piped.txt"
            fake_client.write_text(
                (
                    'import json\n'
                    'import pathlib\n'
                    'import sys\n'
                    f'open("{args_marker}", "w").write(" ".join(sys.argv[1:]))\n'
                    'stdin_file = pathlib.Path('
                    'sys.argv[sys.argv.index("--stdin-file") + 1])\n'
                    f'open("{piped_marker}", "w").write(stdin_file.read_text())\n'
                    'print(json.dumps({"type": "done", '
                    '"summary": "Review complete.", '
                    '"findings": [], "scope": "piped"}), flush=True)\n'
                ),
                encoding="utf-8",
            )
            code = (
                f'source "{zsh_file}"\n'
                f'CRAPSH_PY="{fake_client}"\n'
                f'CRAPSH_STATE_DIR="{tmp}"\n'
                'printf "diff --git a/a.py b/a.py\\n" '
                '| change-review --staged "review security"\\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
            )
            arguments = args_marker.read_text(encoding="utf-8")
            piped = piped_marker.read_text(encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("change-review --stream --cwd", arguments)
        self.assertIn("--staged", arguments)
        self.assertIn("--request review security", arguments)
        self.assertIn("--stdin-file", arguments)
        self.assertIn("diff --git", piped)

    def test_local_change_review_returns_findings_without_actions(self) -> None:
        node = crapsh.Node(
            "lemur",
            "http://127.0.0.1:8080",
            "qwen4-swift-iq4-xs",
            300.0,
            "openai",
        )
        args = argparse.Namespace(
            cwd="/tmp/project",
            request="review security",
            stdin_file=None,
            named_files=[],
            staged=True,
            working=False,
        )
        review_json = json.dumps(
            {
                "summary": "One high-risk issue found.",
                "findings": [
                    {
                        "severity": "high",
                        "file": "src/api.py",
                        "line": 42,
                        "message": "Unbounded request body.",
                        "fix": "Enforce a maximum body size.",
                    }
                ],
            }
        )
        with (
            mock.patch(
                "crapsh.build_change_review_diff",
                return_value=(
                    "diff --git a/src/api.py b/src/api.py\n"
                    "@@ -40,3 +40,3 @@\n",
                    "staged",
                ),
            ),
            mock.patch(
                "crapsh.generate_local",
                return_value=(review_json, "lemur"),
            ),
            mock.patch("crapsh.capture_memory"),
        ):
            buf = io.StringIO()
            with mock.patch("sys.stdin", io.StringIO("")), redirect_stdout(
                buf
            ):
                rc = crapsh.cmd_change_review(node, args)
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["summary"], "One high-risk issue found.")
        self.assertEqual(data["findings"][0]["severity"], "high")
        self.assertNotIn("actions", data)

    def test_qa_missing_file_returns_explicit_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            args = argparse.Namespace(
                cwd=tmp,
                files=["missing.py"],
                stdin_file=None,
            )
            buf = io.StringIO()
            with mock.patch("sys.stdin", io.StringIO("")), redirect_stdout(
                buf
            ):
                rc = crapsh.cmd_qa(
                    crapsh.Node(
                        "lemur",
                        "http://127.0.0.1:8080",
                        "x",
                        1,
                    ),
                    args,
                )
        self.assertEqual(rc, 1)
        data = json.loads(buf.getvalue())
        self.assertIn("File not found", data["reason"])

    def test_qa_filters_destructive_actions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stdin_file = pathlib.Path(tmp) / "qa.txt"
            stdin_file.write_text("Review this.", encoding="utf-8")
            args = argparse.Namespace(
                cwd=tmp,
                files=[],
                named_files=[],
                stdin_file=stdin_file,
            )
            qa_json = json.dumps(
                {
                    "summary": "Review complete.",
                    "findings": [],
                    "actions": [
                        {"label": "Remove", "cmd": "rm -rf /tmp/test"},
                        {"label": "Inspect", "cmd": "git status"},
                    ],
                }
            )
            node = crapsh.Node(
                "lemur",
                "http://127.0.0.1:8080",
                "qwen4-swift-iq4-xs",
                300.0,
                "openai",
            )
            with mock.patch(
                "crapsh.generate_local",
                return_value=(qa_json, "lemur"),
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = crapsh.cmd_qa(node, args)
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(
            data["actions"],
            [{"label": "Inspect", "cmd": "git status"}],
        )

    def test_ask_reuses_bounded_per_shell_conversation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            history_file = pathlib.Path(tmp) / "ask.history.json"
            server, url = start_mock_server()
            try:
                node = crapsh.Node(
                    "lemur",
                    url,
                    "qwen4-swift-iq3-s",
                    5.0,
                    "openai",
                )
                for question in (
                    "what is the repo status?",
                    "what did I ask before?",
                ):
                    args = argparse.Namespace(
                        cwd="/tmp",
                        question=question,
                        conversation_file=history_file,
                        reset=False,
                        last_cmd="git status",
                        exit_code=0,
                        git_status="M file",
                        history="git status",
                        output_tail="",
                    )
                    with mock.patch(
                        "sys.stdin", io.StringIO("")
                    ), redirect_stdout(io.StringIO()):
                        self.assertEqual(crapsh.cmd_ask(node, args), 0)
            finally:
                server.shutdown()
                server.server_close()

            history = crapsh.load_ask_history(history_file)
            self.assertEqual(len(history), 2)
            self.assertEqual(
                history[0]["question"],
                "what is the repo status?",
            )
            messages = MockOllamaHandler.last_payload["messages"]
            user = next(
                message["content"]
                for message in messages
                if message["role"] == "user"
            )
            self.assertIn("Q: what is the repo status?", user)
            self.assertIn("Use git status to inspect the worktree.", user)
            self.assertEqual(history_file.stat().st_mode & 0o777, 0o600)

    def test_ask_history_stays_bounded(self) -> None:
        history = [
            {
                "question": f"question {index} " + ("x" * 2000),
                "answer": "answer",
                "commands": "",
            }
            for index in range(8)
        ]
        formatted = crapsh.format_ask_history(
            history[-crapsh.ASK_HISTORY_LIMIT :]
        )
        self.assertLessEqual(
            len(formatted),
            crapsh.ASK_HISTORY_MAX_CHARS,
        )
        self.assertIn("question 7", formatted)
        self.assertIn("earlier ask turns omitted", formatted)

    def test_ask_reset_clears_only_conversation_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            history_file = pathlib.Path(tmp) / "ask.history.json"
            history_file.write_text("[]", encoding="utf-8")
            args = argparse.Namespace(
                conversation_file=history_file,
                reset=True,
                question="",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = crapsh.cmd_ask(
                    crapsh.Node("lemur", "http://127.0.0.1:1", "x", 1),
                    args,
                )
            self.assertEqual(rc, 0)
            self.assertFalse(history_file.exists())

    def test_ask_choices_are_normalized_for_menu(self) -> None:
        self.assertEqual(
            crapsh.clean_ask_actions(
                {
                    "actions": [
                        {"label": "Inspect", "cmd": "git status"}
                    ],
                    "choices": [
                        "git diff --stat",
                        {
                            "label": "Re-run",
                            "command": "git push --set-upstream origin master",
                        },
                    ],
                }
            ),
            [
                {"label": "Inspect", "cmd": "git status"},
                {
                    "label": "git diff --stat",
                    "cmd": "git diff --stat",
                },
                {
                    "label": "Re-run",
                    "cmd": "git push --set-upstream origin master",
                },
            ],
        )

    def test_menu_candidates_caps_deduplicates_and_removes_destructive(
        self,
    ) -> None:
        actions = [
            {"label": "Status", "cmd": "git status"},
            {"label": "Duplicate", "cmd": "git status"},
            {"label": "Diff", "cmd": "git diff --stat"},
            {"label": "Delete", "cmd": "rm -rf build"},
            {"label": "Tests", "cmd": "pytest -q"},
            {"label": "Files", "cmd": "ls -la"},
            {"label": "Extra", "cmd": "git log -n 5"},
        ]
        self.assertEqual(
            crapsh.clean_menu_candidates(actions),
            [
                {"label": "Status", "cmd": "git status"},
                {"label": "Diff", "cmd": "git diff --stat"},
                {"label": "Tests", "cmd": "pytest -q"},
                {"label": "Files", "cmd": "ls -la"},
            ],
        )

    def test_clean_ask_actions_caps_and_deduplicates_choices(self) -> None:
        choices = [
            "git status",
            "git diff --stat",
            "pytest -q",
            "ls -la",
            "git log -n 5",
        ]
        cleaned = crapsh.clean_ask_actions(
            {
                "actions": [
                    {"label": "Status", "cmd": "git status"},
                ],
                "choices": choices,
            }
        )
        self.assertEqual(len(cleaned), 4)
        self.assertEqual(
            [action["cmd"] for action in cleaned],
            [
                "git status",
                "git diff --stat",
                "pytest -q",
                "ls -la",
            ],
        )

    def test_openai_warmup_request_has_one_output_token(self) -> None:
        server, url = start_mock_server()
        try:
            node = crapsh.Node(
                "lemur",
                url,
                "qwen4-swift-iq4-xs",
                5.0,
                "openai",
            )
            response = crapsh.call_openai(
                node,
                "Reply with one short word.",
                "Warm-up probe.",
                json_mode=False,
                task="model_warmup",
            )
        finally:
            server.shutdown()
            server.server_close()
        self.assertIn("git status", response)
        self.assertEqual(
            MockOllamaHandler.last_payload["max_tokens"],
            1,
        )

    def test_openai_menu_request_has_bounded_output_tokens(self) -> None:
        server, url = start_mock_server()
        try:
            node = crapsh.Node(
                "lemur",
                url,
                "qwen4-swift-iq4-xs",
                5.0,
                "openai",
                menu_max_tokens=80,
            )
            response = crapsh.call_openai(
                node,
                "cwd: /tmp\nlast_cmd: git status",
                "You are a concise Unix shell planner.",
                json_mode=True,
                task="next_actions",
            )
        finally:
            server.shutdown()
            server.server_close()
        self.assertIn("pytest -q", response)
        self.assertEqual(
            MockOllamaHandler.last_payload["max_tokens"],
            80,
        )
        self.assertNotIn(
            "chat_template_kwargs",
            MockOllamaHandler.last_payload,
        )

    def test_openai_reasoning_request_uses_template_flag(self) -> None:
        server, url = start_mock_server()
        try:
            node = crapsh.Node(
                "lemur",
                url,
                "qwen4-swift-iq4-xs",
                5.0,
                "openai",
            )
            crapsh.call_openai(
                node,
                "Choose the next read-only command.",
                "Return strict JSON.",
                json_mode=True,
                task="next_actions",
                reasoning=True,
                max_tokens=1024,
            )
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(
            MockOllamaHandler.last_payload["chat_template_kwargs"],
            {"enable_thinking": True},
        )
        self.assertEqual(
            MockOllamaHandler.last_payload["max_tokens"],
            1024,
        )

    @mock.patch.dict(
        os.environ,
        {"CRAPSH_AUTOPILOT_REASONING_STREAM": "1"},
    )
    def test_openai_reasoning_request_enables_streaming(self) -> None:
        server, url = start_mock_server()
        try:
            node = crapsh.Node(
                "lemur",
                url,
                "qwen4-swift-iq4-xs",
                5.0,
                "openai",
            )
            output = io.StringIO()
            content = crapsh.call_openai(
                node,
                "Choose the next read-only command.",
                "Return strict JSON.",
                json_mode=True,
                task="next_actions",
                reasoning=True,
                max_tokens=1024,
                reasoning_stream=output,
            )
        finally:
            server.shutdown()
            server.server_close()
        self.assertIn("git status", content)
        self.assertTrue(
            MockOllamaHandler.last_payload["stream"]
        )

    def test_openai_sse_streams_reasoning_and_returns_final_content(
        self,
    ) -> None:
        node = crapsh.Node(
            "lemur",
            "http://127.0.0.1:8080",
            "qwen4-swift-iq4-xs",
            5.0,
            "openai",
        )
        payload = (
            b'data: {"choices":[{"delta":{"reasoning_content":"I should "}}]}\n'
            b'data: {"choices":[{"delta":{"reasoning_content":"inspect staged files.","'
            b'"content":"{\\"status\\":\\"continue\\"}"}}]}\n'
            b'data: [DONE]\n'
        )
        stream = io.StringIO()
        with mock.patch(
            "crapsh.urllib.request.urlopen",
            return_value=io.BytesIO(payload),
        ):
            content = crapsh.call_openai(
                node,
                "Choose the next read-only command.",
                "Return strict JSON.",
                json_mode=True,
                task="next_actions",
                reasoning=True,
                max_tokens=1024,
                reasoning_stream=stream,
            )
        self.assertEqual(content, '{"status":"continue"}')
        streamed = stream.getvalue()
        self.assertIn("[crapsh reasoning]", streamed)
        self.assertIn("I should inspect staged files.", streamed)
        self.assertIn("[crapsh reasoning complete]", streamed)

    def test_reasoning_stream_first_chunk_marks_spinner_handoff(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            marker = pathlib.Path(tmp) / "reasoning.started"
            stream = io.StringIO()
            with mock.patch.dict(
                os.environ,
                {
                    "CRAPSH_AUTOPILOT_REASONING_MARKER": str(marker),
                },
            ):
                crapsh._REASONING_STREAM_STARTED = False
                crapsh.stream_reasoning_start(stream=stream)
                self.assertFalse(marker.is_file())
                crapsh.stream_reasoning_chunk(
                    "I should inspect staged files.",
                    stream=stream,
                )
            self.assertTrue(marker.is_file())
            self.assertIn("[crapsh reasoning]", stream.getvalue())
            crapsh._REASONING_STREAM_STARTED = False

    def test_reasoning_stream_closes_opened_tty_handles(self) -> None:
        opened: list[io.StringIO] = []

        def fake_open() -> io.StringIO:
            handle = io.StringIO()
            opened.append(handle)
            return handle

        crapsh._REASONING_STREAM_STARTED = False
        with mock.patch("crapsh._open_reasoning_tty", side_effect=fake_open):
            crapsh.stream_reasoning_start()
            crapsh.stream_reasoning_chunk("thinking")
            crapsh.stream_reasoning_end()
        self.assertEqual(len(opened), 3)
        self.assertTrue(all(handle.closed for handle in opened))

        caller_stream = io.StringIO()
        crapsh._REASONING_STREAM_STARTED = False
        crapsh.stream_reasoning_start(stream=caller_stream)
        crapsh.stream_reasoning_chunk("thinking", stream=caller_stream)
        crapsh.stream_reasoning_end(stream=caller_stream)
        self.assertFalse(caller_stream.closed)

    def test_reasoning_chunk_stream_prefix_is_bounded_and_visible(
        self,
    ) -> None:
        output = io.StringIO()
        crapsh.stream_reasoning_start(stream=output)
        crapsh.stream_reasoning_chunk(
            "I should inspect the staged diff.",
            stream=output,
        )
        crapsh.stream_reasoning_end(stream=output)
        self.assertIn("[crapsh reasoning]", output.getvalue())
        self.assertIn(
            "I should inspect the staged diff.",
            output.getvalue(),
        )

    def test_plan_session_creates_owner_only_buffers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            session_dir, files = planui.create_session(
                state_dir,
                ["# deploy app", "list files", "show git status"],
            )
            try:
                self.assertEqual(
                    files.natural.read_text(encoding="utf-8"),
                    "# deploy app\nlist files\nshow git status\n",
                )
                self.assertEqual(
                    files.command.read_text(encoding="utf-8").splitlines()[0],
                    "# deploy app",
                )
                self.assertEqual(session_dir.parent, state_dir)
                self.assertEqual(
                    files.natural.stat().st_mode & 0o777,
                    0o600,
                )
            finally:
                shutil.rmtree(session_dir)

    def test_plan_without_arguments_starts_with_blank_title(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir, files = planui.create_session(
                pathlib.Path(tmp),
                [""],
            )
            try:
                self.assertEqual(
                    files.natural.read_text(encoding="utf-8"),
                    "# \n\n",
                )
                self.assertEqual(
                    files.command.read_text(encoding="utf-8"),
                    "# \n\n",
                )
            finally:
                shutil.rmtree(session_dir)

    def test_plan_nvim_script_queues_changes_and_has_controls(self) -> None:
        script = pathlib.Path(__file__).with_name(
            "plan_nvim.lua"
        ).read_text(encoding="utf-8")
        self.assertIn("TextChanged", script)
        self.assertIn("vim.fn.jobstart", script)
        self.assertIn('"planline"', script)
        self.assertIn("table.remove(queue, 1)", script)
        self.assertIn("revisions[task.index] == task.revision", script)
        self.assertIn("spinner", script)
        self.assertIn('"<C-s>"', script)
        self.assertIn('"<F2>"', script)
        self.assertIn("vim.fn.confirm", script)
        self.assertIn("all_translated", script)
        self.assertIn("is_comment", script)
        self.assertIn('vim.opt.mouse = "a"', script)
        self.assertIn("vim.opt.mousemoveevent = false", script)
        self.assertTrue(
            any(
                isinstance(value, tuple)
                and "set mouse=a" in value
                and "set nomousemoveevent" in value
                for value in planui.run_editor.__code__.co_consts
            )
        )
        self.assertIn("VimResized", script)
        self.assertIn("layout_planner", script)
        self.assertNotIn("wincmd K", script)
        self.assertIn("wincmd H", script)
        self.assertIn("Ctrl-S save", script)
        self.assertIn("F2 run", script)
        self.assertIn("Leader-pc cancel", script)
        self.assertIn("#!/usr/bin/env zsh", script)
        self.assertIn("job <= 0", script)
        self.assertIn("for index, text in ipairs(previous)", script)
        self.assertIn("CRAPSH_PLAN_PIPE_SEED", script)
        self.assertIn("leave_line(index)", script)
        self.assertIn('"--script-context"', script)
        self.assertIn("build_script_context", script)
        self.assertIn("nvim_win_is_valid", script)
        self.assertIn("VimLeavePre", script)
        self.assertIn("spinner_timer:stop()", script)
        self.assertIn("mouse_capture_timer:stop()", script)
        self.assertIn("shellcheck", script)
        self.assertIn("shell_quote", script)
        self.assertIn("interleaved_script_lines", script)
        self.assertIn("validate_shell_script", script)
        self.assertIn("ShellCheck rejected", script)

    def test_plan_nvim_waits_for_line_exit_and_cancels_line_jobs(self) -> None:
        script = pathlib.Path(__file__).with_name(
            "plan_nvim.lua"
        ).read_text(encoding="utf-8")
        self.assertIn("CursorMoved", script)
        self.assertIn("CursorMovedI", script)
        self.assertIn("invalidate_line", script)
        self.assertIn("remove_queued_line", script)
        self.assertIn("cancel_active_line", script)
        self.assertIn("leave_line", script)
        self.assertIn("submitted_revision", script)
        self.assertIn("submitted_revision[index] = -1", script)
        self.assertNotIn("for index, text in ipairs(previous) do\n  enqueue(", script)

    def test_plan_neovim_uses_click_only_mouse_reporting(self) -> None:
        script = pathlib.Path(__file__).with_name(
            "plan_nvim.lua"
        ).read_text(encoding="utf-8")
        self.assertIn('vim.opt.mouse = "a"', script)
        self.assertIn("vim.opt.mousemoveevent = false", script)
        self.assertIn("nvim_out_write", script)
        self.assertIn("\\27[?1003l", script)
        self.assertIn("\\27[?1002l", script)
        self.assertIn("\\27[?1000h", script)
        self.assertIn("\\27[?1006h", script)
        self.assertIn('{ "\\27[A", "<Up>" }', script)

    def test_zsh_control_arrow_sequences_are_bound(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        proc = subprocess.run(
            [
                "zsh",
                "-f",
                "-c",
                (
                    f'source "{zsh_file}"; '
                    'bindkey -M emacs "^[[1;5D"; '
                    'bindkey -M emacs "^[[1;5C"'
                ),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = proc.stdout.splitlines()
        self.assertIn('"^[[1;5D" backward-word', lines)
        self.assertIn('"^[[1;5C" forward-word', lines)

    def test_zle_application_cursor_mode_is_preserved(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        source_text = zsh_file.read_text(encoding="utf-8")
        self.assertIn("terminfo[smkx]", source_text)
        self.assertIn("terminfo[rmkx]", source_text)
        self.assertIn("zle -N zle-line-finish", source_text)

    def test_accept_line_normalizes_no_space_pipe_aliases(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        source_text = zsh_file.read_text(encoding="utf-8")
        self.assertIn("_crapsh_normalize_pipe_aliases", source_text)
        self.assertIn("accept-line", source_text)
        self.assertIn("| ask", source_text)
        self.assertIn("| gen", source_text)
        self.assertIn("| maybe", source_text)
        self.assertIn("| risk", source_text)
        self.assertIn("| triage", source_text)
        self.assertIn("| plan", source_text)
        self.assertIn("| qa", source_text)

    def test_normalize_pipe_aliases_preserves_quoted_text(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        code = (
            f'source "{zsh_file}"\n'
            'printf "%s\\n" "$(_crapsh_normalize_pipe_aliases '
            "'cat a |ask \\\"QA check\\\"')\"\n"
            'printf "%s\\n" "$(_crapsh_normalize_pipe_aliases '
            "'cat a |gen \\\"implement a parser\\\"')\"\n"
            'printf "%s\\n" "$(_crapsh_normalize_pipe_aliases '
            "'cat a |maybe \\\"is this read-only?\\\"')\"\n"
            'printf "%s\\n" "$(_crapsh_normalize_pipe_aliases '
            "'git diff |risk \\\"delete this diff\\\"')\"\n"
            'printf "%s\\n" "$(_crapsh_normalize_pipe_aliases '
            "'rg TODO src/ |triage \\\"find TODO comments\\\"')\"\n"
            'printf "%s\\n" "$(_crapsh_normalize_pipe_aliases '
            "'echo \"a|ask b\"')\"\n"
        )
        proc = subprocess.run(
            ["zsh", "-f", "-c", code],
            capture_output=True,
            text=True,
        )
        lines = proc.stdout.splitlines()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('cat a | ask \\"QA check\\"', lines)
        self.assertIn('cat a | gen \\"implement a parser\\"', lines)
        self.assertIn(
            'cat a | maybe \\"is this read-only?\\"',
            lines,
        )
        self.assertIn(
            'git diff | risk \\"delete this diff\\"',
            lines,
        )
        self.assertIn(
            'rg TODO src/ | triage \\"find TODO comments\\"',
            lines,
        )
        self.assertIn('echo "a|ask b"', lines)

    def test_plan_script_context_is_bounded_and_excludes_current_line(
        self,
    ) -> None:
        script = pathlib.Path(__file__).with_name(
            "plan_nvim.lua"
        ).read_text(encoding="utf-8")
        self.assertIn("MAX_CONTEXT_BEFORE = 5", script)
        self.assertIn("MAX_CONTEXT_AFTER = 5", script)
        self.assertIn("index + MAX_CONTEXT_AFTER", script)
        self.assertIn("script title", script)
        self.assertIn('context[#context + 1] = "natural: "', script)
        self.assertIn('context[#context + 1] = "command: "', script)

    def test_plan_nvim_script_loads_headless(self) -> None:
        nvim = shutil.which("nvim")
        if nvim is None:
            self.skipTest("Neovim is unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            _, files = planui.create_session(
                state_dir,
                ["# inspect files"],
            )
            fake_client = state_dir / "fake_plan_client.py"
            fake_client.write_text(
                'print("ls -la")\n',
                encoding="utf-8",
            )
            environment = os.environ.copy()
            environment.update(
                {
                    "CRAPSH_PLAN_NATURAL": str(files.natural),
                    "CRAPSH_PLAN_COMMAND": str(files.command),
                    "CRAPSH_PLAN_ACTION": str(files.action),
                    "CRAPSH_PLAN_CWD": "/tmp",
                    "CRAPSH_PLAN_PYTHON": sys.executable,
                    "CRAPSH_PLAN_CLIENT": str(fake_client),
                    "CRAPSH_PLAN_HEADLESS_TEST": "1",
                }
            )
            test_script = pathlib.Path(__file__).with_name("plan_nvim.lua")
            proc = subprocess.run(
                [
                    nvim,
                    "--headless",
                    "-u",
                    "NONE",
                    "-S",
                    str(test_script),
                ],
                env=environment,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(
                files.command.read_text(encoding="utf-8").strip(),
                "# inspect files",
            )

    def test_plan_nvim_sanitizes_mouse_protocol_at_startup(self) -> None:
        nvim = shutil.which("nvim")
        if nvim is None:
            self.skipTest("Neovim is unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            _, files = planui.create_session(state_dir, ["# note"])
            fake_client = state_dir / "fake_plan_client.py"
            fake_client.write_text('print("unexpected")\n', encoding="utf-8")
            environment = os.environ.copy()
            environment.update(
                {
                    "CRAPSH_PLAN_NATURAL": str(files.natural),
                    "CRAPSH_PLAN_COMMAND": str(files.command),
                    "CRAPSH_PLAN_ACTION": str(files.action),
                    "CRAPSH_PLAN_CWD": "/tmp",
                    "CRAPSH_PLAN_PYTHON": sys.executable,
                    "CRAPSH_PLAN_CLIENT": str(fake_client),
                    "CRAPSH_PLAN_HEADLESS_TEST": "1",
                    "CRAPSH_PLAN_HEADLESS_MOUSE_TEST": "1",
                }
            )
            proc = subprocess.run(
                [
                    nvim,
                    "--headless",
                    "-u",
                    "NONE",
                    "-S",
                    str(
                        pathlib.Path(__file__).with_name("plan_nvim.lua")
                    ),
                ],
                env=environment,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn(
                "\x1b[<",
                files.natural.read_text(encoding="utf-8"),
            )

    def test_plan_nvim_mouse_sequence_does_not_enter_buffer(self) -> None:
        script = pathlib.Path(__file__).with_name(
            "plan_nvim.lua"
        ).read_text(encoding="utf-8")
        self.assertIn('vim.opt.mouse = "a"', script)
        self.assertIn("vim.opt.mousemoveevent = false", script)
        self.assertIn("vim.opt.ttyfast = true", script)
        self.assertIn("remove_terminal_protocol", script)
        self.assertIn(
            'sanitize_terminal_protocol()\n  vim.cmd("silent! wall")\n'
            "  write_mouse_capture()\n",
            script,
        )
        nvim = shutil.which("nvim")
        if nvim is None:
            self.skipTest("Neovim is unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            _, files = planui.create_session(
                state_dir,
                ["# note"],
            )
            fake_client = state_dir / "fake_plan_client.py"
            fake_client.write_text(
                'print("unexpected")\n',
                encoding="utf-8",
            )
            capture_file = state_dir / "mouse-state.txt"
            environment = os.environ.copy()
            environment.update(
                {
                    "CRAPSH_PLAN_NATURAL": str(files.natural),
                    "CRAPSH_PLAN_COMMAND": str(files.command),
                    "CRAPSH_PLAN_ACTION": str(files.action),
                    "CRAPSH_PLAN_CWD": "/tmp",
                    "CRAPSH_PLAN_PYTHON": sys.executable,
                    "CRAPSH_PLAN_CLIENT": str(fake_client),
                    "CRAPSH_PLAN_MOUSE_CAPTURE_FILE": str(capture_file),
                    "CRAPSH_PLAN_HEADLESS_MOUSE_TEST": "1",
                    "TERM": "xterm-256color",
                }
            )
            proc = subprocess.run(
                [
                    nvim,
                    "--headless",
                    "-u",
                    "NONE",
                    "-S",
                    str(
                        pathlib.Path(__file__).with_name("plan_nvim.lua")
                    ),
                ],
                env=environment,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(capture_file.is_file())
            state = capture_file.read_text(encoding="utf-8")
            self.assertNotIn("\x1b[<", state)
            self.assertIn("command_window=false", state)
            self.assertIn("natural=# note", state)

    def test_plan_comment_text_is_not_sent_to_translator(self) -> None:
        nvim = shutil.which("nvim")
        if nvim is None:
            self.skipTest("Neovim is unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            _, files = planui.create_session(state_dir, ["# note"])
            marker = state_dir / "translated"
            fake_client = state_dir / "fake_plan_client.py"
            fake_client.write_text(
                (
                    'from pathlib import Path\n'
                    f'Path("{marker}").write_text("called")\n'
                    'print("unexpected")\n'
                ),
                encoding="utf-8",
            )
            environment = os.environ.copy()
            environment.update(
                {
                    "CRAPSH_PLAN_NATURAL": str(files.natural),
                    "CRAPSH_PLAN_COMMAND": str(files.command),
                    "CRAPSH_PLAN_ACTION": str(files.action),
                    "CRAPSH_PLAN_CWD": "/tmp",
                    "CRAPSH_PLAN_PYTHON": sys.executable,
                    "CRAPSH_PLAN_CLIENT": str(fake_client),
                    "CRAPSH_PLAN_HEADLESS_TEST": "1",
                }
            )
            proc = subprocess.run(
                [
                    nvim,
                    "--headless",
                    "-u",
                    "NONE",
                    "-S",
                    str(
                        pathlib.Path(__file__).with_name("plan_nvim.lua")
                    ),
                ],
                env=environment,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse(marker.exists())
            self.assertEqual(
                files.command.read_text(encoding="utf-8").strip(),
                "# note",
            )

    def test_local_plan_line_translation(self) -> None:
        server, url = start_mock_server()
        try:
            node = crapsh.Node(
                "lemur",
                url,
                "qwen4-swift-iq3-s",
                5.0,
                "openai",
            )
            args = argparse.Namespace(
                cwd="/tmp",
                natural_line="list files in this directory",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = crapsh.cmd_translate_plan_line(node, args)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), "ls -la")
        routing = MockOllamaHandler.last_payload["routing_hints"]
        self.assertEqual(routing["feature"], "script_translation")
        self.assertEqual(
            routing["context"]["natural_line"],
            "list files in this directory",
        )
        self.assertIn("script_context", routing["context"])
        self.assertEqual(routing["context"]["script_context"], "(none)")

    def test_no_cluster_env_in_launcher(self) -> None:
        env = start_crapsh.build_environment({})
        self.assertEqual(env["CRAPSH_URL"], "http://127.0.0.1:8080")
        self.assertEqual(env["CRAPSH_MODEL"], "qwen4-ud-q4-ks")
        self.assertEqual(env["CRAPSH_ASK_MODEL"], "")
        self.assertEqual(env["CRAPSH_GEN_MODEL"], "")
        self.assertEqual(
            env["CRAPSH_SUMMARIZE_MODEL"],
            "aion-instruct-2.3b",
        )
        self.assertEqual(
            env["CRAPSH_SUMMARIZE_URL"],
            "http://127.0.0.1:8082",
        )
        self.assertEqual(env["CRAPSH_SYSTEM1_URL"], "http://127.0.0.1:8083")
        self.assertEqual(env["CRAPSH_SYSTEM1_MODEL"], "")
        self.assertNotIn("CRAPSH_T1_URL", env)
        self.assertNotIn("CRAPSH_T2_URL", env)
        self.assertNotIn("CRAPSH_T3A_URL", env)
        self.assertNotIn("CRAPSH_T3B_URL", env)
        self.assertEqual(env["CRAPSH_TIMEOUT"], "300.0")
        self.assertEqual(env["CRAPSH_PLAN_AFTER_COMMAND"], "0")
        self.assertEqual(env["CRAPSH_SF_AFTER_COMMAND"], "0")
        self.assertEqual(env["CRAPSH_IDLE_PLAN"], "0")
        self.assertEqual(env["CRAPSH_IDLE_TIMEOUT"], "120")
        self.assertEqual(env["CRAPSH_CONTEXT_GAUGE"], "1")
        self.assertEqual(env["CRAPSH_CONTEXT_TIMEOUT"], "0.3")
        self.assertEqual(env["CRAPSH_CONTEXT_MAX"], "32768")
        self.assertEqual(env["CRAPSH_MENU_MAX_TOKENS"], "512")
        self.assertEqual(env["CRAPSH_WARM_ON_START"], "1")
        self.assertEqual(env["CRAPSH_WARM_TIMEOUT"], "30")

    def test_media_model_settings_flow_through_launcher(self) -> None:
        profile = (
            pathlib.Path(__file__).with_name("profiles")
            / "media-models.ini"
        )
        settings = start_crapsh.load_settings(
            start_crapsh.parse_arguments(["--config", str(profile)]),
            {},
        )
        self.assertEqual(settings.tag_model, "custom-tag")
        self.assertEqual(settings.embed_model, "custom-embed")
        environment = start_crapsh.build_environment({}, settings)
        self.assertEqual(environment["CRAPSH_TAG_MODEL"], "custom-tag")
        self.assertEqual(environment["CRAPSH_EMBED_MODEL"], "custom-embed")
        self.assertEqual(environment["CRAPSH_QUERY_MODEL"], "")

    def test_all_automatics_profile_enables_non_autopilot_features(
        self,
    ) -> None:
        profile = (
            pathlib.Path(__file__).with_name("profiles")
            / "all-automatics.ini"
        )
        settings = start_crapsh.load_settings(
            start_crapsh.parse_arguments(["--config", str(profile)]),
            {},
        )
        self.assertTrue(settings.plan_after_command)
        self.assertTrue(settings.sf_after_command)
        self.assertTrue(settings.idle_plan)
        self.assertTrue(settings.warm_on_start)
        self.assertTrue(settings.memory)
        self.assertTrue(settings.context_gauge)
        environment = start_crapsh.build_environment({}, settings)
        self.assertNotIn("CRAPSH_AUTOPILOT_MODE", environment)

    def test_heavy_launcher_prepends_all_automatics_profile(self) -> None:
        with mock.patch(
            "start_crapsh_heavy.start_crapsh.main",
            return_value=17,
        ) as launch:
            rc = start_crapsh_heavy.main(["--dry-run"])
        self.assertEqual(rc, 17)
        arguments = launch.call_args.args[0]
        self.assertEqual(
            arguments,
            [
                "--config",
                str(
                    pathlib.Path(start_crapsh_heavy.__file__)
                    .with_name("profiles")
                    / "all-automatics.ini"
                ),
                "--dry-run",
            ],
        )

    def test_google_launcher_prepends_google_profile(self) -> None:
        import start_crapsh_google
        with mock.patch(
            "start_crapsh_google.start_crapsh.main",
            return_value=17,
        ) as launch:
            rc = start_crapsh_google.main(["--dry-run"])
        self.assertEqual(rc, 17)
        arguments = launch.call_args.args[0]
        self.assertEqual(
            arguments,
            [
                "--config",
                str(
                    pathlib.Path(start_crapsh_google.__file__)
                    .with_name("profiles")
                    / "google.ini"
                ),
                "--dry-run",
            ],
        )

    def test_launcher_accepts_google_api_mode(self) -> None:
        import start_crapsh
        profile = pathlib.Path(__file__).resolve().parent / "profiles" / "google.ini"
        settings = start_crapsh.load_settings(
            start_crapsh.parse_arguments(["--config", str(profile)]),
            {},
        )
        self.assertEqual(settings.api_mode, "google")
        self.assertEqual(settings.url, "https://generativelanguage.googleapis.com/v1beta/openai")
        self.assertEqual(settings.model, "gemini-flash-lite-latest")

    def test_interactive_mode_has_no_runtime_switch(self) -> None:
        env = start_crapsh.build_environment({})
        self.assertNotIn("AI_SH_MODE", env)
        self.assertNotIn("CRAPSH_AUTOPILOT_MODE", env)
        for flag in ("--ai-sh-mode", "--autopilot-mode"):
            with self.subTest(flag=flag), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    start_crapsh.parse_arguments([flag])

        files = [
            pathlib.Path(__file__).with_name("crapsh.py"),
            pathlib.Path(__file__).with_name("crapsh.zsh"),
            pathlib.Path(__file__).with_name("start_crapsh.py"),
            pathlib.Path(__file__).with_name("start_crapsh.ini"),
        ]
        source = "\n".join(path.read_text(encoding="utf-8") for path in files)
        self.assertNotIn("AI_SH_MODE", source)
        self.assertNotIn("agent_mode", source)
        self.assertNotIn("autopilot_mode", source)
        self.assertNotIn("CRAPSH_AUTOPILOT_MODE", source)

    def test_warm_command_uses_tiny_model_probe(self) -> None:
        node = crapsh.Node(
            "lemur",
            "http://127.0.0.1:8080",
            "qwen4-swift-iq4-xs",
            300.0,
            "openai",
        )
        args = argparse.Namespace(timeout=30)
        with mock.patch(
            "crapsh.generate_local",
            return_value=("OK", "lemur"),
        ) as generate:
            rc = crapsh.cmd_warm(node, args)
        self.assertEqual(rc, 0)
        call = generate.call_args
        self.assertEqual(call.kwargs["task"], "model_warmup")
        self.assertEqual(call.kwargs["json_mode"], False)

    def test_launcher_startup_warmup_is_opt_in(self) -> None:
        launcher = start_crapsh.load_settings(
            argparse.Namespace(
                config=[],
                py=None,
                state_dir=None,
                url=None,
                model=None,
                api_mode=None,
                timeout=None,
                completion_model=None,
                plan_model=None,
                summarize_model=None,
                summarize_url=None,
                fix_model=None,
                ask_model=None,
                gen_model=None,
                system1_url=None,
                system1_model=None,
                user_zshrc=None,
                no_user_zshrc=False,
                shell=None,
                plugin=None,
                tui_key=None,
                complete_key=None,
                tui_chord=None,
                complete_chord=None,
                plan_after_command=None,
                sf_after_command=None,
                idle_plan=None,
                idle_timeout=None,
                context_gauge=None,
                context_timeout=None,
                context_max=None,
                menu_max_tokens=None,
                warm_on_start=True,
                warm_timeout=30,
            ),
            {},
        )
        startup = start_crapsh.build_zshrc(launcher)
        self.assertIn("source ", startup)
        self.assertIn("_crapsh_warm_model", startup)

        launcher_disabled = start_crapsh.load_settings(
            argparse.Namespace(
                config=[],
                py=None,
                state_dir=None,
                url=None,
                model=None,
                api_mode=None,
                timeout=None,
                completion_model=None,
                plan_model=None,
                summarize_model=None,
                summarize_url=None,
                fix_model=None,
                ask_model=None,
                gen_model=None,
                system1_url=None,
                system1_model=None,
                user_zshrc=None,
                no_user_zshrc=False,
                shell=None,
                plugin=None,
                tui_key=None,
                complete_key=None,
                tui_chord=None,
                complete_chord=None,
                plan_after_command=None,
                sf_after_command=None,
                idle_plan=None,
                idle_timeout=None,
                context_gauge=None,
                context_timeout=None,
                context_max=None,
                menu_max_tokens=None,
                warm_on_start=False,
                warm_timeout=30,
            ),
            {},
        )
        startup_disabled = start_crapsh.build_zshrc(launcher_disabled)
        self.assertNotIn("_crapsh_warm_model", startup_disabled)

    def test_launcher_uses_global_zsh_terminal_initialization(self) -> None:
        completed: subprocess.CompletedProcess[list[str]] = (
            subprocess.CompletedProcess([], 0)
        )
        with mock.patch(
            "start_crapsh.subprocess.run",
            return_value=completed,
        ) as run:
            rc = start_crapsh.main([])
        self.assertEqual(rc, 0)
        command = run.call_args.args[0]
        self.assertNotIn("-d", command)
        self.assertIn("-i", command)

    def test_zsh_shift_tab_binding_and_fallback_chords(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        proc = subprocess.run(
            [
                "zsh",
                "-f",
                "-c",
                f'source "{zsh_file}"; bindkey "^G"; bindkey "^[[Z"; bindkey "^Xg"; bindkey "^Xc"',
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("_crapsh_tui_widget", proc.stdout)
        self.assertIn("_crapsh_complete_widget", proc.stdout)

    def test_zsh_precmd_updates_previous_context_before_plan(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        source_text = zsh_file.read_text(encoding="utf-8")
        precmd_start = source_text.index("_crapsh_precmd() {")
        precmd_end = source_text.index("\n# Summarize", precmd_start)
        precmd_body = source_text[precmd_start:precmd_end]
        self.assertLess(
            precmd_body.index("_CRAPSH_PREVIOUS_CMD=$_CRAPSH_LAST_CMD"),
            precmd_body.index("_crapsh_plan_after_command"),
        )
        self.assertLess(
            precmd_body.index("_CRAPSH_PREVIOUS_EXIT=$_CRAPSH_LAST_EXIT"),
            precmd_body.index("_crapsh_plan_after_command"),
        )
        self.assertLess(
            precmd_body.index("_CRAPSH_PREVIOUS_OUTPUT_FILE=$_CRAPSH_OUTPUT_FILE"),
            precmd_body.index("_crapsh_plan_after_command"),
        )

    def test_zsh_choose_plan_action_prepends_last_fix_and_deduplicates(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        code = (
            f'source "{zsh_file}"\n'
            'fzf() { head -n 1; }\n'
            '_CRAPSH_LAST_FIX_CMD="git status"\n'
            '_CRAPSH_LAST_FIX_REASON="typo in subcommand"\n'
            '_crapsh_choose_plan_action '\
            '\'{"actions":[{"label":"Retry","cmd":"git status"},{"label":"Diff","cmd":"git diff"}]}\'\n'
            'echo "REPLY=[$REPLY]"\n'
        )
        proc = subprocess.run(
            ["zsh", "-f", "-c", code],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.strip(), "REPLY=[git status]", proc.stderr)

    def test_zsh_background_spinner_is_quiet_and_waits(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        source_text = zsh_file.read_text(encoding="utf-8")
        self.assertIn("setopt localoptions no_monitor", source_text)
        self.assertIn("wait \"$pid\"", source_text)
        self.assertIn("_crapsh_run_spinner", source_text)
        self.assertIn("⠋", source_text)
        self.assertIn("\\033[0 q", source_text)

    def test_zsh_spinner_runs_exact_command_and_preserves_output(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            output_file = pathlib.Path(tmp) / "spinner.out"
            code = (
                f'source "{zsh_file}"\n'
                '_crapsh_spinner_stop() { :; }\n'
                'zle() { :; }\n'
                f'_crapsh_run_spinner "{output_file}" "testing" '
                "python3 -c 'print(\"spinner-ok\")'\n"
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
            )
            output = (
                output_file.read_text(encoding="utf-8")
                if output_file.exists()
                else ""
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(output.strip(), "spinner-ok")

    def test_zsh_completion_widget_consumes_spinner_output(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            fake_client = pathlib.Path(tmp) / "fake_crapsh.py"
            fake_client.write_text(
                'print("git status")\n',
                encoding="utf-8",
            )
            code = (
                'zle() { :; }\n'
                f'source "{zsh_file}"\n'
                f'CRAPSH_PY="{fake_client}"\n'
                f'CRAPSH_STATE_DIR="{tmp}"\n'
                'BUFFER="git st"\n'
                '_crapsh_complete_widget\n'
                'printf "BUFFER=%s\\n" "$BUFFER"\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("BUFFER=git status", proc.stdout)

    def test_zsh_planner_widget_consumes_spinner_output(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            fake_client = pathlib.Path(tmp) / "fake_crapsh.py"
            fake_client.write_text(
                (
                    'import json\n'
                    'print(json.dumps({"node": "test", "actions": '
                    '[{"label": "Check status", "cmd": "git status"}]}))\n'
                ),
                encoding="utf-8",
            )
            code = (
                'zle() { :; }\n'
                'fzf() { head -n 1; }\n'
                f'source "{zsh_file}"\n'
                f'CRAPSH_PY="{fake_client}"\n'
                f'CRAPSH_STATE_DIR="{tmp}"\n'
                'BUFFER=""\n'
                '_crapsh_tui_widget\n'
                'printf "BUFFER=%s\\n" "$BUFFER"\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("BUFFER=git status", proc.stdout)

    def test_zsh_planner_opens_fzf_after_inference_finishes(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        source_text = zsh_file.read_text(encoding="utf-8")
        self.assertIn('"$CRAPSH_PY" plan', source_text)
        self.assertIn('--request "$BUFFER"', source_text)
        self.assertIn("_crapsh_choose_plan_action", source_text)
        self.assertNotIn('"$CRAPSH_PY" tui', source_text)
        self.assertIn("--select-1", source_text)
        self.assertIn("--exit-0", source_text)

    def test_zsh_planner_forwards_current_buffer_as_request(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            fake_client = pathlib.Path(tmp) / "fake_crapsh.py"
            marker = pathlib.Path(tmp) / "request.txt"
            fake_client.write_text(
                (
                    'import json\n'
                    'import sys\n'
                    f'open("{marker}", "w").write('
                    'sys.argv[sys.argv.index("--request") + 1])\n'
                    'print(json.dumps({"node": "test", "actions": []}))\n'
                ),
                encoding="utf-8",
            )
            code = (
                'zle() { :; }\n'
                f'source "{zsh_file}"\n'
                f'CRAPSH_PY="{fake_client}"\n'
                f'CRAPSH_STATE_DIR="{tmp}"\n'
                'BUFFER="show staged files"\n'
                '_crapsh_tui_widget\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(
                marker.read_text(encoding="utf-8"),
                "show staged files",
            )

    def test_zsh_plan_action_parser_rejects_partial_json(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        code = (
            f'source "{zsh_file}"\n'
            'BUFFER="add standard python git ignores"\n'
            '_crapsh_choose_plan_action '
            '\'{"node":"none","reason":"Unterminated string starting at"}\'\n'
            'printf "REPLY=%s\\n" "$REPLY"\n'
        )
        proc = subprocess.run(
            ["zsh", "-f", "-c", code],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("[crapsh] Invalid planner response", proc.stderr)
        self.assertIn("REPLY=", proc.stdout)
        self.assertNotIn("Unterminated string", proc.stderr)

    def test_zsh_planner_reports_failure_without_raw_json(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            fake_client = pathlib.Path(tmp) / "fake_crapsh.py"
            fake_client.write_text(
                (
                    'import json\n'
                    'print(json.dumps({"node": "none", "actions": [], '
                    '"reason": "Planner response truncated"}))\n'
                    'raise SystemExit(1)\n'
                ),
                encoding="utf-8",
            )
            code = (
                'zle() { :; }\n'
                f'source "{zsh_file}"\n'
                f'CRAPSH_PY="{fake_client}"\n'
                f'CRAPSH_STATE_DIR="{tmp}"\n'
                'BUFFER="ignore pyc files"\n'
                '_crapsh_tui_widget\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(
                "[crapsh] Planner response truncated",
                proc.stderr,
            )
            self.assertNotIn('{"node": "none"', proc.stderr)

    def test_zsh_plan_parser_python_syntax(self) -> None:
        cmd = 'import json,sys; d=json.loads(\'{"actions": [{"label": "test action", "cmd": "echo hello"}]}\'); [print("%d. %s :: %s" % (i, a.get("label", "action"), a.get("cmd", ""))) for i,a in enumerate(d.get("actions",[]),1)]'
        proc = subprocess.run(
            ["python3", "-c", cmd],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("1. test action :: echo hello", proc.stdout)

    def test_zsh_ask_alias_presents_choices_without_executing(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            fake_client = pathlib.Path(tmp) / "fake_crapsh.py"
            marker = pathlib.Path(tmp) / "args.txt"
            fake_client.write_text(
                (
                    'import json\n'
                    'import sys\n'
                    f'open("{marker}", "w").write(" ".join(sys.argv[1:]))\n'
                    'last = sys.argv[sys.argv.index("--last-cmd") + 1]\n'
                    'print(json.dumps({"node": "test", '
                    '"answer": "LAST=" + last, "actions": '
                    '[{"label": "Inspect", "cmd": "git status"}]}))\n'
                ),
                encoding="utf-8",
            )
            code = (
                'zle() { :; }\n'
                'fzf() { head -n 1; }\n'
                'print() { if [[ "$1" == "-z" ]]; then '
                'printf "QUEUED=%s\\n" "${@: -1}"; '
                'else builtin print "$@"; fi; }\n'
                f'source "{zsh_file}"\n'
                f'CRAPSH_PY="{fake_client}"\n'
                f'CRAPSH_STATE_DIR="{tmp}"\n'
                '_CRAPSH_PREVIOUS_CMD="git status"\n'
                '_CRAPSH_PREVIOUS_EXIT=0\n'
                '_CRAPSH_PREVIOUS_OUTPUT_FILE=""\n'
                'ask "how do I inspect this?"\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
            )
            arguments = marker.read_text(encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("LAST=git status", proc.stdout)
        self.assertIn("QUEUED=git status", proc.stdout)
        self.assertIn("--conversation-file", arguments)
        self.assertIn("ask.history.", arguments)

    def test_zsh_ask_alias_forwards_piped_context_file(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            fake_client = pathlib.Path(tmp) / "fake_crapsh.py"
            marker = pathlib.Path(tmp) / "piped.txt"
            fake_client.write_text(
                (
                    'import json\n'
                    'import pathlib\n'
                    'import sys\n'
                    'stdin_file = pathlib.Path('
                    'sys.argv[sys.argv.index("--stdin-file") + 1])\n'
                    f'open("{marker}", "w").write(stdin_file.read_text())\n'
                    'print(json.dumps({"node": "test", '
                    '"answer": "Piped context received", "actions": []}))\n'
                ),
                encoding="utf-8",
            )
            code = (
                'zle() { :; }\n'
                f'source "{zsh_file}"\n'
                f'CRAPSH_PY="{fake_client}"\n'
                f'CRAPSH_STATE_DIR="{tmp}"\n'
                'printf "alpha\\nbeta\\n" | ask "what is in this file?"\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
            )
            piped = marker.read_text(encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Piped context received", proc.stdout)
        self.assertEqual(piped, "alpha\nbeta\n")

    def test_zsh_maybe_alias_prints_probability_without_actions(
        self,
    ) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            fake_client = pathlib.Path(tmp) / "fake_crapsh.py"
            piped_marker = pathlib.Path(tmp) / "piped.txt"
            args_marker = pathlib.Path(tmp) / "args.txt"
            output_marker = pathlib.Path(tmp) / "last-output.txt"
            output_marker.write_text("git status output tail\n")
            fake_client.write_text(
                (
                    'import pathlib\n'
                    'import sys\n'
                    f'open("{args_marker}", "w").write(" ".join(sys.argv[1:]))\n'
                    'stdin_file = pathlib.Path('
                    'sys.argv[sys.argv.index("--stdin-file") + 1])\n'
                    f'open("{piped_marker}", "w").write(stdin_file.read_text())\n'
                    'print("maybe: yes=82% no=18%")\n'
                ),
                encoding="utf-8",
            )
            code = (
                f'source "{zsh_file}"\n'
                f'CRAPSH_PY="{fake_client}"\n'
                f'CRAPSH_STATE_DIR="{tmp}"\n'
                f'_CRAPSH_PREVIOUS_OUTPUT_FILE="{output_marker}"\n'
                '_CRAPSH_PREVIOUS_CMD="git status"\n'
                '_CRAPSH_PREVIOUS_EXIT=1\n'
                'printf "This command only greps files.\\n" '
                '| maybe "is this read-only?"\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
            )
            arguments = args_marker.read_text(encoding="utf-8")
            piped = piped_marker.read_text(encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("maybe: yes=82% no=18%", proc.stdout)
        self.assertNotIn("QUEUED=", proc.stdout)
        self.assertNotIn('"actions"', proc.stdout)
        self.assertIn("maybe --cwd", arguments)
        self.assertIn(
            "--question is this read-only?",
            arguments,
        )
        self.assertIn("--last-cmd git status", arguments)
        self.assertIn("--exit-code 1", arguments)
        self.assertIn("--output-tail", arguments)
        self.assertIn("git status output tail", arguments)
        self.assertIn("--conversation-file", arguments)
        self.assertIn("maybe.history.", arguments)
        self.assertEqual(piped, "This command only greps files.\n")

    def test_zsh_risk_alias_prints_choice_without_actions(
        self,
    ) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            fake_client = pathlib.Path(tmp) / "fake_crapsh.py"
            piped_marker = pathlib.Path(tmp) / "piped.txt"
            args_marker = pathlib.Path(tmp) / "args.txt"
            fake_client.write_text(
                (
                    'import pathlib\n'
                    'import sys\n'
                    f'open("{args_marker}", "w").write(" ".join(sys.argv[1:]))\n'
                    'stdin_file = pathlib.Path('
                    'sys.argv[sys.argv.index("--stdin-file") + 1])\n'
                    f'open("{piped_marker}", "w").write(stdin_file.read_text())\n'
                    'print("risk: destructive  destructive=91%  mutating=5%  read_only=2%  unclear=2%")\n'
                ),
                encoding="utf-8",
            )
            code = (
                f'source "{zsh_file}"\n'
                f'CRAPSH_PY="{fake_client}"\n'
                f'CRAPSH_STATE_DIR="{tmp}"\n'
                'printf "The build directory is disposable.\\n" '
                '| risk "delete the build directory"\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
            )
            arguments = args_marker.read_text(encoding="utf-8")
            piped = piped_marker.read_text(encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("risk: destructive", proc.stdout)
        self.assertNotIn("QUEUED=", proc.stdout)
        self.assertNotIn('"actions"', proc.stdout)
        self.assertIn("risk --cwd", arguments)
        self.assertIn(
            "--operation delete the build directory",
            arguments,
        )
        self.assertIn("--conversation-file", arguments)
        self.assertIn("risk.history.", arguments)
        self.assertEqual(piped, "The build directory is disposable.\n")

    def test_zsh_triage_alias_prints_choice_without_actions(
        self,
    ) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            fake_client = pathlib.Path(tmp) / "fake_crapsh.py"
            piped_marker = pathlib.Path(tmp) / "piped.txt"
            args_marker = pathlib.Path(tmp) / "args.txt"
            fake_client.write_text(
                (
                    'import pathlib\n'
                    'import sys\n'
                    f'open("{args_marker}", "w").write(" ".join(sys.argv[1:]))\n'
                    'stdin_file = pathlib.Path('
                    'sys.argv[sys.argv.index("--stdin-file") + 1])\n'
                    f'open("{piped_marker}", "w").write(stdin_file.read_text())\n'
                    'print("triage: file_search  file_search=88%  qa=5%  shell_command=3%  plan=2%  code_generation=1%  explanation=1%")\n'
                ),
                encoding="utf-8",
            )
            code = (
                f'source "{zsh_file}"\n'
                f'CRAPSH_PY="{fake_client}"\n'
                f'CRAPSH_STATE_DIR="{tmp}"\n'
                'printf "TODO items appear in src/.\\n" '
                '| triage "find TODO comments"\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
            )
            arguments = args_marker.read_text(encoding="utf-8")
            piped = piped_marker.read_text(encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("triage: file_search", proc.stdout)
        self.assertNotIn("QUEUED=", proc.stdout)
        self.assertNotIn('"actions"', proc.stdout)
        self.assertIn("triage --cwd", arguments)
        self.assertIn(
            "--request find TODO comments",
            arguments,
        )
        self.assertIn("--conversation-file", arguments)
        self.assertIn("triage.history.", arguments)
        self.assertEqual(piped, "TODO items appear in src/.\n")

    def test_zsh_gen_alias_returns_code_and_forwards_piped_context(
        self,
    ) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            fake_client = pathlib.Path(tmp) / "fake_crapsh.py"
            piped_marker = pathlib.Path(tmp) / "piped.txt"
            args_marker = pathlib.Path(tmp) / "args.txt"
            output_marker = pathlib.Path(tmp) / "last-output.txt"
            output_marker.write_text("git status output tail\n")
            fake_client.write_text(
                (
                    'import pathlib\n'
                    'import sys\n'
                    f'open("{args_marker}", "w").write(" ".join(sys.argv[1:]))\n'
                    'stdin_file = pathlib.Path('
                    'sys.argv[sys.argv.index("--stdin-file") + 1])\n'
                    f'open("{piped_marker}", "w").write(stdin_file.read_text())\n'
                    'print("def add(a, b):\\n    return a + b")\n'
                ),
                encoding="utf-8",
            )
            code = (
                f'source "{zsh_file}"\n'
                f'CRAPSH_PY="{fake_client}"\n'
                f'CRAPSH_STATE_DIR="{tmp}"\n'
                f'_CRAPSH_PREVIOUS_OUTPUT_FILE="{output_marker}"\n'
                '_CRAPSH_PREVIOUS_CMD="git status"\n'
                '_CRAPSH_PREVIOUS_EXIT=1\n'
                'printf "Existing API: def add(a, b): pass\\n" '
                '| gen "implement the add function"\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
            )
            arguments = args_marker.read_text(encoding="utf-8")
            piped = piped_marker.read_text(encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("def add(a, b):", proc.stdout)
        self.assertIn("return a + b", proc.stdout)
        self.assertNotIn("QUEUED=", proc.stdout)
        self.assertIn("gen --cwd", arguments)
        self.assertIn("--prompt implement the add function", arguments)
        self.assertIn("--last-cmd git status", arguments)
        self.assertIn("--exit-code 1", arguments)
        self.assertIn("--output-tail", arguments)
        self.assertIn("git status output tail", arguments)
        self.assertEqual(piped, "Existing API: def add(a, b): pass\n")

    def test_zsh_qa_alias_forwards_files_and_piped_context(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            fake_client = pathlib.Path(tmp) / "fake_crapsh.py"
            marker = pathlib.Path(tmp) / "qa-args.txt"
            fake_client.write_text(
                (
                    'import json\n'
                    'import pathlib\n'
                    'import sys\n'
                    'marker = pathlib.Path('
                    f'"{marker}")\n'
                    'marker.write_text(" ".join(sys.argv[1:]))\n'
                    'print(json.dumps({"node": "test", '
                    '"summary": "QA complete", "findings": '
                    '[{"severity": "high", "file": "a.py", '
                    '"line": 1, "message": "broken", "fix": "fix it"}], '
                    '"actions": []}))\n'
                ),
                encoding="utf-8",
            )
            code = (
                f'source "{zsh_file}"\n'
                f'CRAPSH_PY="{fake_client}"\n'
                f'CRAPSH_STATE_DIR="{tmp}"\n'
                'printf "piped requirement\\n" | qa a.py b.zsh\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
            )
            arguments = marker.read_text(encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("QA complete", proc.stdout)
        self.assertIn("[high]", proc.stdout)
        self.assertIn("--stdin-file", arguments)
        self.assertIn("--file a.py", arguments)
        self.assertIn("--file b.zsh", arguments)

    def test_interactive_qa_is_denylisted(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        source_text = zsh_file.read_text(encoding="utf-8")
        self.assertIn("plan ask gen maybe risk triage model qa", source_text)
        self.assertIn("_CRAPSH_PREVIOUS_OUTPUT_FILE", source_text)

    def test_zsh_model_alias_queues_explicit_restart(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            fake_client = pathlib.Path(tmp) / "fake_crapsh.py"
            fake_client.write_text(
                (
                    'import json\n'
                    'print(json.dumps({"active_ids": ["active-model"], '
                    '"error": "", "profiles": ['
                    '{"alias": "active-model", "active": True, '
                    '"available": True, "restart_command": ""},'
                    '{"alias": "other-model", "active": False, '
                    '"available": True, "restart_command": '
                    '"python3 lifecycle.py restart --execute"}]}))\n'
                ),
                encoding="utf-8",
            )
            code = (
                'zle() { :; }\n'
                'fzf() { sed -n 2p; }\n'
                'print() { if [[ "$1" == "-z" ]]; then '
                'printf "QUEUED=%s\\n" "${@: -1}"; '
                'else builtin print "$@"; fi; }\n'
                f'source "{zsh_file}"\n'
                f'CRAPSH_PY="{fake_client}"\n'
                'model\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(
            "QUEUED=python3 lifecycle.py restart --execute",
            proc.stdout,
        )

    def test_zsh_ikllama_start_stop_functions_exist(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        code = (
            f'source "{zsh_file}"\n'
            'whence -v ikllama-start\n'
            'whence -f ikllama-start\n'
            'whence -v ikllama-stop\n'
            'whence -f ikllama-stop\n'
            'whence -v ikllama-status\n'
            'whence -f ikllama-status\n'
        )
        proc = subprocess.run(
            ["zsh", "-f", "-c", code],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(
            "ikllama-start is a shell function",
            proc.stdout,
        )
        self.assertIn(
            "/usr/local/sbin/ikllamaactivate",
            proc.stdout,
        )
        self.assertIn(
            "ikllama-stop is a shell function",
            proc.stdout,
        )
        self.assertIn(
            "ikllama-status is a shell function",
            proc.stdout,
        )

    def test_zsh_plan_alias_launches_editor(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            fake_client = pathlib.Path(tmp) / "fake_crapsh.py"
            fake_client.write_text(
                'import sys; print(" ".join(sys.argv[1:]))\n',
                encoding="utf-8",
            )
            code = (
                f'source "{zsh_file}"\n'
                f'CRAPSH_PY="{fake_client}"\n'
                'plan "list files"\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
                cwd=tmp,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("planedit", proc.stdout)
        self.assertIn("--initial # list files", proc.stdout)
        self.assertIn(f"--cwd {tmp}", proc.stdout)

    def test_zsh_plan_alias_forwards_piped_context_file(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            fake_client = pathlib.Path(tmp) / "fake_crapsh.py"
            marker = pathlib.Path(tmp) / "piped-plan.txt"
            fake_client.write_text(
                (
                    'import pathlib\n'
                    'import sys\n'
                    'stdin_file = pathlib.Path('
                    'sys.argv[sys.argv.index("--stdin-file") + 1])\n'
                    f'open("{marker}", "w").write(stdin_file.read_text())\n'
                    'print("planedit")\n'
                ),
                encoding="utf-8",
            )
            code = (
                f'source "{zsh_file}"\n'
                f'CRAPSH_PY="{fake_client}"\n'
                f'CRAPSH_STATE_DIR="{tmp}"\n'
                'printf "first line\\nsecond line\\n" | plan "review input"\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
                cwd=tmp,
            )
            piped = marker.read_text(encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(piped, "first line\nsecond line\n")

    def test_plan_editor_generates_steps_from_piped_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stdin_file = pathlib.Path(tmp) / "plan.stdin.txt"
            stdin_file.write_text(
                "Alpha data\nBeta data\n",
                encoding="utf-8",
            )
            args = argparse.Namespace(
                cwd=tmp,
                initial="# Review input",
                stdin_file=stdin_file,
            )
            generated = json.dumps(
                {
                    "title": "Review input",
                    "steps": [
                        "Read the Alpha data",
                        "Compare it with the Beta data",
                        "Summarize the differences",
                    ],
                }
            )
            node = crapsh.Node(
                "lemur",
                "http://127.0.0.1:8080",
                "qwen4-swift-iq4-xs",
                300.0,
                "openai",
            )
            with (
                mock.patch(
                    "crapsh.generate_local",
                    return_value=(generated, "lemur"),
                ),
                mock.patch(
                    "planui.run_editor",
                    return_value=0,
                ) as run_editor,
            ):
                rc = crapsh.cmd_plan_editor(node, args)
        self.assertEqual(rc, 0)
        kwargs = run_editor.call_args.kwargs
        self.assertEqual(
            kwargs["initial"],
            [
                "# Review input",
                "Read the Alpha data",
                "Compare it with the Beta data",
                "Summarize the differences",
            ],
        )
        self.assertTrue(kwargs["pipe_seed"])

    def test_preexec_bypasses_capture_when_all_fds_are_tty(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        source_text = zsh_file.read_text(encoding="utf-8")
        self.assertIn(
            "[[ -t 0 && -t 1 && -t 2 ]]",
            source_text,
        )
        self.assertNotIn("  vim view ", source_text)

    def test_view_in_pty_is_not_captured_or_warned(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            text_file = pathlib.Path(tmp) / "swatchfiles.list"
            text_file.write_text("alpha\nbeta\n", encoding="utf-8")
            master, slave = pty.openpty()
            proc = subprocess.Popen(
                [
                    "zsh",
                    "-f",
                    "-i",
                    "-c",
                    f'source "{zsh_file}"; view "{text_file}"',
                ],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                start_new_session=True,
            )
            os.close(slave)
            try:
                time.sleep(0.5)
                os.write(master, b":qa\r")
                proc.wait(timeout=5)
                output = os.read(master, 16384)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=5)
                os.close(master)
        decoded = output.decode("utf-8", errors="replace")
        self.assertNotIn("Output is not to a terminal", decoded)
        self.assertNotIn("Input is not from a terminal", decoded)

    def test_interactive_tuis_are_not_captured(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        code = (
            f'source "{zsh_file}"\n'
            '_CRAPSH_LAST_CMD="git status"\n'
            'for command in plan ask gen maybe risk triage model qa "git status"; do\n'
            '  _CRAPSH_OUTPUT_FILE=""\n'
            '  _crapsh_preexec "$command"\n'
            '  printf "%s:%s:%s\\n" "$command" '
            '"$_CRAPSH_OUTPUT_FILE" "$_CRAPSH_LAST_CMD"\n'
            'done\n'
        )
        proc = subprocess.run(
            ["zsh", "-f", "-c", code],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("plan::git status\n", proc.stdout)
        self.assertIn("ask::git status\n", proc.stdout)
        self.assertIn("gen::git status\n", proc.stdout)
        self.assertIn("maybe::git status\n", proc.stdout)
        self.assertIn("risk::git status\n", proc.stdout)
        self.assertIn("triage::git status\n", proc.stdout)
        self.assertIn("model::git status\n", proc.stdout)
        self.assertIn("qa::git status\n", proc.stdout)
        self.assertIn("git status:", proc.stdout)
        self.assertIn(":git status\n", proc.stdout)

    def test_zsh_inference_can_be_cancelled_explicitly(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        source_text = zsh_file.read_text(encoding="utf-8")
        self.assertIn('_CRAPSH_SPINNER_PID="$pid"', source_text)
        self.assertIn("_crapsh_cancel_inference", source_text)
        self.assertIn("kill -INT", source_text)
        self.assertIn("kill -TERM", source_text)
        self.assertNotIn("TRAPINT()", source_text)
        self.assertIn("localtraps", source_text)
        self.assertIn("trap '_crapsh_cancel_inference' INT", source_text)
        self.assertIn("_crapsh_interrupt_widget", source_text)

    def test_zsh_idle_plan_and_sf_modes_are_opt_in(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        source_text = zsh_file.read_text(encoding="utf-8")
        self.assertIn("CRAPSH_IDLE_PLAN", source_text)
        self.assertIn("CRAPSH_IDLE_TIMEOUT", source_text)
        self.assertIn("TRAPALRM", source_text)
        self.assertIn("_crapsh_idle_cancel", source_text)
        self.assertIn("CRAPSH_PLAN_AFTER_COMMAND", source_text)
        self.assertIn("CRAPSH_SF_AFTER_COMMAND", source_text)

    def test_zsh_sf_forwards_exit_context_to_summarizer(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            fake_client = pathlib.Path(tmp) / "fake_crapsh.py"
            args_marker = pathlib.Path(tmp) / "args.txt"
            output_file = pathlib.Path(tmp) / "output.log"
            output_file.write_text(
                "FAILED parser test\n" + "detail\n" * 101,
                encoding="utf-8",
            )
            fake_client.write_text(
                (
                    'import sys\n'
                    f'open("{args_marker}", "w").write(" ".join(sys.argv[1:]))\n'
                    'print("status=fail exit_code=2")\n'
                ),
                encoding="utf-8",
            )
            code = (
                f'source "{zsh_file}"\n'
                f'CRAPSH_PY="{fake_client}"\n'
                f'CRAPSH_STATE_DIR="{tmp}"\n'
                'CRAPSH_SF_AFTER_COMMAND=1\n'
                f'_CRAPSH_OUTPUT_FILE="{output_file}"\n'
                '_CRAPSH_LAST_CMD="make -j8"\n'
                '_crapsh_sf_after_command 2\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
            )
            arguments = args_marker.read_text(encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("status=fail exit_code=2", proc.stdout)
        self.assertIn("summarize --log-file", arguments)
        self.assertIn("--exit-code 2", arguments)
        self.assertIn("--cmd make -j8", arguments)
        self.assertIn("--cwd ", arguments)
        self.assertIn("--git-status", arguments)
        self.assertIn("--history", arguments)
        self.assertIn("--output-tail", arguments)

    def test_zsh_context_gauge_is_on_first_prompt_line(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            cache = pathlib.Path(tmp) / "context.cache"
            cache.write_text("ctx=256/32768\n", encoding="utf-8")
            code = (
                "theme_precmd() { PROMPT='%K{blue}user cwd%k %# '; }\n"
                "precmd_functions=(theme_precmd)\n"
                "PROMPT='initial prompt'\n"
                "COLUMNS=40\n"
                "RPROMPT='existing'\n"
                f'source "{zsh_file}"\n'
                '_crapsh_context_refresh() { :; }\n'
                f'CRAPSH_STATE_DIR="{tmp}"\n'
                f'_CRAPSH_CONTEXT_CACHE="{cache}"\n'
                'for hook in "${precmd_functions[@]}"; do "$hook"; done\n'
                'printf "PROMPT=%q\\nRPROMPT=%q\\nPADDING=%s\\n" '
                '"$PROMPT" "$RPROMPT" "$_CRAPSH_GAUGE_PADDING"\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(
            "%B%F\\{cyan\\}ctx=256/32768%f$'\\n'%B%F\\{white\\}%\\#\\ ",
            proc.stdout,
        )
        self.assertTrue(
            proc.stdout.startswith(
                "PROMPT=%B%F\\{white\\}%K\\{17\\}user"
            )
        )
        self.assertIn("PADDING=18", proc.stdout)
        self.assertIn("RPROMPT=existing", proc.stdout)

    def test_zsh_context_gauge_uses_two_line_layout(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            cache = pathlib.Path(tmp) / "context.cache"
            cache.write_text("ctx=256/32768\n", encoding="utf-8")
            code = (
                "theme_precmd() { "
                "PROMPT=$'%K{blue}jeff@host%k "
                "%F{cyan}/tmp%f\\n%K{green}banner%k %# '; }\n"
                "precmd_functions=(theme_precmd)\n"
                "PROMPT='initial prompt'\n"
                "COLUMNS=80\n"
                f'source "{zsh_file}"\n'
                '_crapsh_context_refresh() { :; }\n'
                f'CRAPSH_STATE_DIR="{tmp}"\n'
                f'_CRAPSH_CONTEXT_CACHE="{cache}"\n'
                'for hook in "${precmd_functions[@]}"; do "$hook"; done\n'
                'printf "PROMPT=%q\\n" "$PROMPT"\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("jeff@host", proc.stdout)
        self.assertIn("banner", proc.stdout)
        self.assertIn("ctx=256/32768", proc.stdout)
        self.assertEqual(proc.stdout.count("$'\\n'"), 1)
        self.assertIn(
            "$'\\n'%B%F\\{white\\}%\\#\\ ",
            proc.stdout,
        )

    def test_zsh_context_gauge_preserves_adam1_banner_through_precmd(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            cache = pathlib.Path(tmp) / "context.cache"
            cache.write_text("ctx=256/32768\n", encoding="utf-8")
            code = (
                "autoload -Uz promptinit\n"
                "promptinit\n"
                "prompt adam1\n"
                "COLUMNS=120\n"
                f'source "{zsh_file}"\n'
                '_crapsh_context_refresh() { :; }\n'
                f'CRAPSH_STATE_DIR="{tmp}"\n'
                f'_CRAPSH_CONTEXT_CACHE="{cache}"\n'
                'for hook in "${precmd_functions[@]}"; do "$hook"; done\n'
                'printf "PROMPT1=%q\\n" "$PROMPT"\n'
                'for hook in "${precmd_functions[@]}"; do "$hook"; done\n'
                'printf "PROMPT2=%q\\n" "$PROMPT"\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(proc.stdout.startswith("PROMPT1="), proc.stdout)
        self.assertIn("PROMPT2=", proc.stdout)
        self.assertEqual(proc.stdout.count("PROMPT"), 2)
        self.assertEqual(proc.stdout.count("ctx=256/32768"), 2)
        self.assertEqual(proc.stdout.count("$'\\n'"), 2)
        self.assertNotIn("%F{cyan}ctx=256/32768%f\n", proc.stdout)
        self.assertIn("%n@%m", proc.stdout)
        self.assertNotIn("\\C-M", proc.stdout)
        self.assertIn("%B%F\\{white\\}%K\\{17\\}", proc.stdout)
        self.assertIn("%B%F\\{cyan\\}", proc.stdout)
        self.assertIn("%B%F\\{white\\}%\\#", proc.stdout)
        self.assertIn("%B%F\\{cyan\\}ctx=256/32768", proc.stdout)

    def test_zsh_warm_on_start_runs_background_probe_once(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            marker = pathlib.Path(tmp) / "warm.args"
            fake_client = pathlib.Path(tmp) / "fake_crapsh.py"
            fake_client.write_text(
                (
                    'import sys\n'
                    f'open("{marker}", "w").write(" ".join(sys.argv[1:]))\n'
                ),
                encoding="utf-8",
            )
            code = (
                f'source "{zsh_file}"\n'
                f'CRAPSH_PY="{fake_client}"\n'
                f'CRAPSH_STATE_DIR="{tmp}"\n'
                'CRAPSH_WARM_ON_START=1\n'
                'CRAPSH_WARM_TIMEOUT=30\n'
                '_crapsh_warm_model\n'
                'sleep 0.2\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
            )
            arguments = (
                marker.read_text(encoding="utf-8")
                if marker.exists()
                else ""
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("warm", arguments)
        self.assertIn("--timeout 30", arguments)

    def test_zsh_context_gauge_handles_prompt_without_hash_marker(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            cache = pathlib.Path(tmp) / "context.cache"
            cache.write_text("ctx=42/32768\n", encoding="utf-8")
            code = (
                "PROMPT='jeff-Lemur-Pro% '\n"
                "COLUMNS=80\n"
                f'source "{zsh_file}"\n'
                '_crapsh_context_refresh() { :; }\n'
                f'CRAPSH_STATE_DIR="{tmp}"\n'
                f'_CRAPSH_CONTEXT_CACHE="{cache}"\n'
                "_crapsh_context_precmd\n"
                "_crapsh_context_precmd\n"
                'printf "PROMPT=%q\\nRPROMPT=%q\\n" "$PROMPT" "$RPROMPT"\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ctx=42/32768", proc.stdout)
        self.assertIn("$'\\n'%B%F\\{white\\}%\\ ", proc.stdout)
        self.assertNotRegex(proc.stdout, r"(?m)^ctx=42/32768$")

    def test_zsh_context_gauge_never_prints_standalone_gauge(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            cache = pathlib.Path(tmp) / "context.cache"
            cache.write_text("ctx=256/32768\n", encoding="utf-8")
            code = (
                "PROMPT='%K{blue}jeff@host%k%#'\n"
                "COLUMNS=80\n"
                f'source "{zsh_file}"\n'
                '_crapsh_context_refresh() { :; }\n'
                f'CRAPSH_STATE_DIR="{tmp}"\n'
                f'_CRAPSH_CONTEXT_CACHE="{cache}"\n'
                "_crapsh_context_precmd\n"
                'printf "PROMPT=%q\\n" "$PROMPT"\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(proc.stdout.startswith("PROMPT="), proc.stdout)
        self.assertNotIn("\nctx=", proc.stdout)
        self.assertIn("ctx=256/32768", proc.stdout)
        self.assertEqual(proc.stdout.count("$'\\n'"), 1)

    def test_zsh_context_gauge_recovers_cleared_theme_prompt(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            cache = pathlib.Path(tmp) / "context.cache"
            cache.write_text("ctx=256/32768\n", encoding="utf-8")
            code = (
                "PROMPT='%K{blue}jeff@host%k /tmp %# '\n"
                "COLUMNS=80\n"
                f'source "{zsh_file}"\n'
                '_crapsh_context_refresh() { :; }\n'
                f'_CRAPSH_CONTEXT_CACHE="{cache}"\n'
                "_crapsh_context_precmd\n"
                "PROMPT=''\n"
                "_crapsh_context_precmd\n"
                'print -P -- "$PROMPT"\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rendered = re.sub(r"\x1b\[[0-9;]*m", "", proc.stdout)
        self.assertRegex(
            rendered,
            r"jeff@host /tmp +ctx=256/32768\n% ",
        )
        self.assertNotRegex(rendered, r"(?m)^ +ctx=256/32768$")

    def test_zsh_captures_combined_output(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            code = (
                f'source "{zsh_file}"\n'
                f'export CRAPSH_STATE_DIR="{tmp}"\n'
                '_crapsh_preexec "printf test"\n'
                'printf "stdout line\\n"\n'
                'printf "stderr line\\n" >&2\n'
                'sleep 0.1\n'
                '_crapsh_precmd\n'
                'printf "PREVIOUS=%s\\n" "$_CRAPSH_PREVIOUS_CMD"\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("PREVIOUS=printf test", proc.stdout)

    def test_zsh_preexec_sets_last_cmd_when_tty(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            code = (
                f'source "{zsh_file}"\n'
                f'export CRAPSH_STATE_DIR="{tmp}"\n'
                '_crapsh_preexec "false"\n'
                'printf "LAST_CMD=%s\\n" "$_CRAPSH_LAST_CMD"\n'
            )
            master, slave = pty.openpty()
            proc = subprocess.Popen(
                ["zsh", "-f", "-c", code],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                start_new_session=True,
            )
            os.close(slave)
            output = os.read(master, 2048).decode("utf-8", errors="replace")
            os.close(master)
            proc.wait(timeout=5)
        self.assertIn("LAST_CMD=false", output)

    def test_blank_preexec_does_not_trigger_or_clear_context(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            marker = pathlib.Path(tmp) / "inference-called"
            fake_python = pathlib.Path(tmp) / "python3"
            fake_python.write_text(
                f'#!/usr/bin/python3\n'
                f'open("{marker}", "w").write("called")\n',
                encoding="utf-8",
            )
            fake_python.chmod(0o700)
            code = (
                f'export PATH="{tmp}:$PATH"\n'
                f'source "{zsh_file}"\n'
                f'export CRAPSH_STATE_DIR="{tmp}"\n'
                'export CRAPSH_PLAN_AFTER_COMMAND=1\n'
                'export CRAPSH_SF_AFTER_COMMAND=1\n'
                '_CRAPSH_LAST_CMD="git status"\n'
                '_crapsh_preexec "   "\n'
                'printf "LAST=%s\\nOUTPUT=%s\\n" '
                '"$_CRAPSH_LAST_CMD" "$_CRAPSH_OUTPUT_FILE"\n'
                '_crapsh_precmd\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("LAST=git status", proc.stdout)
        self.assertIn("OUTPUT=", proc.stdout)
        self.assertFalse(marker.exists())

    def test_blank_interactive_prompt_does_not_call_inference(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            zdotdir = pathlib.Path(tmp)
            marker = zdotdir / "inference-called"
            (zdotdir / ".zshrc").write_text(
                (
                    "export CRAPSH_PLAN_AFTER_COMMAND=1\n"
                    "export CRAPSH_SF_AFTER_COMMAND=1\n"
                    "export CRAPSH_CONTEXT_GAUGE=0\n"
                    f"source \"{zsh_file}\"\n"
                    f"python3() {{ printf called > \"{marker}\"; }}\n"
                ),
                encoding="utf-8",
            )
            environment = os.environ.copy()
            environment["ZDOTDIR"] = str(zdotdir)
            proc = subprocess.run(
                [
                    "script",
                    "-qfec",
                    f'ZDOTDIR="{zdotdir}" zsh -i',
                    "/dev/null",
                ],
                input="\n\x04",
                text=True,
                capture_output=True,
                timeout=10,
                env=environment,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse(marker.exists())


class TestCrapshIntegration(unittest.TestCase):
    def test_live_change_review_smoke(self) -> None:
        """Exercise a staged synthetic diff through the live Lemur endpoint."""
        live_url = os.environ.get(
            "CRAPSH_URL",
            "http://127.0.0.1:8080",
        ).rstrip("/")
        live_model = os.environ.get(
            "CRAPSH_MODEL",
            "qwen4-swift-iq4-xs",
        ).strip()
        live_review_model = os.environ.get(
            "CRAPSH_REVIEW_MODEL",
            "",
        ).strip()
        live_environment = {
            "CRAPSH_URL": live_url,
            "CRAPSH_MODEL": live_model,
            "CRAPSH_TIMEOUT": os.environ.get(
                "CRAPSH_TIMEOUT",
                "300",
            ),
            "CRAPSH_API_MODE": "openai",
            "CRAPSH_MEMORY": "0",
        }
        if live_review_model:
            live_environment["CRAPSH_REVIEW_MODEL"] = live_review_model
        parsed_url = urllib.parse.urlparse(live_url)
        if parsed_url.hostname not in {"127.0.0.1", "localhost", "::1"}:
            self.skipTest("Live review endpoint is not local")

        with mock.patch.dict(
            os.environ,
            live_environment,
            clear=True,
        ):
            try:
                node = crapsh.load_config()
            except (TypeError, ValueError) as error:
                self.skipTest(f"Lemur configuration unavailable: {error}")

            try:
                with urllib.request.urlopen(
                    f"{node.url}/health",
                    timeout=5,
                ) as response:
                    health = json.loads(response.read().decode("utf-8"))
            except (
                urllib.error.URLError,
                TimeoutError,
                json.JSONDecodeError,
                OSError,
            ) as error:
                self.skipTest(f"Lemur is unavailable: {error}")
            if (
                not isinstance(health, dict)
                or health.get("status") != "ok"
            ):
                self.skipTest("Lemur health is unavailable")

            git = shutil.which("git")
            if git is None:
                self.skipTest("Git is unavailable")

            with tempfile.TemporaryDirectory() as tmp:
                repo = pathlib.Path(tmp)
                setup_commands = [
                    [git, "-C", str(repo), "init", "-q"],
                    [
                        git,
                        "-C",
                        str(repo),
                        "config",
                        "user.email",
                        "crapsh-smoke@example.invalid",
                    ],
                    [
                        git,
                        "-C",
                        str(repo),
                        "config",
                        "user.name",
                        "Crapsh Smoke",
                    ],
                ]
                for command in setup_commands:
                    subprocess.run(
                        command,
                        capture_output=True,
                        text=True,
                        check=True,
                        timeout=30,
                    )

                source = repo / "a.py"
                source.write_text("x = 1\n", encoding="utf-8")
                subprocess.run(
                    [git, "-C", str(repo), "add", "--", "a.py"],
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=30,
                )
                subprocess.run(
                    [git, "-C", str(repo), "commit", "-q", "-m",
                     "Add smoke fixture"],
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=30,
                )
                source.write_text("x = 2\nprint(x)\n", encoding="utf-8")
                subprocess.run(
                    [git, "-C", str(repo), "add", "--", "a.py"],
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=30,
                )

                args = argparse.Namespace(
                    cwd=str(repo),
                    request="review this synthetic staged Python diff",
                    stdin_file=None,
                    named_files=[],
                    named_files_extra=[],
                    staged=True,
                    working=False,
                    from_commit="",
                    menu=False,
                )
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = crapsh.cmd_change_review(node, args)

        self.assertEqual(rc, 0, buf.getvalue())
        output = buf.getvalue()
        lines = output.splitlines()
        self.assertEqual(len(lines), 1, output)
        data = json.loads(lines[0])
        self.assertIsInstance(data.get("summary"), str)
        self.assertIsInstance(data.get("findings"), list)
        self.assertNotIn("actions", data)

    def test_zsh_plugin_syntax(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        proc = subprocess.run(
            ["zsh", "-n", str(zsh_file)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_cli_help_lists_only_local_features(self) -> None:
        repo_root = pathlib.Path(__file__).resolve().parent
        proc = subprocess.run(
            ["python3", "crapsh.py", "--help"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("context", proc.stdout)
        self.assertNotIn("tier", proc.stdout.lower())


if __name__ == "__main__":
    unittest.main()
