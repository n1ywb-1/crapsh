#!/usr/bin/env python3
"""Unit and mock-cluster integration tests for crapsh."""

from __future__ import annotations

import argparse
import http.server
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from unittest import mock

import crapsh
import start_crapsh


class MockOllamaHandler(http.server.BaseHTTPRequestHandler):
    """Deterministic fake Ollama /api/generate endpoint."""

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        if self.path == "/v1/chat/completions":
            payload = json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "content": "git status",
                            }
                        }
                    ]
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        prompt = body.get("prompt", "")
        fmt = body.get("format", "")

        if fmt == "json" and "Failed command:" in prompt:
            reply = json.dumps({"cmd": "git status", "reason": "typo in subcommand"})
        elif fmt == "json" and "last_cmd:" in prompt:
            reply = json.dumps({"actions": [{"label": "Run tests", "cmd": "pytest -q"}]})
        elif "Complete the partial" in body.get("system", ""):
            reply = "git status -sb"
        else:
            reply = "PASS: 0 errors"

        payload = json.dumps({"response": reply}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        return


class MockOpenAIHandler(http.server.BaseHTTPRequestHandler):
    """Deterministic fake OpenAI-compatible /v1/chat/completions server."""

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        json.loads(self.rfile.read(length).decode("utf-8"))
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        payload = json.dumps(
            {
                "choices": [
                    {
                        "message": {
                            "content": "git status",
                        }
                    }
                ]
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        return


def start_mock_server() -> tuple[http.server.ThreadingHTTPServer, str]:
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockOllamaHandler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, f"http://127.0.0.1:{port}"


class TestCrapshUnit(unittest.TestCase):
    def test_user_zshrc_loads_crapsh_plugin(self) -> None:
        zshrc = pathlib.Path.home() / ".zshrc"
        text = zshrc.read_text(encoding="utf-8")
        self.assertIn("source /home/jeff/crapsh/crapsh.zsh", text)

    def test_launcher_defaults_use_local_servers(self) -> None:
        env = start_crapsh.build_environment({})
        self.assertEqual(
            env["CRAPSH_T1_URL"],
            "http://127.0.0.1:8080",
        )
        self.assertEqual(
            env["CRAPSH_T1_MODEL"],
            "qwen4-swift-iq4-xs",
        )
        self.assertEqual(
            env["CRAPSH_T2_URL"],
            "http://192.168.2.102:8080",
        )
        self.assertEqual(env["CRAPSH_T1_API"], "openai")
        self.assertEqual(env["CRAPSH_T2_API"], "openai")
        self.assertNotIn("CRAPSH_T3A_URL", env)
        self.assertNotIn("CRAPSH_T3B_URL", env)

    def test_launcher_dry_run_has_no_shell_side_effect(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = start_crapsh.main(["--dry-run"])
        self.assertEqual(rc, 0)
        self.assertIn("CRAPSH_T1_URL=", buf.getvalue())
        self.assertIn("source /home/jeff/crapsh/crapsh.zsh", buf.getvalue())

    def test_openai_chat_compatible_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server, url = start_mock_server()
            try:
                node = crapsh.Node(
                    name="lemur",
                    url=url,
                    model="qwen4-swift-iq4-xs",
                    timeout=5.0,
                    api_mode="openai",
                )
                result = crapsh.call_ollama(
                    node,
                    "Complete: git st",
                    "Return ONLY the command.",
                )
            finally:
                server.shutdown()
                server.server_close()
        self.assertEqual(result, "git status")

    def test_auto_api_falls_back_to_openai(self) -> None:
        srv = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0),
            MockOpenAIHandler,
        )
        port = srv.server_address[1]
        url = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            node = crapsh.Node(
                name="lemur",
                url=url,
                model="qwen4-swift-iq4-xs",
                timeout=5.0,
                api_mode="auto",
            )
            result = crapsh.call_ollama(
                node,
                "Complete: git st",
                "Return ONLY the command.",
            )
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(result, "git status")

    def test_is_destructive(self) -> None:
        destructive_commands = (
            "rm -rf /tmp/foo",
            "rm -fr /tmp/foo",
            "git reset --hard HEAD~1",
            "git clean -fd",
            "git clean -fdx",
            "find /tmp -delete",
            "find /tmp -depth -delete",
            "chmod -R 600 /tmp/foo",
            "dd if=/dev/zero of=/dev/sda",
            "mkfs.ext4 /dev/sda1",
            "DROP TABLE users;",
        )
        for command in destructive_commands:
            with self.subTest(command=command):
                self.assertTrue(crapsh.is_destructive(command))

        safe_commands = (
            "ls -la",
            "git status",
            "find /tmp -maxdepth 1 -type f",
            "rm foo.txt",
        )
        for command in safe_commands:
            with self.subTest(command=command):
                self.assertFalse(crapsh.is_destructive(command))

    def test_chunk_lines(self) -> None:
        lines = [f"line {i}" for i in range(170)]
        chunks = crapsh.chunk_lines(lines, chunk_size=80)
        self.assertEqual(len(chunks), 3)

    def test_parse_json_object_strips_fences(self) -> None:
        raw = '```json\n{"cmd": "ls", "reason": "ok"}\n```'
        self.assertEqual(crapsh.parse_json_object(raw)["cmd"], "ls")

    def test_round_robin_advances(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(crapsh, "STATE_DIR", pathlib.Path(tmp)):
                with mock.patch.object(crapsh, "RR_FILE", pathlib.Path(tmp) / "rr_index"):
                    self.assertEqual(crapsh.pick_tier3_index(2), 0)
                    self.assertEqual(crapsh.pick_tier3_index(2), 1)
                    self.assertEqual(crapsh.pick_tier3_index(2), 0)

    def test_agent_complete_failure_is_json(self) -> None:
        cfg = crapsh.load_config()
        args = argparse.Namespace(cwd="/tmp", buffer="git st")
        with mock.patch.dict(os.environ, {"AI_SH_MODE": "agent"}):
            with mock.patch.object(
                crapsh,
                "generate_with_fallback",
                side_effect=RuntimeError("all nodes failed"),
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = crapsh.cmd_complete(cfg, args)
        data = json.loads(buf.getvalue())
        self.assertEqual(rc, 1)
        self.assertEqual(data["cmd"], "git st")
        self.assertEqual(data["node"], "none")
        self.assertIn("all nodes failed", data["reason"])

    def test_agent_plan_failure_is_json(self) -> None:
        cfg = crapsh.load_config()
        args = argparse.Namespace(
            cwd="/tmp",
            last_cmd="make",
            exit_code=2,
            git_status="",
        )
        with mock.patch.dict(os.environ, {"AI_SH_MODE": "agent"}):
            with mock.patch.object(
                crapsh,
                "generate_with_fallback",
                side_effect=RuntimeError("all nodes failed"),
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = crapsh.cmd_plan(cfg, args)
        data = json.loads(buf.getvalue())
        self.assertEqual(rc, 1)
        self.assertEqual(data["node"], "none")
        self.assertEqual(data["actions"], [])
        self.assertIn("all nodes failed", data["reason"])

    def test_malformed_plan_actions_are_filtered(self) -> None:
        cfg = crapsh.load_config()
        args = argparse.Namespace(
            cwd="/tmp",
            last_cmd="make",
            exit_code=2,
            git_status="",
        )
        response = json.dumps(
            {
                "actions": [
                    "bad action",
                    {"label": "Missing command", "cmd": ""},
                    {"label": "Run tests", "cmd": "pytest -q"},
                ]
            }
        )
        with mock.patch.object(
            crapsh,
            "generate_with_fallback",
            return_value=(response, "lemur"),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = crapsh.cmd_plan(cfg, args)
        data = json.loads(buf.getvalue())
        self.assertEqual(rc, 0)
        self.assertEqual(
            data["actions"],
            [{"label": "Run tests", "cmd": "pytest -q"}],
        )

    def test_plan_prompt_includes_history_and_output_tail(self) -> None:
        cfg = crapsh.load_config()
        args = argparse.Namespace(
            cwd="/tmp",
            last_cmd="make",
            exit_code=2,
            git_status="M file.py",
            history="git status\nmake",
            output_tail="compile error\nline 42",
        )
        captured: dict[str, str] = {}

        def fake_generate(
            unused_cfg: crapsh.ClusterConfig,
            unused_tier: int,
            prompt: str,
            unused_system: str,
            json_mode: bool = False,
        ) -> tuple[str, str]:
            del unused_cfg, unused_tier, unused_system, json_mode
            captured["prompt"] = prompt
            return (
                json.dumps(
                    {
                        "actions": [
                            {"label": "Run tests", "cmd": "pytest -q"},
                        ]
                    }
                ),
                "lemur",
            )

        with mock.patch.object(
            crapsh,
            "generate_with_fallback",
            side_effect=fake_generate,
        ):
            rc = crapsh.cmd_plan(cfg, args)

        self.assertEqual(rc, 0)
        self.assertIn("history:\ngit status\nmake", captured["prompt"])
        self.assertIn(
            "last_output_tail:\ncompile error\nline 42",
            captured["prompt"],
        )
        self.assertIn("exit_code: 2", captured["prompt"])

    def test_tui_forces_menu_when_stdin_is_not_tty(self) -> None:
        cfg = crapsh.load_config()
        args = argparse.Namespace(
            cwd="/tmp",
            last_cmd="make",
            exit_code=2,
            git_status="",
            force_tui=True,
        )
        fake_stdin = mock.Mock()
        fake_stdin.isatty.return_value = False
        response = json.dumps(
            {
                "actions": [
                    {"label": "Run tests", "cmd": "pytest -q"},
                ]
            }
        )
        fzf_result = subprocess.CompletedProcess(
            args=["fzf"],
            returncode=0,
            stdout="Run tests :: pytest -q",
        )
        with mock.patch.dict(os.environ, {"AI_SH_MODE": "interactive"}):
            with mock.patch.object(sys, "stdin", fake_stdin):
                with mock.patch.object(
                    shutil,
                    "which",
                    return_value="/usr/bin/fzf",
                ):
                    with mock.patch.object(
                        subprocess,
                        "run",
                        return_value=fzf_result,
                    ):
                        with mock.patch.object(
                            crapsh,
                            "generate_with_fallback",
                            return_value=(response, "lemur"),
                        ):
                            buf = io.StringIO()
                            with redirect_stdout(buf):
                                rc = crapsh.cmd_tui(cfg, args)
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), "pytest -q")

    def test_interactive_complete_failure_keeps_partial(self) -> None:
        cfg = crapsh.load_config()
        args = argparse.Namespace(cwd="/tmp", buffer="git st")
        with mock.patch.dict(os.environ, {"AI_SH_MODE": "interactive"}):
            with mock.patch.object(
                crapsh,
                "generate_with_fallback",
                side_effect=RuntimeError("all nodes failed"),
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = crapsh.cmd_complete(cfg, args)
        self.assertEqual(rc, 1)
        self.assertEqual(buf.getvalue().strip(), "git st")

    def test_summarize_without_tier3_does_not_crash(self) -> None:
        cfg = crapsh.ClusterConfig(
            tier1=(crapsh.Node("lemur", "http://127.0.0.1:1", "unused", 1.0),),
            tier2=(crapsh.Node("ollama2", "http://127.0.0.1:1", "unused", 1.0),),
            tier3=(),
        )
        with tempfile.TemporaryDirectory() as tmp:
            log = pathlib.Path(tmp) / "build.log"
            log.write_text("line\n" * 101, encoding="utf-8")
            args = argparse.Namespace(log_file=str(log), threshold=100)
            with mock.patch.object(crapsh, "STATE_DIR", pathlib.Path(tmp)):
                with mock.patch.object(
                    crapsh,
                    "LAST_DIGEST",
                    pathlib.Path(tmp) / "last.digest",
                ):
                    rc = crapsh.cmd_summarize(cfg, args)
        self.assertEqual(rc, 1)

    def test_zsh_captures_combined_last_output(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        if not zsh_file.exists():
            self.skipTest("crapsh.zsh has not been created")

        with tempfile.TemporaryDirectory() as tmp:
            code = (
                f'source "{zsh_file}"\n'
                f'export CRAPSH_STATE_DIR="{tmp}"\n'
                '_crapsh_preexec "printf test"\n'
                'printf "stdout line\\n"\n'
                'printf "stderr line\\n" >&2\n'
                'sleep 0.1\n'
                '_crapsh_precmd\n'
                'if [[ -n "$_CRAPSH_OUTPUT_FILE" && -f "$_CRAPSH_OUTPUT_FILE" ]]; then\n'
                '  cat -- "$_CRAPSH_OUTPUT_FILE"\n'
                'fi\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("stdout line", proc.stdout)
        self.assertIn("stderr line", proc.stdout)

    def test_zsh_stderr_restoration_creates_no_fd_files(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        if not zsh_file.exists():
            self.skipTest("crapsh.zsh has not been created")

        with tempfile.TemporaryDirectory() as tmp:
            code = (
                f'cd -- "{tmp}"\n'
                f'source "{zsh_file}"\n'
                f'CRAPSH_STATE_DIR="{tmp}"\n'
                '_crapsh_preexec "git status"\n'
                '_crapsh_precmd\n'
            )
            proc = subprocess.run(
                ["zsh", "-f", "-c", code],
                capture_output=True,
                text=True,
            )
            artifacts = [
                path.name
                for path in pathlib.Path(tmp).iterdir()
                if path.name[-1:] == "-"
            ]
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(artifacts, [])

    def test_fresh_zsh_registers_crapsh_key_chords(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        code = (
            f'source "/home/jeff/.zshrc"\n'
            f'source "{zsh_file}"\n'
            'print -r -- "$_CRAPSH_LOADED"\n'
            'bindkey "^G"\n'
            'bindkey "^Xg"\n'
            'bindkey "^Xc"\n'
            'bindkey "^[[Z"\n'
        )
        proc = subprocess.run(
            ["zsh", "-f", "-c", code],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(proc.stdout.startswith("1\n"))
        self.assertIn("_crapsh_tui_widget", proc.stdout)
        self.assertIn("_crapsh_complete_widget", proc.stdout)

    def test_zsh_shift_tab_completion_binding(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        if not zsh_file.exists():
            self.skipTest("crapsh.zsh has not been created")

        source_text = zsh_file.read_text(encoding="utf-8")
        self.assertIn('zle -R "crapsh: completing..."', source_text)
        self.assertIn('bindkey -M main', source_text)
        self.assertIn("bindkey '^[[Z'", source_text)
        proc = subprocess.run(
            [
                "zsh",
                "-f",
                "-c",
                f'source "{zsh_file}"; bindkey "^[[Z"',
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("_crapsh_complete_widget", proc.stdout)

    def test_zsh_denylist_includes_privileged_commands(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        if not zsh_file.exists():
            self.skipTest("crapsh.zsh has not been created")

        denied = (
            "sudo ls",
            "doas ls",
            "su root",
            "mount /dev/sda1 /mnt",
            "apt-get update",
            "systemctl restart ssh",
            "docker ps",
            "kubectl get pods",
            "ssh host.example",
            "python3 script.py",
        )
        allowed = ("git status", "make -j8", "ls -la")

        for command in denied:
            proc = subprocess.run(
                [
                    "zsh",
                    "-f",
                    "-c",
                    f'source "{zsh_file}"; _crapsh_should_capture "{command}"',
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 1, command)
        for command in allowed:
            proc = subprocess.run(
                [
                    "zsh",
                    "-f",
                    "-c",
                    f'source "{zsh_file}"; _crapsh_should_capture "{command}"',
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, command)


class TestCrapshIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.srv, self.url = start_mock_server()
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_env = dict(os.environ)
        os.environ["CRAPSH_STATE_DIR"] = self.tmp.name
        os.environ["CRAPSH_T1_URL"] = self.url
        os.environ["CRAPSH_T2_URL"] = self.url
        crapsh.STATE_DIR = pathlib.Path(self.tmp.name)
        crapsh.RR_FILE = crapsh.STATE_DIR / "rr_index"
        crapsh.LAST_DIGEST = crapsh.STATE_DIR / "last.digest"

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()
        os.environ.clear()
        os.environ.update(self.orig_env)

    def test_fix_command(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = crapsh.main(["fix", "--cmd", "git stauts", "--exit-code", "1"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["cmd"], "git status")
        self.assertFalse(data["destructive"])

    def test_complete_command(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = crapsh.main(["complete", "--cwd", "/tmp", "--buffer", "git st"])
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), "git status -sb")

    def test_summarize_map_reduce(self) -> None:
        log = pathlib.Path(self.tmp.name) / "build.log"
        log.write_text(
            "\n".join(f"compiling file_{i}.c" for i in range(150)),
            encoding="utf-8",
        )
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = crapsh.main(
                [
                    "summarize",
                    "--log-file",
                    str(log),
                    "--threshold",
                    "100",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertIn("crapsh firewall", buf.getvalue())
        self.assertIn("PASS: 0 errors", buf.getvalue())

    def test_plan_command(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = crapsh.main(
                [
                    "plan",
                    "--cwd",
                    "/tmp",
                    "--last-cmd",
                    "make",
                    "--exit-code",
                    "0",
                ]
            )
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["actions"][0]["cmd"], "pytest -q")

    def test_zsh_plugin_syntax(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        if zsh_file.exists():
            proc = subprocess.run(
                ["zsh", "-n", str(zsh_file)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
