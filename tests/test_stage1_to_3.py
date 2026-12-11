"""Tests for Stages 1-3: encrypted DB open, sync, watch, init, doctor, backup, reindex, prune, stats."""

import io
import json
import os
import shutil
import stat
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import ach
from ach import crypto, db, lifecycle


class TestStages1To3(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="ach_s123_")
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

    def test_stage1_encrypted_db_fail_closed(self):
        with mock.patch.object(crypto, "is_sqlcipher_available", return_value=False):
            with self.assertRaises(crypto.CryptoUnavailableError):
                db.get_db_connection(ach.HISTORY_DB, encrypted=True, profile_id="work")

    def test_stage1_sync_and_watch_status(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            ach.main(["sync", "--cli", "antigravity"])
        self.assertIn("Synced", buf.getvalue())

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            ach.main(["watch", "status"])
        self.assertIn("stopped", buf2.getvalue())

    def test_stage2_init_and_doctor_json(self):
        prof_path = os.path.join(self.test_dir, "profiles.toml")
        r1 = lifecycle.run_init(config_path=prof_path, force=False)
        self.assertTrue(r1["created"])
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(os.lstat(prof_path).st_mode) & 0o077, 0)

        # Second call without --force must not overwrite
        r2 = lifecycle.run_init(config_path=prof_path, force=False)
        self.assertFalse(r2["created"])

        # With --force it overwrites
        r3 = lifecycle.run_init(config_path=prof_path, force=True)
        self.assertTrue(r3["created"])

        diag = lifecycle.run_doctor(db_path=ach.HISTORY_DB, profiles_path=prof_path)
        self.assertTrue(diag["fts5_available"])
        self.assertEqual(diag["profiles_status"], "ok")
        self.assertEqual(diag["db_integrity"], "ok")

    def test_stage3_backup_reindex_prune_and_stats(self):
        # Empty DB stats
        empty_stats = lifecycle.compute_stats(db_path=ach.HISTORY_DB)
        self.assertEqual(empty_stats["total_sessions"], 0)

        now = time.time()
        ach.write_session({"id": "old-1", "mtime": now - 100 * 86400, "msgs": 2, "group": "cli:codex", "title": "Old", "content": "old text"})
        ach.write_session({"id": "active-1", "mtime": now - 100 * 86400, "msgs": 2, "group": "General", "title": "Active", "content": "active text"})
        ach.write_session({"id": "fresh-1", "mtime": now - 60, "msgs": 5, "group": "General", "title": "Fresh", "content": "fresh text"})

        # Backup
        bak = os.path.join(self.test_dir, "manual.db")
        out_bak = lifecycle.run_backup(out_path=bak, db_path=ach.HISTORY_DB)
        self.assertTrue(os.path.isfile(out_bak))

        # Reindex
        self.assertTrue(lifecycle.run_reindex(db_path=ach.HISTORY_DB))

        # Prune validation: reject invalid / non-positive duration
        with self.assertRaises(ValueError):
            lifecycle.run_prune("0d", dry_run=True, db_path=ach.HISTORY_DB)
        with self.assertRaises(ValueError):
            lifecycle.run_prune("-5d", dry_run=True, db_path=ach.HISTORY_DB)

        # Prune protects active session and respects dry-run
        with mock.patch.dict(os.environ, {"AGY_CONVERSATION_ID": "active-1"}):
            dry = lifecycle.run_prune("30d", dry_run=True, db_path=ach.HISTORY_DB, now_ts=now)
            self.assertEqual(dry["candidate_ids"], ["old-1"])
            self.assertEqual(dry["skipped_active"], ["active-1"])

            real = lifecycle.run_prune("30d", dry_run=False, yes=True, db_path=ach.HISTORY_DB, now_ts=now)
            self.assertEqual(real["purged"], ["old-1"])

        # Stats JSON
        buf = io.StringIO()
        with redirect_stdout(buf):
            ach.main(["stats", "--json"])
        st = json.loads(buf.getvalue())
        self.assertEqual(st["total_sessions"], 2)

    def test_regressions_unknown_cli_invalid_mcp_profile_and_custom_db_prune(self):
        # 1. Unknown --cli exits with code 2
        with self.assertRaises(SystemExit) as cm:
            ach.main(["sync", "--cli", "nonexistent"])
        self.assertEqual(cm.exception.code, 2)

        # 2. Invalid mcp --profile exits with code 2 cleanly
        with self.assertRaises(SystemExit) as cm2:
            ach.main(["mcp", "--profile", "../bad"])
        self.assertEqual(cm2.exception.code, 2)

        # 3. run_prune with custom db_path does not touch default HISTORY_DB
        now = time.time()
        ach.write_session({"id": "default-keep", "mtime": now - 100 * 86400, "msgs": 1, "group": "General", "title": "Keep"})
        tmp_db = os.path.join(self.test_dir, "custom_profile.db")
        ach.write_session({"id": "custom-old", "mtime": now - 100 * 86400, "msgs": 1, "group": "General", "title": "Old"}, db_path=tmp_db)

        res = lifecycle.run_prune("30d", dry_run=False, yes=True, db_path=tmp_db, now_ts=now)
        self.assertEqual(res["purged"], ["custom-old"])
        self.assertEqual(ach.read_sessions(db_path=tmp_db), [])
        self.assertEqual([s["id"] for s in ach.read_sessions(db_path=ach.HISTORY_DB)], ["default-keep"])


if __name__ == "__main__":
    unittest.main()
