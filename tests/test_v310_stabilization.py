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

    def test_fts5_v4_migration_and_cli_id_search(self):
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
                last_modified_time REAL NOT NULL DEFAULT 0.0,
                cli_id TEXT NOT NULL DEFAULT 'antigravity',
                source_path TEXT NOT NULL DEFAULT ''
            );
            """
        )
        conn.execute(
            """
            CREATE VIRTUAL TABLE sessions_fts USING fts5(
                conversation_id UNINDEXED,
                title,
                group_name,
                workspace,
                content,
                tokenize = 'unicode61 remove_diacritics 2'
            );
            """
        )
        conn.execute(
            "INSERT INTO sessions VALUES ('cc-v4', '2026-01-01T00:00:00', 'Today', 'API Fix', 'General', '/ws', 2, 100.0, 'claude-code', '');"
        )
        conn.execute(
            "INSERT INTO sessions_fts(conversation_id, title, group_name, workspace, content) VALUES ('cc-v4', 'API Fix', 'General', '/ws', 'hello world');"
        )
        conn.execute("PRAGMA user_version = 3;")
        conn.commit()
        conn.close()

        db.init_db(db_path=self.db_path)
        res = db.search_sessions_fts("claude", db_path=self.db_path)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["id"], "cc-v4")
        self.assertEqual(res[0]["cli_id"], "claude-code")

    def test_render_terminal_table_shows_tool_column(self):
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        chats = [
            {"id": "1", "cli_id": "claude-code", "time_label": "Today", "exact_time": "10:00", "group": "G", "msgs": 2, "workspace": "/a/b", "title": "T1"},
            {"id": "2", "cli_id": "codex", "time_label": "Today", "exact_time": "10:01", "group": "G", "msgs": 3, "workspace": "/a/b", "title": "T2"},
        ]
        with redirect_stdout(buf):
            ops.render_terminal_table(chats)
        out = buf.getvalue()
        self.assertIn("Tool", out)
        self.assertIn("claude", out)
        self.assertIn("codex", out)

    def test_mcp_search_and_recall_return_true_cli_id(self):
        from ach.mcp_server import MCPServer

        db.init_db(db_path=self.db_path)
        db.write_session(
            {"id": "mcp-cc-1", "cli_id": "claude-code", "title": "MCP Claude", "mtime": 100.0, "msgs": 2, "content": "webhook fix"},
            db_path=self.db_path,
        )
        srv = MCPServer(db_path=self.db_path, profile_id="default")
        search_res = srv._tool_search_sessions({"query": "webhook"})
        items = json.loads(search_res["content"][0]["text"])
        self.assertEqual(items[0]["cli_id"], "claude-code")

        recall_res = srv._tool_recall_session({"session_id": "mcp-cc-1"})
        recall_txt = recall_res["content"][0]["text"]
        self.assertIn("Source CLI: `claude-code`", recall_txt)

    def test_do_export_chats_multi_cli_claude_code(self):
        src = os.path.join(self.tmpdir.name, "cc-exp.jsonl")
        with open(src, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "user", "message": {"role": "user", "content": "Export me"}}) + "\n")
            f.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": "Exported!"}}) + "\n")

        orig_data_dir = config.DATA_DIR
        config.DATA_DIR = os.path.join(self.tmpdir.name, "data")
        try:
            count, edir = ops.do_export_chats(
                [
                    {
                        "id": "cc-exp-1",
                        "cli_id": "claude-code",
                        "source_path": src,
                        "workspace": self.tmpdir.name,
                        "title": "Claude Export",
                        "group": "General",
                        "time_label": "Today",
                        "exact_time": "12:00",
                        "msgs": 2,
                    }
                ]
            )
            self.assertEqual(count, 1)
            md_files = [fn for fn in os.listdir(edir) if fn.endswith(".md")]
            self.assertEqual(len(md_files), 1)
            with open(os.path.join(edir, md_files[0]), "r", encoding="utf-8") as f:
                md_text = f.read()
            self.assertIn("**Tool / CLI**: `claude-code`", md_text)
            self.assertIn("Export me", md_text)
            self.assertIn("Exported!", md_text)
        finally:
            config.DATA_DIR = orig_data_dir

    def test_transplant_rejects_non_antigravity_session(self):
        ws = os.path.join(self.tmpdir.name, "target_ws")
        os.makedirs(ws, exist_ok=True)
        db.init_db(db_path=self.db_path)
        db.write_session(
            {"id": "cc-no-mv", "cli_id": "claude-code", "title": "No Move", "mtime": 100.0, "msgs": 1},
            db_path=self.db_path,
        )
        with self.assertRaises(ValueError) as ctx:
            ops.transplant_conversations(["cc-no-mv"], ws)
        self.assertIn("Antigravity", str(ctx.exception))

    def test_incremental_get_all_chats_picks_up_new_claude_session(self):
        from ach import sync as ach_sync

        cc_dir = os.path.join(self.tmpdir.name, "claude_inc")
        proj_dir = os.path.join(cc_dir, "projects", "demo")
        os.makedirs(proj_dir, exist_ok=True)
        cc_file = os.path.join(proj_dir, "inc-001.jsonl")
        with open(cc_file, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "user", "message": {"role": "user", "content": "Incremental test"}}) + "\n")

        ach_sync._LAST_ADAPTER_SYNC_TS.clear()
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": cc_dir, "ACH_NO_AUTO_SYNC": "0"}), patch(
            "ach.sync.sync_antigravity_summaries_db"
        ), patch("ach.sync.sync_active_sessions_to_db"):
            chats = ach_sync.get_all_chats()
        ids = [c["id"] for c in chats]
        self.assertIn("inc-001", ids)

    def test_group_default_workspace_and_auto_migration(self):
        ws_old = os.path.join(self.tmpdir.name, "ws_old")
        ws_grp = os.path.join(self.tmpdir.name, "ws_grp")
        ws_new = os.path.join(self.tmpdir.name, "ws_new")
        ws_cc = os.path.join(self.tmpdir.name, "ws_cc")
        for d in (ws_old, ws_grp, ws_new, ws_cc):
            os.makedirs(d, exist_ok=True)

        db.init_db(db_path=self.db_path)
        db.write_session(
            {"id": "agy-g1", "cli_id": "antigravity", "workspace": ws_old, "title": "Agy 1", "mtime": 100.0, "msgs": 1},
            db_path=self.db_path,
        )
        db.write_session(
            {"id": "agy-g2", "cli_id": "antigravity", "workspace": ws_old, "title": "Agy 2", "mtime": 101.0, "msgs": 1},
            db_path=self.db_path,
        )
        db.write_session(
            {"id": "cc-g1", "cli_id": "claude-code", "workspace": ws_cc, "title": "CC 1", "mtime": 102.0, "msgs": 1},
            db_path=self.db_path,
        )

        # 1. Create group with target_dir -> persists default_workspace and migrates agy-g1
        with patch("ach.ops.get_all_chats", side_effect=lambda: db.read_sessions(db_path=self.db_path)):
            ops.smart_group("Payments", ids=["agy-g1"], target_dir=ws_grp)
        self.assertEqual(db.get_group_workspace("Payments", db_path=self.db_path), os.path.abspath(ws_grp))
        by_id = {r["id"]: r for r in db.read_sessions(db_path=self.db_path)}
        self.assertEqual(by_id["agy-g1"]["group"], "Payments")
        self.assertEqual(by_id["agy-g1"]["workspace"], os.path.abspath(ws_grp))

        # 2. Adding another Antigravity chat later without target_dir auto-migrates to ws_grp
        with patch("ach.ops.get_all_chats", side_effect=lambda: db.read_sessions(db_path=self.db_path)):
            ops.smart_group("Payments", ids=["agy-g2"])
        by_id = {r["id"]: r for r in db.read_sessions(db_path=self.db_path)}
        self.assertEqual(by_id["agy-g2"]["group"], "Payments")
        self.assertEqual(by_id["agy-g2"]["workspace"], os.path.abspath(ws_grp))

        # 3. Non-Antigravity chat assigned to same group keeps its original workspace
        with patch("ach.ops.get_all_chats", side_effect=lambda: db.read_sessions(db_path=self.db_path)):
            ops.smart_group("Payments", ids=["cc-g1"])
        by_id = {r["id"]: r for r in db.read_sessions(db_path=self.db_path)}
        self.assertEqual(by_id["cc-g1"]["group"], "Payments")
        self.assertEqual(by_id["cc-g1"]["workspace"], ws_cc)

        # 4. --no-migrate assigns group without moving workspace
        db.write_session(
            {"id": "agy-g3", "cli_id": "antigravity", "workspace": ws_old, "title": "Agy 3", "mtime": 103.0, "msgs": 1},
            db_path=self.db_path,
        )
        with patch("ach.ops.get_all_chats", side_effect=lambda: db.read_sessions(db_path=self.db_path)):
            cli.main(["--group-ids", "Payments", "agy-g3", "--no-migrate"])
        by_id = {r["id"]: r for r in db.read_sessions(db_path=self.db_path)}
        self.assertEqual(by_id["agy-g3"]["group"], "Payments")
        self.assertEqual(by_id["agy-g3"]["workspace"], ws_old)

        # 5. Moving a group via `ach mv -g` updates groups.default_workspace
        with patch("ach.cli.get_all_chats", side_effect=lambda: [r for r in db.read_sessions(db_path=self.db_path) if r["cli_id"] == "antigravity"]):
            cli.main(["mv", "-g", "Payments", ws_new])
        self.assertEqual(db.get_group_workspace("Payments", db_path=self.db_path), os.path.abspath(ws_new))

    def test_skill_md_canonical_sync_and_lifecycle(self):
        import io
        from contextlib import redirect_stdout
        from ach import skills

        # 1. Repo skills/ach/SKILL.md matches SKILL_MD_CONTENT identically
        repo_skill = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "skills", "ach", "SKILL.md"))
        with open(repo_skill, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), skills.SKILL_MD_CONTENT)

        # 2. install_skills installs only into detected CLI dirs
        fake_home = os.path.join(self.tmpdir.name, "fake_home")
        os.makedirs(os.path.join(fake_home, ".claude"), exist_ok=True)
        os.makedirs(os.path.join(fake_home, ".codex"), exist_ok=True)
        # Sibling skill must not be touched by uninstall
        sibling = os.path.join(fake_home, ".claude", "skills", "other-skill", "SKILL.md")
        os.makedirs(os.path.dirname(sibling), exist_ok=True)
        with open(sibling, "w", encoding="utf-8") as f:
            f.write("keep me")

        res = skills.install_skills(home_dir=fake_home)
        self.assertEqual(len(res["installed"]), 2)
        self.assertIn("antigravity", res["skipped"])
        self.assertIn("gemini-cli", res["skipped"])

        # 3. get_skill_status detects installed, missing, and outdated
        st = skills.get_skill_status(home_dir=fake_home)
        self.assertTrue(st["claude-code"]["installed"])
        self.assertTrue(st["claude-code"]["up_to_date"])
        self.assertFalse(st["antigravity"]["installed"])

        with open(st["claude-code"]["path"], "w", encoding="utf-8") as f:
            f.write("outdated content")
        st2 = skills.get_skill_status(home_dir=fake_home)
        self.assertTrue(st2["claude-code"]["installed"])
        self.assertFalse(st2["claude-code"]["up_to_date"])

        # include_all installs everywhere
        res_all = skills.install_skills(include_all=True, home_dir=fake_home)
        self.assertEqual(len(res_all["installed"]), 5)

        # 4. uninstall_skills removes only ach/SKILL.md, preserving sibling
        removed = skills.uninstall_skills(home_dir=fake_home)
        self.assertEqual(len(removed), 5)
        self.assertTrue(os.path.isfile(sibling))

        # 5. CLI `ach skill status --json` and `ach doctor --json`
        buf1 = io.StringIO()
        with redirect_stdout(buf1):
            cli.main(["skill", "status", "--json"])
        st_json = json.loads(buf1.getvalue())
        self.assertIn("claude-code", st_json)

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            cli.main(["doctor", "--json"])
        doc_json = json.loads(buf2.getvalue())
        self.assertIn("skills", doc_json)

    def test_original_workspace_revert_and_undo(self):
        import shutil

        ws1 = os.path.join(self.tmpdir.name, "ws1")
        ws2 = os.path.join(self.tmpdir.name, "ws2")
        ws3 = os.path.join(self.tmpdir.name, "ws3")
        ws_a = os.path.join(self.tmpdir.name, "ws_a")
        ws_b = os.path.join(self.tmpdir.name, "ws_b")
        ws_gone = os.path.join(self.tmpdir.name, "ws_gone")
        for d in (ws1, ws2, ws3, ws_a, ws_b, ws_gone):
            os.makedirs(d, exist_ok=True)

        db.init_db(db_path=self.db_path)
        db.write_session(
            {"id": "mv-1", "cli_id": "antigravity", "workspace": ws1, "title": "Chain Move", "mtime": 100.0, "msgs": 1},
            db_path=self.db_path,
        )
        # 1. ws1 -> ws2 -> ws3 preserves original_workspace == ws1
        ops.transplant_conversations(["mv-1"], ws2)
        ops.transplant_conversations(["mv-1"], ws3)
        by_id = {r["id"]: r for r in db.read_sessions(db_path=self.db_path)}
        self.assertEqual(by_id["mv-1"]["workspace"], os.path.abspath(ws3))
        self.assertEqual(by_id["mv-1"]["original_workspace"], os.path.abspath(ws1))

        # 2 & 3. Group revert returns each chat to its own original dir; missing dir warns without aborting
        db.write_session(
            {"id": "grp-a", "cli_id": "antigravity", "workspace": ws_a, "group": "OrigA", "title": "A", "mtime": 101.0, "msgs": 1},
            db_path=self.db_path,
        )
        db.write_session(
            {"id": "grp-b", "cli_id": "antigravity", "workspace": ws_b, "group": "OrigB", "title": "B", "mtime": 102.0, "msgs": 1},
            db_path=self.db_path,
        )
        db.write_session(
            {"id": "grp-gone", "cli_id": "antigravity", "workspace": ws_gone, "group": "OrigG", "title": "G", "mtime": 103.0, "msgs": 1},
            db_path=self.db_path,
        )
        ops.transplant_conversations(["grp-a", "grp-b", "grp-gone"], ws3)
        shutil.rmtree(ws_gone)

        rep = ops.revert_conversations(["grp-a", "grp-b", "grp-gone"])
        self.assertEqual(rep["reverted"], 2)
        self.assertEqual(len(rep["warnings"]), 1)
        by_id = {r["id"]: r for r in db.read_sessions(db_path=self.db_path)}
        self.assertEqual(by_id["grp-a"]["workspace"], os.path.abspath(ws_a))
        self.assertEqual(by_id["grp-b"]["workspace"], os.path.abspath(ws_b))

        # 4. `ach undo` reverses a multi-chat smart_group migration batch (workspaces + groups)
        with patch("ach.ops.get_all_chats", side_effect=lambda: db.read_sessions(db_path=self.db_path)):
            ops.smart_group("Unified", ids=["grp-a", "grp-b"], target_dir=ws2)
        by_id = {r["id"]: r for r in db.read_sessions(db_path=self.db_path)}
        self.assertEqual(by_id["grp-a"]["group"], "Unified")
        self.assertEqual(by_id["grp-a"]["workspace"], os.path.abspath(ws2))

        cli.main(["undo"])
        by_id = {r["id"]: r for r in db.read_sessions(db_path=self.db_path)}
        self.assertEqual(by_id["grp-a"]["workspace"], os.path.abspath(ws_a))
        self.assertEqual(by_id["grp-b"]["workspace"], os.path.abspath(ws_b))
        self.assertEqual(by_id["grp-a"]["group"], "OrigA")
        self.assertEqual(by_id["grp-b"]["group"], "OrigB")

    def test_sync_active_sessions_preserves_original_workspace(self):
        from ach import sync as ach_sync

        ws_orig = os.path.join(self.tmpdir.name, "ws_orig")
        ws_moved = os.path.join(self.tmpdir.name, "ws_moved")
        brain = os.path.join(self.tmpdir.name, "brain")
        logs = os.path.join(brain, "agy-sync-1", ".system_generated", "logs")
        for d in (ws_orig, ws_moved, logs):
            os.makedirs(d, exist_ok=True)
        tfile = os.path.join(logs, "transcript.jsonl")
        with open(tfile, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "USER_INPUT", "content": "hello"}) + "\n")

        db.init_db(db_path=self.db_path)
        db.write_session(
            {"id": "agy-sync-1", "cli_id": "antigravity", "workspace": ws_orig, "title": "Sync Orig", "mtime": 10.0, "msgs": 1},
            db_path=self.db_path,
        )
        ops.transplant_conversations(["agy-sync-1"], ws_moved)

        # Force active brain sync with a newer mtime on transcript.jsonl
        orig_brain = config.BRAIN_DIR
        config.BRAIN_DIR = brain
        try:
            ach_sync.sync_active_sessions_to_db(force=True)
        finally:
            config.BRAIN_DIR = orig_brain

        by_id = {r["id"]: r for r in db.read_sessions(db_path=self.db_path)}
        self.assertEqual(by_id["agy-sync-1"]["original_workspace"], os.path.abspath(ws_orig))

    def test_mv_group_mixed_antigravity_and_claude_code(self):
        ws_old = os.path.join(self.tmpdir.name, "mix_old")
        ws_cc = os.path.join(self.tmpdir.name, "mix_cc")
        ws_new = os.path.join(self.tmpdir.name, "mix_new")
        for d in (ws_old, ws_cc, ws_new):
            os.makedirs(d, exist_ok=True)

        db.init_db(db_path=self.db_path)
        db.write_session(
            {"id": "mix-agy", "cli_id": "antigravity", "group": "MixGrp", "workspace": ws_old, "title": "Agy", "mtime": 100.0, "msgs": 1},
            db_path=self.db_path,
        )
        db.write_session(
            {"id": "mix-cc", "cli_id": "claude-code", "group": "MixGrp", "workspace": ws_cc, "title": "CC", "mtime": 101.0, "msgs": 1},
            db_path=self.db_path,
        )

        with patch("ach.cli.get_all_chats", side_effect=lambda: db.read_sessions(db_path=self.db_path)):
            cli.main(["mv", "-g", "MixGrp", ws_new])

        by_id = {r["id"]: r for r in db.read_sessions(db_path=self.db_path)}
        self.assertEqual(by_id["mix-agy"]["workspace"], os.path.abspath(ws_new))
        self.assertEqual(by_id["mix-cc"]["workspace"], ws_cc)
        self.assertEqual(db.get_group_workspace("MixGrp", db_path=self.db_path), os.path.abspath(ws_new))

    def test_mcp_server_version_and_skill_md_sync(self):
        import ach
        from ach import skills
        from ach.mcp_server import MCPServer

        srv = MCPServer(db_path=self.db_path, profile_id="default")
        resp = srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(resp["result"]["serverInfo"]["version"], ach.__version__)

        repo_skill = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "skills", "ach", "SKILL.md"))
        with open(repo_skill, "r", encoding="utf-8") as f:
            self.assertEqual(skills.SKILL_MD_CONTENT.strip(), f.read().strip())

    def test_sync_adapters_all_and_seeded_demo_parsing(self):
        from ach import lifecycle

        demo_root = os.path.join(self.tmpdir.name, "demo_seed")
        repo_dir = os.path.join(demo_root, "repos", "payments-api")
        agy_dir = os.path.join(demo_root, "env", "agy")
        cc_dir = os.path.join(demo_root, "env", "claude")
        codex_dir = os.path.join(demo_root, "env", "codex")
        gem_dir = os.path.join(demo_root, "env", "gemini")

        def _w(path, txt):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(txt)

        _w(
            os.path.join(cc_dir, "projects", "payments-api", "cc-1.jsonl"),
            json.dumps({"type": "user", "cwd": repo_dir, "message": {"role": "user", "content": "Fix Stripe timeout"}}) + "\n"
            + json.dumps({"type": "assistant", "cwd": repo_dir, "message": {"role": "assistant", "content": "Done."}}) + "\n",
        )
        _w(
            os.path.join(codex_dir, "sessions", "2026", "12", "14", "rollout-1.jsonl"),
            json.dumps({"cwd": repo_dir, "payload": {"role": "user", "content": "Refactor pool"}}) + "\n"
            + json.dumps({"cwd": repo_dir, "payload": {"role": "assistant", "content": "Done."}}) + "\n",
        )
        _w(
            os.path.join(gem_dir, "tmp", "payments-api", "chats", "session-1.json"),
            json.dumps({"sessionId": "gem-1", "messages": [{"type": "user", "content": "Add OTel"}, {"type": "gemini", "content": "Done."}]}),
        )
        _w(
            os.path.join(agy_dir, "agy-1", ".system_generated", "logs", "transcript.jsonl"),
            json.dumps({"type": "USER_INPUT", "content": "Migrate FTS5"}) + "\n"
            + json.dumps({"type": "PLANNER_RESPONSE", "content": "Done."}) + "\n",
        )
        _w(
            os.path.join(repo_dir, ".aider.chat.history.md"),
            "# aider chat started at 2026-12-14 18:00:00\n\n#### Tighten CSP\n\nDone.\n",
        )

        env_vars = {
            "AGY_BRAIN_DIR": agy_dir,
            "CLAUDE_CONFIG_DIR": cc_dir,
            "CODEX_HOME": codex_dir,
            "GEMINI_CLI_HOME": gem_dir,
        }
        profile = {"id": "default", "root_paths": [repo_dir]}

        with patch.dict(os.environ, env_vars):
            res = lifecycle.sync_adapters(cli_filter="all", db_path=self.db_path, profile=profile)
            self.assertEqual(res["synced"], 5)
            self.assertEqual(res["errors"], [])

        rows = db.read_sessions(db_path=self.db_path)
        self.assertEqual(len(rows), 5)
        for r in rows:
            self.assertTrue(r["title"] and r["title"] != "Untitled Chat", f"Empty title for {r}")
            self.assertEqual(r["msgs"], 2, f"Expected 2 turns for {r}")

    def test_sync_antigravity_summaries_respects_agy_brain_dir(self):
        from ach import sync as ach_sync

        iso_brain = os.path.join(self.tmpdir.name, "iso_agy", "brain")
        os.makedirs(iso_brain, exist_ok=True)
        with patch.dict(os.environ, {"AGY_BRAIN_DIR": iso_brain}):
            synced = ach_sync.sync_antigravity_summaries_db()
            self.assertEqual(synced, 0)

    def test_undo_last_move_from_empty_prev_workspace(self):
        ws_dst = os.path.join(self.tmpdir.name, "ws_dst")
        os.makedirs(ws_dst, exist_ok=True)
        db.init_db(db_path=self.db_path)
        db.write_session(
            {"id": "empty-ws-1", "cli_id": "antigravity", "workspace": "", "title": "Empty WS", "mtime": 100.0, "msgs": 1},
            db_path=self.db_path,
        )
        ops.transplant_conversations(["empty-ws-1"], ws_dst)
        rep = ops.undo_last_move()
        self.assertEqual(rep["undone"], 1)
        by_id = {r["id"]: r for r in db.read_sessions(db_path=self.db_path)}
        self.assertEqual(by_id["empty-ws-1"]["workspace"], "")

    def test_fuzzy_tui_curses_error_falls_back_cleanly(self):
        import types
        from ach import tui

        class _FakeCursesError(Exception):
            pass

        fake_curses = types.SimpleNamespace(
            error=_FakeCursesError,
            curs_set=lambda _v: (_ for _ in ()).throw(_FakeCursesError("curs_set failed")),
            wrapper=lambda _fn: (_ for _ in ()).throw(_FakeCursesError("wrapper failed")),
        )
        fallback_called = []
        with patch("ach.tui.should_use_fuzzy_tui", return_value=True), patch.dict(
            sys.modules, {"curses": fake_curses}
        ):
            res = tui.run_fuzzy_tui(sessions=[], fallback_fn=lambda: fallback_called.append(True) or "fallback_ok")
        self.assertEqual(res, "fallback_ok")
        self.assertEqual(fallback_called, [True])

    def test_cli_main_empty_argv_and_menu_flag(self):
        with patch("ach.cli.run_fuzzy_tui") as mock_fuzzy, patch.dict(os.environ, {"ACH_TUI": ""}):
            cli.main([])
            mock_fuzzy.assert_called_once()
        with patch("ach.cli.run_tui") as mock_classic:
            cli.main(["-m"])
            mock_classic.assert_called_once()

    def test_smart_group_numeric_indices_and_per_adapter_counts(self):
        from ach import lifecycle

        ws1 = os.path.join(self.tmpdir.name, "sg_ws1")
        ws2 = os.path.join(self.tmpdir.name, "sg_ws2")
        os.makedirs(ws1, exist_ok=True)
        os.makedirs(ws2, exist_ok=True)

        db.init_db(db_path=self.db_path)
        for i, mtime in enumerate((400.0, 300.0, 200.0, 100.0), 1):
            db.write_session(
                {"id": f"sess-{i}", "cli_id": "antigravity", "workspace": ws1, "title": f"S{i}", "mtime": mtime, "msgs": 1},
                db_path=self.db_path,
            )

        with patch("ach.ops.get_all_chats", side_effect=lambda: db.read_sessions(db_path=self.db_path)):
            ops.smart_group("backend", ids=["2", "4"], target_dir=ws2)

        by_id = {r["id"]: r for r in db.read_sessions(db_path=self.db_path)}
        self.assertEqual(by_id["sess-2"]["group"], "backend")
        self.assertEqual(by_id["sess-4"]["group"], "backend")
        self.assertNotEqual(by_id["sess-1"]["group"], "backend")

        # Verify per_adapter only includes adapters with >= 1 synced session
        with patch.dict(
            os.environ,
            {
                "AGY_BRAIN_DIR": os.path.join(self.tmpdir.name, "empty_agy"),
                "CLAUDE_CONFIG_DIR": os.path.join(self.tmpdir.name, "empty_cc"),
                "CODEX_HOME": os.path.join(self.tmpdir.name, "empty_codex"),
                "GEMINI_CLI_HOME": os.path.join(self.tmpdir.name, "empty_gem"),
            },
        ):
            res = lifecycle.sync_adapters(cli_filter="all", db_path=self.db_path, profile={"id": "default", "root_paths": []})
            self.assertEqual(res["per_adapter"], {})


if __name__ == "__main__":
    unittest.main()
