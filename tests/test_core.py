"""
Unit and integration tests for Ach! core modules.
Covers SQLite session persistence, data directory fallback, text cleaning, and backup/restore mechanisms.
"""

import json
import os
import sqlite3
import sys
import unittest
from unittest import mock
import tempfile
import shutil
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import ach

class TestSessionListCore(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="ach_test_")
        self.orig_data_dir = os.environ.get("ACH_DATA_DIR")
        os.environ["ACH_DATA_DIR"] = self.test_dir
        
        ach.DATA_DIR = self.test_dir
        ach.HISTORY_DB = os.path.join(self.test_dir, "history.db")
        ach.LOCK_FILE = os.path.join(self.test_dir, "history.lock")
        ach.CONFIG_FILE = os.path.join(self.test_dir, "config.json")

    def tearDown(self):
        if self.orig_data_dir is not None:
            os.environ["ACH_DATA_DIR"] = self.orig_data_dir
        else:
            os.environ.pop("ACH_DATA_DIR", None)
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_clean_text(self):
        raw = "Hello\tworld\nwith   extra   spaces\r"
        cleaned = ach.clean_text(raw)
        self.assertEqual(cleaned, "Hello world with extra spaces")

    def test_sqlite_write_and_read(self):
        ach.init_db()
        now = time.time()
        ach.write_session({
            "id": "uuid-111",
            "mtime": now,
            "msgs": 5,
            "group": "General",
            "title": "First Test Chat"
        })
        ach.write_session({
            "id": "uuid-222",
            "mtime": now - 3600,
            "msgs": 12,
            "group": "Work",
            "title": "Second Test Chat"
        })
        
        read_records = ach.read_sessions()
        
        self.assertEqual(len(read_records), 2)
        self.assertEqual(read_records[0]["id"], "uuid-111")
        self.assertEqual(read_records[0]["title"], "First Test Chat")
        self.assertEqual(read_records[1]["group"], "Work")

    def test_detect_cli_command(self):
        cmd = ach.detect_cli_command()
        self.assertIn(cmd, ["agy", "antigravity"])

    def test_get_ach_alias_never_returns_agy(self):
        with open(ach.CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump({"cli_command": "agy"}, f)
        self.assertEqual(ach.get_ach_alias(), "ach")

        with open(ach.CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump({"cli_command": "myach"}, f)
        self.assertEqual(ach.get_ach_alias(), "myach")

    def test_wal_safe_sqlite_backup(self):
        ach.init_db()
        ach.write_session({
            "id": "uuid-bak-1",
            "mtime": time.time(),
            "msgs": 3,
            "group": "Backup",
            "title": "WAL Backup Test"
        })
        dst = os.path.join(self.test_dir, "snap.db")
        out = ach.create_db_backup(ach.HISTORY_DB, dst)
        self.assertEqual(out, dst)
        self.assertTrue(os.path.exists(dst))
        conn = sqlite3.connect(dst)
        rows = conn.execute("SELECT conversation_id, title FROM sessions;").fetchall()
        conn.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "uuid-bak-1")

    def test_default_days_filtering(self):
        with open(ach.CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump({"default_days": 7}, f)
        now = time.time()
        chats = [
            {"id": "recent", "mtime": now - 2 * 86400},
            {"id": "old", "mtime": now - 14 * 86400},
        ]
        filtered = ach.filter_chats_by_default_days(chats, now_ts=now)
        self.assertEqual([c["id"] for c in filtered], ["recent"])

    def test_sanitize_markdown_preserves_newlines_and_code(self):
        raw = "<USER_SETTINGS_CHANGE>secret</USER_SETTINGS_CHANGE>Line 1\n\n```python\ndef foo():\n    return 42\n```\n"
        cleaned = ach.sanitize_markdown(raw)
        self.assertNotIn("USER_SETTINGS_CHANGE", cleaned)
        self.assertIn("\n```python\ndef foo():\n    return 42\n```", cleaned)

    def test_no_hardcoded_personal_paths_or_groups_file(self):
        self.assertFalse(hasattr(ach, "GROUPS_FILE"))
        with open(ach.__file__, "r", encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn("/mnt/a/anti-g", src)

    def test_exec_agy_uses_subprocess_run_on_windows(self):
        fake_res = mock.MagicMock(returncode=0)
        with mock.patch.object(ach.sys, "platform", "win32"), \
             mock.patch.object(ach, "detect_cli_command", return_value="agy"), \
             mock.patch.object(ach.shutil, "which", return_value="C:\\bin\\agy.exe"), \
             mock.patch.object(ach.subprocess, "run", return_value=fake_res) as m_run, \
             self.assertRaises(SystemExit) as cm:
            ach._exec_agy(["--conversation", "abc"])
        m_run.assert_called_once_with(["C:\\bin\\agy.exe", "--conversation", "abc"])
        self.assertEqual(cm.exception.code, 0)

if __name__ == "__main__":
    unittest.main()
