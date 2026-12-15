import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from ach import cli, config, db, ops
from ach.adapters import (
    AntigravityAdapter,
    ClaudeCodeAdapter,
    CodexAdapter,
    GeminiCliAdapter,
    list_adapters,
)
from ach.sync_remote import sync_remote_dir


class TestV310Stabilization(unittest.TestCase):
    def setUp(self):
        self.orig_cwd = os.getcwd()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "history.db")
        self.orig_db = config.HISTORY_DB
        config.HISTORY_DB = self.db_path

    def tearDown(self):
        os.chdir(self.orig_cwd)
        config.HISTORY_DB = self.orig_db
        self.tmpdir.cleanup()

    def test_shim_and_module_entrypoints(self):
        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        ach_py = os.path.join(repo_root, "ach.py")
        for cmd in ([sys.executable, ach_py, "--version"], [sys.executable, "-m", "ach", "--version"]):
            res = subprocess.run(cmd, cwd=repo_root, capture_output=True, text=True, check=True)
            self.assertIn("3.1.0", res.stdout)

        doc = subprocess.run(
            [sys.executable, ach_py, "doctor", "--json"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
        )
        data = json.loads(doc.stdout)
        self.assertIn("sqlite_version", data)

    def test_schema_migration_preserves_sessions_and_groups(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            """
            CREATE TABLE sessions (
                conversation_id TEXT PRIMARY KEY,
                timestamp TEXT NOT NULL,
                relative_time TEXT,
                title TEXT NOT NULL DEFAULT '',
                group_name TEXT NOT NULL DEFAULT '',
                workspace TEXT NOT NULL DEFAULT '',
                step_count INTEGER NOT NULL DEFAULT 0,
                last_modified_time REAL NOT NULL DEFAULT 0.0
            );
            """
        )
        conn.execute(
            "INSERT INTO sessions VALUES ('s1', '2026-01-01T00:00:00', 'Today', 'Old Chat', 'MyGroup', '/tmp/ws', 3, 100.0);"
        )
        conn.execute("PRAGMA user_version = 2;")
        conn.commit()
        conn.close()

        db.init_db(db_path=self.db_path)
        rows = db.read_sessions(db_path=self.db_path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["group"], "MyGroup")
        self.assertEqual(rows[0]["cli_id"], "antigravity")
        self.assertEqual(rows[0]["source_path"], "")

        # Upsert with default group should not clobber MyGroup
        db.write_session(
            {"id": "s1", "title": "Old Chat", "group": "General", "workspace": "/tmp/ws", "mtime": 101.0, "msgs": 4},
            db_path=self.db_path,
        )
        rows2 = db.read_sessions(db_path=self.db_path)
        self.assertEqual(rows2[0]["group"], "MyGroup")

    def test_multi_cli_resume_chat_dispatch(self):
        ws = os.path.join(self.tmpdir.name, "ws")
        os.makedirs(ws, exist_ok=True)
        db.init_db(db_path=self.db_path)
        cases = [
            ("c-claude", "claude-code", ["claude", "--resume", "c-claude"]),
            ("c-codex", "codex", ["codex", "resume", "c-codex"]),
            ("c-gemini", "gemini-cli", ["gemini", "--resume", "c-gemini"]),
            ("c-aider", "aider", ["aider", "--restore-chat-history"]),
            ("c-agy", "antigravity", ["agy", "--conversation", "c-agy"]),
        ]
        for cid, cli_id, expected_cmd in cases:
            db.write_session(
                {"id": cid, "cli_id": cli_id, "workspace": ws, "title": cid, "mtime": 100.0, "msgs": 1},
                db_path=self.db_path,
            )
            with patch("ach.ops._exec_cli") as mock_exec, patch("ach.ops.detect_cli_command", return_value="agy"):
                ops.resume_chat(cid)
                mock_exec.assert_called_once()
                self.assertEqual(mock_exec.call_args[0][0], expected_cmd)

    def test_context_hydration_and_git_drift(self):
        src = os.path.join(self.tmpdir.name, "cc-1.jsonl")
        with open(src, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "user", "message": {"role": "user", "content": "Fix auth bug"}}) + "\n")
            f.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": "Done."}}) + "\n")

        db.init_db(db_path=self.db_path)
        db.write_session(
            {
                "id": "cc-1",
                "cli_id": "claude-code",
                "source_path": src,
                "workspace": self.tmpdir.name,
                "title": "Auth Fix",
                "mtime": 200.0,
                "msgs": 2,
                "content": "fallback content",
            },
            db_path=self.db_path,
        )

        with patch("ach.cli.get_all_chats", return_value=db.read_sessions(db_path=self.db_path)), patch(
            "ach.cli.format_context", wraps=cli.format_context
        ) as mock_fmt:
            res = cli.main(["context", "cc-1", "--max-tokens", "500"])
            self.assertIsNone(res)
            self.assertTrue(mock_fmt.call_args.kwargs.get("check_git"))
            self.assertTrue(mock_fmt.call_args.args[0].get("turns"))

        with patch("ach.cli.get_all_chats", return_value=db.read_sessions(db_path=self.db_path)), patch(
            "ach.cli.format_context", wraps=cli.format_context
        ) as mock_fmt_no:
            res = cli.main(["context", "cc-1", "--no-git"])
            self.assertIsNone(res)
            self.assertFalse(mock_fmt_no.call_args.kwargs.get("check_git"))

    def test_watch_roots_multi_cli(self):
        cc_proj = os.path.join(self.tmpdir.name, "claude", "projects")
        os.makedirs(cc_proj, exist_ok=True)
        roots = ClaudeCodeAdapter().watch_roots({"cli_env": {"CLAUDE_CONFIG_DIR": os.path.join(self.tmpdir.name, "claude")}})
        self.assertEqual(roots, [cc_proj])
        self.assertGreaterEqual(len(list_adapters()), 5)

    def test_bidirectional_sync_remote_and_tamper_rejection(self):
        remote_dir = os.path.join(self.tmpdir.name, "remote")
        db.init_db(db_path=self.db_path)
        sess_a = [{"id": "s-a", "title": "From A", "mtime": 300.0, "msgs": 2, "cli_id": "claude-code"}]
        sess_b = [{"id": "s-b", "title": "From B", "mtime": 400.0, "msgs": 3, "cli_id": "codex"}]

        # Device A pushes
        res_a = sync_remote_dir(remote_dir, sess_a, profile_id="default", device_id="devA", push=True, pull=False, db_path=self.db_path)
        self.assertTrue(os.path.isfile(res_a["pushed_path"]))

        # Device B pushes and pulls A
        res_b = sync_remote_dir(remote_dir, sess_b, profile_id="default", device_id="devB", push=True, pull=True, db_path=self.db_path)
        self.assertEqual(res_b["pulled"], 1)
        self.assertIn("devA", res_b["devices_pulled"])

        # Tampering with devA envelope fails closed
        with open(res_a["pushed_path"], "r", encoding="utf-8") as f:
            env = json.load(f)
        env["profile_id"] = "evil-profile"
        with open(res_a["pushed_path"], "w", encoding="utf-8") as f:
            json.dump(env, f)

        with self.assertRaises(ValueError):
            sync_remote_dir(remote_dir, sess_b, profile_id="default", device_id="devB", push=False, pull=True, db_path=self.db_path)

    def test_consecutive_remote_pushes_verify_chain(self):
        remote_dir = os.path.join(self.tmpdir.name, "remote_multi")
        db.init_db(db_path=self.db_path)
        sess_1 = [{"id": "m-1", "title": "First", "mtime": 100.0, "msgs": 1, "cli_id": "codex"}]
        sess_2 = [{"id": "m-2", "title": "Second", "mtime": 200.0, "msgs": 2, "cli_id": "codex"}]

        r1 = sync_remote_dir(remote_dir, sess_1, profile_id="default", device_id="devA", push=True, pull=False, db_path=self.db_path)
        r2 = sync_remote_dir(remote_dir, sess_2, profile_id="default", device_id="devA", push=True, pull=False, db_path=self.db_path)
        self.assertTrue(os.path.isfile(r1["pushed_path"]))
        self.assertTrue(os.path.isfile(r2["pushed_path"]))

        # Pulling from devB must verify seq 1 -> seq 2 chain cleanly
        rb = sync_remote_dir(remote_dir, [], profile_id="default", device_id="devB", push=False, pull=True, db_path=self.db_path)
        self.assertEqual(rb["pulled"], 2)
        self.assertIn("devA", rb["devices_pulled"])

    def test_cli_sync_remote_integration(self):
        remote_dir = os.path.join(self.tmpdir.name, "remote_cli")
        db.init_db(db_path=self.db_path)
        db.write_session(
            {"id": "cli-sync-1", "title": "CLI Remote", "mtime": 500.0, "msgs": 2, "cli_id": "claude-code"},
            db_path=self.db_path,
        )
        with patch("ach.cli.sync_adapters", return_value={"synced": 1, "adapters_run": ["claude-code"], "errors": []}):
            res = cli.main(["sync", "--remote", "--remote-dir", remote_dir])
            self.assertIsNone(res)
        # Ensure at least one envelope JSON file was written
        found = []
        for root, _, files in os.walk(remote_dir):
            for fn in files:
                if fn.endswith(".envelope.json"):
                    found.append(os.path.join(root, fn))
        self.assertEqual(len(found), 1)

    def test_cp1252_stdout_no_unicode_encode_error(self):
        import io

        buf = io.BytesIO()
        cp1252_stream = io.TextIOWrapper(buf, encoding="cp1252", errors="strict")

        class _NoReconfigureStream:
            encoding = "cp1252"

            def write(self, s):
                return cp1252_stream.write(s)

            def flush(self):
                return cp1252_stream.flush()

        remote_dir = os.path.join(self.tmpdir.name, "remote_cp1252")
        db.init_db(db_path=self.db_path)
        db.write_session(
            {"id": "cp-1", "title": "CP1252 Test", "mtime": 600.0, "msgs": 1, "cli_id": "claude-code"},
            db_path=self.db_path,
        )
        with patch.object(sys, "stdout", _NoReconfigureStream()), patch(
            "ach.cli.sync_adapters", return_value={"synced": 1, "adapters_run": ["claude-code"], "errors": []}
        ):
            res = cli.main(["sync", "--remote", "--remote-dir", remote_dir])
            self.assertIsNone(res)
        cp1252_stream.flush()
        out = buf.getvalue().decode("cp1252")
        self.assertIn("[OK] Synced 1 session(s)", out)

    def test_gemini_cli_home_env_var(self):
        gem_root = os.path.join(self.tmpdir.name, "custom_gemini")
        chats_dir = os.path.join(gem_root, "tmp", "proj", "chats")
        os.makedirs(chats_dir, exist_ok=True)
        sess_file = os.path.join(chats_dir, "session-1.json")
        with open(sess_file, "w", encoding="utf-8") as f:
            json.dump({"sessionId": "g-1", "messages": []}, f)
        with patch.dict(os.environ, {"GEMINI_CLI_HOME": gem_root}):
            adapter = GeminiCliAdapter()
            self.assertEqual(adapter.watch_roots(), [os.path.join(gem_root, "tmp")])
            self.assertEqual(adapter.detect_sources(), [sess_file])

    def test_context_copy_flag_mocked_clipboard(self):
        db.init_db(db_path=self.db_path)
        db.write_session(
            {"id": "copy-1", "title": "Copy Test", "mtime": 700.0, "msgs": 1, "cli_id": "codex", "content": "hello"},
            db_path=self.db_path,
        )
        with patch("ach.cli.get_all_chats", return_value=db.read_sessions(db_path=self.db_path)), patch(
            "ach.cli._copy_to_clipboard", return_value=(True, "clip")
        ) as mock_clip:
            res = cli.main(["context", "copy-1", "--no-git", "--copy"])
            self.assertIsNone(res)
            mock_clip.assert_called_once()
            self.assertIn("Copy Test", mock_clip.call_args[0][0])

    def test_mcp_config_helper(self):
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with redirect_stdout(buf):
            cli.main(["mcp", "config", "claude-code", "--profile", "work"])
        data = json.loads(buf.getvalue())
        self.assertEqual(data["mcpServers"]["ach"]["command"], "ach")
        self.assertEqual(data["mcpServers"]["ach"]["args"], ["mcp", "--profile", "work"])

        buf_codex = io.StringIO()
        with redirect_stdout(buf_codex):
            cli.main(["mcp", "config", "codex"])
        self.assertIn("[mcp_servers.ach]", buf_codex.getvalue())

    def test_resume_chat_cancel_returns_false(self):
        db.init_db(db_path=self.db_path)
        db.write_session(
            {"id": "no-ws-1", "cli_id": "claude-code", "workspace": "", "title": "No WS", "mtime": 100.0, "msgs": 1},
            db_path=self.db_path,
        )
        for cancel_val in ("esc", "q"):
            with patch("ach.tui.get_prompt_input", return_value=cancel_val), patch(
                "ach.ops.resolve_workspace", return_value=None
            ), patch("ach.ops.save_workspace") as mock_save, patch("ach.ops._exec_cli") as mock_exec:
                self.assertFalse(ops.resume_chat("no-ws-1"))
                mock_save.assert_not_called()
                mock_exec.assert_not_called()

        with patch("ach.tui.get_prompt_input", side_effect=KeyboardInterrupt), patch(
            "ach.ops.resolve_workspace", return_value=None
        ), patch("ach.ops.save_workspace") as mock_save, patch("ach.ops._exec_cli") as mock_exec:
            self.assertFalse(ops.resume_chat("no-ws-1"))
            mock_save.assert_not_called()
            mock_exec.assert_not_called()

    def test_select_new_chat_workspace_cancel_and_invalid_inputs(self):
        from ach import tui

        for val in ("esc", "q", "99", "xyz"):
            with patch("ach.tui.clear_screen"), patch("ach.tui.get_prompt_input", return_value=val):
                self.assertIsNone(tui.select_new_chat_workspace())

        # Custom path [c] with empty string returns None (not cwd)
        with patch("ach.tui.clear_screen"), patch("ach.tui.get_prompt_input", side_effect=["c", ""]):
            self.assertIsNone(tui.select_new_chat_workspace())

    def test_move_or_rename_chat_aborts_on_esc(self):
        from ach import tui

        db.init_db(db_path=self.db_path)
        db.write_session(
            {"id": "edit-1", "title": "Original Title", "group": "OrigGroup", "mtime": 100.0, "msgs": 1},
            db_path=self.db_path,
        )
        with patch("ach.tui.get_prompt_input", side_effect=["esc"]):
            tui.move_or_rename_chat({"id": "edit-1", "title": "Original Title", "group": "OrigGroup"})
        rows = db.read_sessions(db_path=self.db_path)
        self.assertEqual(rows[0]["title"], "Original Title")
        self.assertEqual(rows[0]["group"], "OrigGroup")


if __name__ == "__main__":
    unittest.main()
