"""Tests for Step 3 modularization: argparse composable flags, --json, FTS5 snippet(), and PRAGMA user_version."""

import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import ach
from ach import db


class TestStep3ModularCLI(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="ach_v3_test_")
        self.orig_data_dir = os.environ.get("ACH_DATA_DIR")
        os.environ["ACH_DATA_DIR"] = self.test_dir
        ach.DATA_DIR = self.test_dir
        ach.HISTORY_DB = os.path.join(self.test_dir, "history.db")
        ach.LOCK_FILE = os.path.join(self.test_dir, "history.lock")
        ach.CONFIG_FILE = os.path.join(self.test_dir, "config.json")
        ach.WORKSPACES_FILE = os.path.join(self.test_dir, "workspaces.json")
        ach.init_db()

    def tearDown(self):
        if self.orig_data_dir is not None:
            os.environ["ACH_DATA_DIR"] = self.orig_data_dir
        else:
            os.environ.pop("ACH_DATA_DIR", None)
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_schema_user_version_and_premigration_backup(self):
        conn = db.get_db_connection(ach.HISTORY_DB)
        self.assertEqual(db.get_schema_version(conn), db.SCHEMA_VERSION)
        # Simulate older schema version (v1) to verify pre-migration backup triggers
        conn.execute("PRAGMA user_version = 1;")
        conn.commit()
        conn.close()

        ach.init_db(db_path=ach.HISTORY_DB)
        conn2 = db.get_db_connection(ach.HISTORY_DB)
        self.assertEqual(db.get_schema_version(conn2), db.SCHEMA_VERSION)
        conn2.close()

        baks = [f for f in os.listdir(self.test_dir) if f.startswith("history_premigration_v1_")]
        self.assertTrue(len(baks) >= 1)

    def test_fts5_search_returns_contextual_snippet(self):
        ach.write_session({
            "id": "snip-1",
            "mtime": time.time(),
            "msgs": 4,
            "group": "Backend",
            "title": "OAuth Token Debugging",
            "workspace": "/tmp/api",
            "content": "We fixed the OAuth refresh token rotation bug in middleware.py cleanly.",
        })
        results = ach.search_sessions_fts("rotation")
        self.assertEqual(len(results), 1)
        self.assertIn("[rotation]", results[0]["snippet"])

    def test_composable_search_days_and_json_output(self):
        now = time.time()
        ach.write_session({
            "id": "recent-1",
            "mtime": now - 86400,
            "msgs": 3,
            "group": "Infra",
            "title": "SQLite WAL Tuning",
            "workspace": "/tmp/infra",
            "content": "Configured SQLite WAL checkpointing for fast concurrency.",
        })
        ach.write_session({
            "id": "old-1",
            "mtime": now - 30 * 86400,
            "msgs": 2,
            "group": "Infra",
            "title": "Old SQLite Migration",
            "workspace": "/tmp/infra",
            "content": "Legacy SQLite migration notes from last month.",
        })

        buf = io.StringIO()
        with redirect_stdout(buf):
            ach.main(["-s", "SQLite", "--days", "7", "--json"])
        payload = json.loads(buf.getvalue())
        self.assertEqual(len(payload), 1)
        self.assertEqual(payload[0]["id"], "recent-1")
        self.assertIn("snippet", payload[0])

    def test_unknown_flag_and_invalid_days_exit_nonzero(self):
        script = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "ach.py"))
        res_unknown = subprocess.run([sys.executable, script, "--bogus-flag"], capture_output=True, text=True)
        self.assertNotEqual(res_unknown.returncode, 0)

        res_bad_days = subprocess.run([sys.executable, script, "--days", "abc"], capture_output=True, text=True)
        self.assertNotEqual(res_bad_days.returncode, 0)

        res_neg_days = subprocess.run([sys.executable, script, "--days", "-5"], capture_output=True, text=True)
        self.assertNotEqual(res_neg_days.returncode, 0)

        res_bad_gw = subprocess.run(
            [sys.executable, script, "--group-window", "work", "--hours", "abc"],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res_bad_gw.returncode, 0)

    def test_preindex_fts5_redaction_and_empty_export_message(self):
        ach.write_session({
            "id": "sec-1",
            "mtime": time.time(),
            "msgs": 2,
            "group": "Sec",
            "title": "Key leak test",
            "workspace": "/tmp/sec",
            "content": "Used key sk-proj-abcdefghijklmnopqrstuvwxyz123456 in test",
        })
        conn = db.get_db_connection(ach.HISTORY_DB, read_only=True)
        row = conn.execute("SELECT content FROM sessions_fts WHERE conversation_id = 'sec-1';").fetchone()
        conn.close()
        self.assertNotIn("sk-proj-", row["content"])
        self.assertIn("[REDACTED:OPENAI_KEY]", row["content"])

        # Empty DB export by index should not print "1-0"
        empty_dir = tempfile.mkdtemp(prefix="ach_empty_")
        try:
            env = dict(os.environ)
            env["ACH_DATA_DIR"] = empty_dir
            env["AGY_BRAIN_DIR"] = empty_dir
            script = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "ach.py"))
            res = subprocess.run([sys.executable, script, "-x", "1"], capture_output=True, text=True, env=env)
            self.assertNotIn("1-0", res.stdout)
        finally:
            shutil.rmtree(empty_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
