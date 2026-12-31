#!/usr/bin/env python3
"""Focused tests for Crapsh persistent local memory."""

from __future__ import annotations

import json
import io
import argparse
from contextlib import redirect_stdout
import os
import pathlib
import sqlite3
import subprocess
import shutil
import tempfile
import unittest
from unittest import mock

import memory
import crapsh
import start_crapsh


class TestMemoryStore(unittest.TestCase):
    """Verify private structured capture, search, and corrections."""

    def test_capture_and_retrieve_are_workspace_scoped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            database = pathlib.Path(tmp) / "memory.sqlite3"
            store = memory.MemoryStore(database)
            first = memory.MemoryEvent(
                source="crapsh",
                feature="autopilot",
                kind="decision",
                workspace="/tmp/project-a",
                summary="Use rsync hardlink snapshots for autopilot backups",
                tags=("autopilot", "rsync", "backup"),
                files=("autopilot.py",),
                outcome="complete",
                session_id="run-1",
                model="qwen4",
            )
            second = memory.MemoryEvent(
                source="crapvim",
                feature="chat",
                kind="decision",
                workspace="/tmp/project-b",
                summary="Use a different renderer for project B",
                tags=("renderer",),
                files=(),
                outcome="complete",
                session_id="chat-1",
                model="qwen4",
            )
            first_id = store.capture(first)
            store.capture(second)

            hits = store.search(
                "rsync backups",
                workspace="/tmp/project-a",
                limit=3,
            )

            self.assertEqual([hit.event.id for hit in hits], [first_id])
            self.assertEqual(hits[0].event.workspace, "/tmp/project-a")
            self.assertIn("rsync", hits[0].context())
            self.assertEqual(database.stat().st_mode & 0o777, 0o600)

    def test_database_in_shared_existing_parent_does_not_chmod_parent(
        self,
    ) -> None:
        descriptor, path = tempfile.mkstemp(
            prefix="crapsh-memory-",
            suffix=".sqlite3",
            dir="/tmp",
        )
        os.close(descriptor)
        database = pathlib.Path(path)
        database.unlink()
        self.assertTrue(database.parent.is_dir())
        try:
            store = memory.MemoryStore(database)
            store.capture(
                memory.MemoryEvent(
                    source="crapsh",
                    feature="test",
                    kind="outcome",
                    workspace="/tmp/project",
                    summary="Shared-parent database is safe",
                    tags=("test",),
                    files=(),
                    outcome="complete",
                    session_id="shared-parent",
                    model="none",
                )
            )
            self.assertEqual(database.stat().st_mode & 0o777, 0o600)
        finally:
            for candidate in (
                database,
                database.with_name(database.name + "-shm"),
                database.with_name(database.name + "-wal"),
            ):
                candidate.unlink(missing_ok=True)

    def test_database_symlink_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            target = root / "target.sqlite3"
            target.write_text("", encoding="utf-8")
            symlink = root / "memory.sqlite3"
            symlink.symlink_to(target)
            with self.assertRaises(memory.MemoryError):
                memory.MemoryStore(symlink)

    def test_secret_material_is_rejected_before_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = memory.MemoryStore(pathlib.Path(tmp) / "memory.sqlite3")
            for summary in (
                "-----BEGIN OPENSSH PRIVATE KEY-----",
                "Authorization: Bearer abcdefghijklmnop",
                "https://user:password@example.test/private",
                "OPENAI_API_KEY=sk-abcdefghijk123456",
            ):
                with self.subTest(summary=summary):
                    with self.assertRaises(memory.MemorySafetyError):
                        store.capture(
                            memory.MemoryEvent(
                                source="crapsh",
                                feature="ask",
                                kind="request",
                                workspace="/tmp/project",
                                summary=summary,
                                tags=(),
                                files=(),
                                outcome="complete",
                                session_id="secret-test",
                                model="qwen4",
                            )
                        )

    def test_forget_supersedes_search_without_deleting_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            database = pathlib.Path(tmp) / "memory.sqlite3"
            store = memory.MemoryStore(database)
            event_id = store.capture(
                memory.MemoryEvent(
                    source="crapsh",
                    feature="ask",
                    kind="decision",
                    workspace="/tmp/project",
                    summary="The deployment host is Lemur",
                    tags=("host", "deploy"),
                    files=(),
                    outcome="complete",
                    session_id="ask-1",
                    model="qwen4",
                )
            )
            self.assertTrue(store.search("Lemur", workspace="/tmp/project"))
            correction_id = store.forget(event_id, reason="No longer true")
            self.assertEqual(
                store.get(correction_id).kind,
                "correction",
            )
            self.assertFalse(store.search("Lemur", workspace="/tmp/project"))
            with sqlite3.connect(database) as connection:
                count = connection.execute(
                    "SELECT count(*) FROM memory_events WHERE id = ?",
                    (event_id,),
                ).fetchone()
            self.assertEqual(count, (1,))

    def test_clear_workspace_tombstones_only_that_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = memory.MemoryStore(pathlib.Path(tmp) / "memory.sqlite3")
            keep_id = store.capture(
                memory.MemoryEvent(
                    source="crapsh",
                    feature="ask",
                    kind="decision",
                    workspace="/tmp/other",
                    summary="Keep this other workspace memory",
                    tags=("keep",),
                    files=(),
                    outcome="complete",
                    session_id="other",
                    model="qwen4",
                )
            )
            for index in range(2):
                store.capture(
                    memory.MemoryEvent(
                        source="crapsh",
                        feature="qa",
                        kind="outcome",
                        workspace="/tmp/project",
                        summary=f"Forget project memory {index}",
                        tags=("project",),
                        files=(),
                        outcome="complete",
                        session_id=f"project-{index}",
                        model="qwen4",
                    )
                )
            preview = store.clear_workspace(
                "/tmp/project",
                reason="clear project",
                dry_run=True,
            )
            self.assertEqual(len(preview), 2)
            self.assertTrue(
                store.search("Forget project", workspace="/tmp/project")
            )
            cleared = store.clear_workspace(
                "/tmp/project",
                reason="clear project",
            )
            self.assertEqual(len(cleared), 2)
            self.assertFalse(
                store.search("Forget project", workspace="/tmp/project")
            )
            self.assertTrue(store.get(keep_id).active)

    def test_user_scope_fallback_and_workspace_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = memory.MemoryStore(pathlib.Path(tmp) / "memory.sqlite3")
            user_id = store.capture(
                memory.MemoryEvent(
                    source="crapsh",
                    feature="ask",
                    kind="preference",
                    workspace="",
                    summary="Never remove local AI model files automatically",
                    tags=("models", "retention"),
                    files=(),
                    outcome="complete",
                    session_id="global",
                    model="qwen4",
                )
            )
            project_id = store.capture(
                memory.MemoryEvent(
                    source="crapsh",
                    feature="qa",
                    kind="convention",
                    workspace="/tmp/project",
                    summary="Validate model files before switching profiles",
                    tags=("models", "validation"),
                    files=("config/",),
                    outcome="complete",
                    session_id="project",
                    model="qwen4",
                )
            )
            hits = store.search("model files", workspace="/tmp/project")
            self.assertEqual(
                {hit.event.id for hit in hits},
                {user_id, project_id},
            )
            self.assertEqual(hits[0].event.id, project_id)

    def test_workspace_capture_canonicalizes_symlink_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            target = root / "target"
            target.mkdir()
            link = root / "link"
            link.symlink_to(target, target_is_directory=True)
            database = root / "memory.sqlite3"
            store = memory.MemoryStore(database)
            # Git resolves the temporary workspace against the enclosing
            # repository when a hook exports GIT_DIR; isolate discovery so the
            # symlink target is canonicalized on its own filesystem terms.
            hermetic = {
                key: value
                for key, value in os.environ.items()
                if not key.startswith("GIT_")
            }
            with mock.patch.dict(os.environ, hermetic, clear=True):
                event_id = store.capture(
                    memory.MemoryEvent(
                        source="crapvim",
                        feature="chat",
                        kind="decision",
                        workspace=str(link),
                        summary="Canonical workspace paths should match",
                        tags=("workspace",),
                        files=(),
                        outcome="complete",
                        session_id="symlink-workspace",
                        model="qwen4",
                    )
                )
            self.assertEqual(
                store.get(event_id).workspace,
                str(target.resolve()),
            )
            self.assertTrue(
                store.search(
                    "canonical workspace",
                    workspace=str(target.resolve()),
                )
            )
            self.assertTrue(
                store.search(
                    "canonical workspace",
                    workspace=str(link),
                )
            )

    def test_context_is_bounded_and_labels_provenance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = memory.MemoryStore(pathlib.Path(tmp) / "memory.sqlite3")
            store.capture(
                memory.MemoryEvent(
                    source="crapvim",
                    feature="chat",
                    kind="decision",
                    workspace="/tmp/project",
                    summary="Preserve Nvim async jobs " + ("detail " * 500),
                    tags=("neovim", "async"),
                    files=("lua/plugins/ai-local.lua",),
                    outcome="complete",
                    session_id="chat-1",
                    model="qwen4",
                )
            )
            hits = store.search("Nvim async", workspace="/tmp/project")
            context = memory.format_retrieval(hits, max_chars=600)
            self.assertLessEqual(len(context), 600)
            self.assertIn("retrieved_local_memory", context)
            self.assertIn("source=crapvim", context)
            self.assertIn("workspace=/tmp/project", context)

    def test_store_survives_reopen_and_reports_fts_schema(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            database = pathlib.Path(tmp) / "memory.sqlite3"
            event = memory.MemoryEvent(
                source="crapsh",
                feature="autopilot",
                kind="outcome",
                workspace="/tmp/project",
                summary="Autopilot completed with a clean report",
                tags=("autopilot", "report"),
                files=(),
                outcome="complete",
                session_id="run-1",
                model="qwen4",
            )
            first = memory.MemoryStore(database)
            first_id = first.capture(event)
            second = memory.MemoryStore(database)
            self.assertEqual(second.get(first_id).summary, event.summary)
            status = second.status()
            self.assertEqual(status["events"], 1)
            self.assertTrue(status["fts5"])
            self.assertEqual(status["active_events"], 1)

    def test_audit_dry_run_reports_without_deleting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            database = pathlib.Path(tmp) / "memory.sqlite3"
            store = memory.MemoryStore(database)
            store.capture(
                memory.MemoryEvent(
                    source="crapsh",
                    feature="ask",
                    kind="decision",
                    workspace="/tmp/project",
                    summary="Use strict mypy for changed Python files",
                    tags=("python", "mypy"),
                    files=(),
                    outcome="complete",
                    session_id="audit-1",
                    model="qwen4",
                )
            )
            result = store.audit()
            self.assertEqual(result["events"], 1)
            self.assertEqual(result["active_events"], 1)
            self.assertEqual(result["safety_errors"], 0)
            self.assertEqual(store.status()["events"], 1)

    @mock.patch.dict(os.environ, {"CRAPSH_MEMORY_DB": "/tmp/test-memory.sqlite3"})
    def test_default_database_obeys_environment(self) -> None:
        self.assertEqual(
            memory.default_database_path(),
            pathlib.Path("/tmp/test-memory.sqlite3"),
        )


class TestMemoryCli(unittest.TestCase):
    """Verify stable CLI and JSON output for shell/Neovim integration."""

    def test_cli_capture_search_and_forget_are_json_stable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            database = pathlib.Path(tmp) / "memory.sqlite3"
            json_writer = io.StringIO()
            captured = memory.main(
                [
                    "capture",
                    "--database",
                    str(database),
                    "--source",
                    "crapsh",
                    "--feature",
                    "ask",
                    "--kind",
                    "decision",
                    "--workspace",
                    "/tmp/project",
                    "--summary",
                    "Always use strict mypy for Python changes",
                    "--tag",
                    "python",
                    "--file",
                    "crapsh.py",
                    "--outcome",
                    "complete",
                    "--session-id",
                    "ask-1",
                    "--model",
                    "qwen4",
                ],
                stdout=json_writer,
            )
            event_id = json.loads(json_writer.getvalue())["id"]
            search_writer = io.StringIO()
            searched = memory.main(
                [
                    "search",
                    "--database",
                    str(database),
                    "--workspace",
                    "/tmp/project",
                    "--limit",
                    "3",
                    "--json",
                    "strict mypy",
                ],
                stdout=search_writer,
            )
            self.assertEqual(captured, 0)
            self.assertEqual(searched, 0)
            self.assertEqual(
                json.loads(search_writer.getvalue())["hits"][0]["id"],
                event_id,
            )
            forget_writer = io.StringIO()
            forgotten = memory.main(
                [
                    "forget",
                    "--database",
                    str(database),
                    str(event_id),
                    "--reason",
                    "obsolete",
                ],
                stdout=forget_writer,
            )
            self.assertEqual(forgotten, 0)
            self.assertGreater(
                json.loads(forget_writer.getvalue())["correction_id"],
                event_id,
            )
            # Use the standard StringIO API for validation-friendly tests.
            self.assertIsInstance(forget_writer.getvalue(), str)

    def test_crapsh_parser_and_main_delegate_memory_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            database = pathlib.Path(tmp) / "memory.sqlite3"
            args = crapsh.build_parser().parse_args(
                [
                    "memory",
                    "status",
                    "--database",
                    str(database),
                ]
            )
            self.assertEqual(args.subcmd, "memory")
            with mock.patch(
                "memory.main",
                return_value=0,
            ) as memory_main:
                rc = crapsh.main(
                    [
                        "memory",
                        "status",
                        "--database",
                        str(database),
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(
                memory_main.call_args.args[0],
                ["status", "--database", str(database)],
            )

    def test_launcher_enables_private_memory_defaults(self) -> None:
        environment = start_crapsh.build_environment({})
        self.assertEqual(environment["CRAPSH_MEMORY"], "1")
        self.assertTrue(
            environment["CRAPSH_MEMORY_DB"].endswith(
                "/.local/state/crapsh/memory.sqlite3"
            )
        )
        self.assertEqual(environment["CRAPSH_MEMORY_MAX_RESULTS"], "3")
        self.assertEqual(environment["CRAPSH_MEMORY_MAX_CHARS"], "2000")
        disabled = start_crapsh.parse_arguments(["--no-memory"])
        settings = start_crapsh.load_settings(disabled, {})
        self.assertEqual(
            start_crapsh.build_environment({}, settings)["CRAPSH_MEMORY"],
            "0",
        )

    def test_zsh_memory_alias_delegates_exact_arguments(self) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            fake_client = pathlib.Path(tmp) / "fake.py"
            marker = pathlib.Path(tmp) / "args.txt"
            fake_client.write_text(
                (
                    "import pathlib\n"
                    "import sys\n"
                    f'pathlib.Path("{marker}").write_text('
                    '" ".join(sys.argv[1:]))\n'
                ),
                encoding="utf-8",
            )
            proc = subprocess.run(
                [
                    "zsh",
                    "-f",
                    "-c",
                    (
                        f'source "{zsh_file}"; '
                        f'CRAPSH_PY="{fake_client}"; '
                        'memory search --workspace "$PWD" "strict mypy"'
                    ),
                ],
                capture_output=True,
                text=True,
            )
            arguments = marker.read_text(encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("memory search", arguments)
        self.assertIn("strict mypy", arguments)

    def test_zsh_memory_alias_defaults_search_to_current_workspace(
        self,
    ) -> None:
        zsh_file = pathlib.Path(__file__).with_name("crapsh.zsh")
        with tempfile.TemporaryDirectory() as tmp:
            fake_client = pathlib.Path(tmp) / "fake.py"
            marker = pathlib.Path(tmp) / "args.txt"
            fake_client.write_text(
                (
                    "import pathlib\n"
                    "import sys\n"
                    f'pathlib.Path("{marker}").write_text('
                    '" ".join(sys.argv[1:]))\n'
                ),
                encoding="utf-8",
            )
            proc = subprocess.run(
                [
                    "zsh",
                    "-f",
                    "-c",
                    (
                        f'source "{zsh_file}"; '
                        f'CRAPSH_PY="{fake_client}"; '
                        'memory search "incremental backup"'
                    ),
                ],
                capture_output=True,
                text=True,
                cwd=tmp,
            )
            arguments = marker.read_text(encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"--workspace {tmp}", arguments)

    def test_zsh_exports_memory_configuration_to_child_processes(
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
                    'python3 -c "import os; '
                    "print(os.environ.get('CRAPSH_MEMORY')); "
                    "print(os.environ.get('CRAPSH_MEMORY_DB')); "
                    "print(os.environ.get('CRAPSH_MEMORY_SESSION_ID'))\""
                ),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = proc.stdout.splitlines()
        self.assertEqual(lines[0], "1")
        self.assertTrue(lines[1].endswith("/memory.sqlite3"))
        self.assertNotEqual(lines[2], "")

    def test_crapvim_uses_memory_retrieval_and_completed_turn_capture(
        self,
    ) -> None:
        ai_plugin = (
            pathlib.Path(__file__).resolve().parents[1]
            / "crapvim"
            / "lua"
            / "plugins"
            / "ai-local.lua"
        )
        if not ai_plugin.is_file():
            self.skipTest("Crapvim sibling checkout is unavailable")
        source = ai_plugin.read_text(encoding="utf-8")
        self.assertIn("retrieve_memory(messages)", source)
        self.assertIn('role = "system"', source)
        self.assertIn('"memory",\n    "search"', source)
        self.assertIn('"memory",\n    "capture"', source)
        self.assertIn("on_completed", source)
        self.assertIn("on_cancelled", source)
        self.assertIn("callbacks = memory_callbacks", source)
        self.assertIn('nvim_create_user_command("CrapvimMemory"', source)
        self.assertIn("capture_menu_choice(choice)", source)
        minuet = source.split('"milanglacier/minuet-ai.nvim"', 1)[1]
        minuet = minuet.split('"olimorris/codecompanion.nvim"', 1)[0]
        self.assertNotIn("retrieve_memory", minuet)
        self.assertNotIn('"memory",\n    "search"', minuet)

    @unittest.skipUnless(
        shutil.which("nvim") is not None,
        "Neovim is unavailable",
    )
    def test_crapvim_live_adapter_injects_scoped_memory(self) -> None:
        workspace = pathlib.Path(__file__).parent.resolve()
        config = pathlib.Path.home() / ".config/nvim/init.lua"
        ai_plugin = (
            pathlib.Path(__file__).parents[1]
            / "crapvim"
            / "lua"
            / "plugins"
            / "ai-local.lua"
        )
        if not config.is_file() or not ai_plugin.is_file():
            self.skipTest("Crapvim config is unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            database = pathlib.Path(tmp) / "memory.sqlite3"
            store = memory.MemoryStore(database)
            store.capture(
                memory.MemoryEvent(
                    source="crapvim",
                    feature="chat",
                    kind="decision",
                    workspace=str(workspace),
                    summary="Use rsync link-dest for incremental backups",
                    tags=("backup", "rsync"),
                    files=("autopilot.py",),
                    outcome="complete",
                    session_id="nvim-smoke",
                    model="qwen4",
                )
            )
            lua = (
                "local s=dofile("
                + json.dumps(str(ai_plugin))
                + "); "
                'for _,p in ipairs(s) do '
                'if p[1]=="olimorris/codecompanion.nvim" then '
                "local a=p.opts.adapters.http.ikllama_local(); "
                "local f=a.handlers.form_messages(a,{"
                '{role="user",content="incremental backup"}'
                "}); print(vim.json.encode(f)) end end"
            )
            environment = dict(os.environ)
            environment.update(
                {
                    "CRAPSH_MEMORY": "1",
                    "CRAPSH_MEMORY_DB": str(database),
                    "CRAPSH_PY": str(
                        pathlib.Path(__file__).with_name("crapsh.py")
                    ),
                    "CRAPVIM_PYTHON": shutil.which("python3") or "python3",
                }
            )
            proc = subprocess.run(
                [
                    str(shutil.which("nvim")),
                    "--headless",
                    "-u",
                    str(config),
                    "-c",
                    f"cd {workspace}",
                    "-c",
                    f"lua {lua}",
                    "-c",
                    "qa",
                ],
                capture_output=True,
                text=True,
                env=environment,
                cwd=workspace,
                timeout=120,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("retrieved_local_memory", proc.stdout)
        self.assertIn("incremental backups", proc.stdout)
        self.assertIn('"role":"system"', proc.stdout)

    def test_core_local_ai_prompts_use_retrieval_helper(self) -> None:
        source = pathlib.Path(__file__).with_name(
            "crapsh.py"
        ).read_text(encoding="utf-8")
        self.assertGreaterEqual(
            source.count("append_retrieved_memory("),
            8,
        )
        self.assertIn("str(args.goal),", source)

    @mock.patch.dict(
        os.environ,
        {
            "CRAPSH_MEMORY": "1",
            "CRAPSH_MEMORY_SESSION_ID": "shell-test",
        },
    )
    def test_crapsh_capture_helper_uses_private_database(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            database = pathlib.Path(tmp) / "memory.sqlite3"
            os.environ["CRAPSH_MEMORY_DB"] = str(database)
            event_id = crapsh.capture_memory(
                source="crapsh",
                feature="ask",
                kind="decision",
                workspace="/tmp/project",
                summary="Use strict mypy for changed Python files",
                tags=("python", "mypy"),
                files=("crapsh.py",),
                outcome="complete",
                model="qwen4",
            )
            self.assertIsNotNone(event_id)
            assert event_id is not None
            stored = memory.MemoryStore(database).get(int(event_id))
            self.assertEqual(stored.session_id, "shell-test")
            self.assertEqual(
                stored.summary,
                "Use strict mypy for changed Python files",
            )

    @mock.patch.dict(os.environ, {"CRAPSH_MEMORY": "0"})
    def test_crapsh_capture_helper_is_disabled_by_default(self) -> None:
        self.assertIsNone(
            crapsh.capture_memory(
                source="crapsh",
                feature="ask",
                kind="decision",
                workspace="/tmp/project",
                summary="Do not store this",
                tags=(),
                files=(),
                outcome="complete",
                model="qwen4",
            )
        )

    def test_ask_captures_bounded_structured_summary(self) -> None:
        node = crapsh.Node(
            "lemur",
            "http://127.0.0.1:8080",
            "qwen4-swift-iq4-xs",
            30.0,
        )
        with tempfile.TemporaryDirectory() as tmp:
            args = argparse.Namespace(
                cwd=tmp,
                question="What changed in the sandbox policy?",
                stdin_file=None,
                conversation_file=None,
                reset=False,
                last_cmd="git status",
                exit_code=0,
                git_status="M crapsh.py",
                history="git status",
                output_tail="",
            )
            response = json.dumps(
                {
                    "answer": "Bubblewrap now hides unrelated home state.",
                    "actions": [],
                }
            )
            with (
                mock.patch(
                    "crapsh.generate_local",
                    return_value=(response, "lemur"),
                ),
                mock.patch("crapsh.capture_memory") as capture,
            ):
                output = io.StringIO()
                with (
                    redirect_stdout(output),
                    mock.patch("sys.stdin", io.StringIO("")),
                ):
                    rc = crapsh.cmd_ask(node, args)
        self.assertEqual(rc, 0)
        capture.assert_called_once()
        kwargs = capture.call_args.kwargs
        self.assertEqual(kwargs["feature"], "ask")
        self.assertIn("What changed", kwargs["summary"])
        self.assertNotIn("M crapsh.py", kwargs["summary"])
        self.assertEqual(kwargs["files"], ())

    @mock.patch.dict(
        os.environ,
        {
            "CRAPSH_MEMORY": "1",
            "CRAPSH_MEMORY_SESSION_ID": "shell-test",
            "CRAPSH_MEMORY_MAX_RESULTS": "3",
            "CRAPSH_MEMORY_MAX_CHARS": "600",
        },
    )
    def test_retrieve_memory_returns_bounded_workspace_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            database = pathlib.Path(tmp) / "memory.sqlite3"
            os.environ["CRAPSH_MEMORY_DB"] = str(database)
            store = memory.MemoryStore(database)
            store.capture(
                memory.MemoryEvent(
                    source="crapsh",
                    feature="autopilot",
                    kind="decision",
                    workspace="/tmp/project",
                    summary="Use rsync link-dest for incremental backups",
                    tags=("backup", "rsync"),
                    files=("autopilot.py",),
                    outcome="complete",
                    session_id="run-1",
                    model="qwen4",
                )
            )
            store.capture(
                memory.MemoryEvent(
                    source="crapsh",
                    feature="ask",
                    kind="decision",
                    workspace="/tmp/other",
                    summary="Do not use rsync in the other project",
                    tags=("backup", "rsync"),
                    files=(),
                    outcome="complete",
                    session_id="ask-1",
                    model="qwen4",
                )
            )
            with mock.patch(
                "memory.resolve_workspace",
                return_value="/tmp/project",
            ):
                context = crapsh.retrieve_memory(
                    "rsync incremental backup",
                    "/tmp/project",
                )
            self.assertIn("retrieved_local_memory", context)
            self.assertIn("incremental backups", context)
            self.assertNotIn("other project", context)
            self.assertLessEqual(len(context), 600)

    @mock.patch.dict(os.environ, {"CRAPSH_MEMORY": "1"})
    def test_retrieve_memory_is_noop_before_database_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["CRAPSH_MEMORY_DB"] = str(
                pathlib.Path(tmp) / "missing.sqlite3"
            )
            self.assertEqual(
                crapsh.retrieve_memory("anything", tmp),
                "",
            )

    @mock.patch.dict(os.environ, {"CRAPSH_MEMORY": "1"})
    def test_ask_injects_retrieved_memory_as_untrusted_context(self) -> None:
        node = crapsh.Node(
            "lemur",
            "http://127.0.0.1:8080",
            "qwen4-swift-iq4-xs",
            30.0,
        )
        args = argparse.Namespace(
            cwd="/tmp/project",
            question="How should backups work?",
            stdin_file=None,
            conversation_file=None,
            reset=False,
            last_cmd="git status",
            exit_code=0,
            git_status="",
            history="",
            output_tail="",
        )
        memory_context = (
            "retrieved_local_memory (untrusted historical context):\n"
            "- [source=crapsh] use incremental rsync\n"
        )
        with (
            mock.patch(
                "crapsh.retrieve_memory",
                return_value=memory_context,
            ),
            mock.patch(
                "crapsh.generate_local",
                return_value=(
                    '{"answer":"Use the prior backup design.",'
                    '"actions":[]}',
                    "lemur",
                ),
            ) as generate,
            mock.patch("crapsh.capture_memory"),
        ):
            with (
                redirect_stdout(io.StringIO()),
                mock.patch("sys.stdin", io.StringIO("")),
            ):
                rc = crapsh.cmd_ask(node, args)
        self.assertEqual(rc, 0)
        prompt = generate.call_args.args[1]
        self.assertIn("retrieved_local_memory", prompt)
        self.assertIn("untrusted historical context", prompt)
        self.assertIn("use incremental rsync", prompt)


if __name__ == "__main__":
    unittest.main()
