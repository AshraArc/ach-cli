import os
import sqlite3
import tempfile
import time
import unittest

from ach import db, ops, sync

class TestTombstoneDeletion(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="ach_tombstone_test_")
        self.db_path = os.path.join(self.temp_dir, "history.db")
        db.init_db(db_path=self.db_path)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_deleted_session_tombstoned_and_not_recreated(self):
        cid = "cid-tombstone-001"
        sdict = {
            "id": cid,
            "title": "Persistent Chat",
            "group": "General",
            "workspace": "/tmp/ws",
            "mtime": time.time(),
            "msgs": 5,
        }
        db.write_session(sdict, db_path=self.db_path)
        sessions_before = db.read_sessions(db_path=self.db_path)
        self.assertEqual(len(sessions_before), 1)
        self.assertEqual(sessions_before[0]["id"], cid)

        # Delete / tombstone session
        db.tombstone_session(cid, db_path=self.db_path)
        sessions_after = db.read_sessions(db_path=self.db_path)
        self.assertEqual(len(sessions_after), 0)

        # Check tombstone exists
        self.assertTrue(db.is_session_deleted(cid, db_path=self.db_path))

        # Attempt to re-write deleted session
        db.write_session(sdict, db_path=self.db_path)
        sessions_recheck = db.read_sessions(db_path=self.db_path)
        self.assertEqual(len(sessions_recheck), 0)

if __name__ == "__main__":
    unittest.main()
