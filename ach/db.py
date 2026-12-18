"""SQLite WAL + FTS5 storage engine, schema versioning, WAL-safe backup, and BM25 snippet search."""

import os
import re
import sqlite3
import time
from datetime import datetime

from . import config
from .config import get_relative_date_label, logger
from .redactor import redact_secrets

SCHEMA_VERSION = 4


def get_db_connection(db_path=None, read_only=False, encrypted=False, profile_id=None, key=None):
    """Connect to SQLite database (or fail-closed SQLCipher DB when encrypted=True)."""
    path = db_path if db_path else config.HISTORY_DB
    if encrypted:
        from . import crypto
        return crypto.open_encrypted_db(path, key=key, profile_id=profile_id)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    if read_only and os.path.exists(path):
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    else:
        conn = sqlite3.connect(path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        if not read_only:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA cache_size = -4000;")
    except Exception as exc:
        logger.debug("PRAGMA setup warning on %s: %s", path, exc)
    return conn


def create_db_backup(src_db=None, dst_db=None):
    """Create a WAL-safe SQLite snapshot using sqlite3.Connection.backup()."""
    src_path = src_db if src_db else config.HISTORY_DB
    if not os.path.exists(src_path):
        raise FileNotFoundError(f"Source database not found: {src_path}")
    if not dst_db:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        dst_db = os.path.join(os.path.dirname(os.path.abspath(src_path)), f"history_backup_{ts}.db")
    os.makedirs(os.path.dirname(os.path.abspath(dst_db)), exist_ok=True)
    src_conn = get_db_connection(src_path)
    dst_conn = sqlite3.connect(dst_db, timeout=5.0)
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()
    return dst_db


def get_schema_version(conn):
    """Return PRAGMA user_version integer for the given connection."""
    row = conn.execute("PRAGMA user_version;").fetchone()
    return int(row[0]) if row else 0


def init_db(conn=None, db_path=None):
    """Initializes tables, indices, FTS5 search table, and PRAGMA user_version migrations."""
    path = db_path if db_path else config.HISTORY_DB
    close_after = False
    if conn is None:
        conn = get_db_connection(path)
        close_after = True

    try:
        current_ver = get_schema_version(conn)
        has_sessions = bool(
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions';"
            ).fetchone()
        )
        # Pre-migration WAL-safe backup if upgrading an existing database
        if has_sessions and current_ver < SCHEMA_VERSION and os.path.exists(path):
            try:
                ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                bak_path = os.path.join(
                    os.path.dirname(os.path.abspath(path)),
                    f"history_premigration_v{current_ver}_{ts}.db",
                )
                create_db_backup(path, bak_path)
                logger.debug("Created pre-migration backup at %s", bak_path)
            except Exception as exc:
                logger.debug("Pre-migration backup skipped: %s", exc)

        with conn:
            conn.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                conversation_id TEXT PRIMARY KEY,
                timestamp TEXT NOT NULL,
                relative_time TEXT,
                title TEXT NOT NULL DEFAULT '',
                group_name TEXT NOT NULL DEFAULT '',
                workspace TEXT NOT NULL DEFAULT '',
                step_count INTEGER NOT NULL DEFAULT 0,
                last_modified_time REAL NOT NULL DEFAULT 0.0,
                cli_id TEXT NOT NULL DEFAULT 'antigravity',
                source_path TEXT NOT NULL DEFAULT '',
                original_workspace TEXT NOT NULL DEFAULT ''
            );

            """)
            existing_cols = {
                row[1] for row in conn.execute("PRAGMA table_info(sessions);").fetchall()
            }
            if "cli_id" not in existing_cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN cli_id TEXT NOT NULL DEFAULT 'antigravity';")
            if "source_path" not in existing_cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN source_path TEXT NOT NULL DEFAULT '';")
            if "original_workspace" not in existing_cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN original_workspace TEXT NOT NULL DEFAULT '';")
            conn.execute(
                "UPDATE sessions SET original_workspace = workspace WHERE original_workspace = '' AND workspace != '';"
            )
            conn.execute("CREATE TABLE IF NOT EXISTS deleted_sessions (conversation_id TEXT PRIMARY KEY, deleted_at REAL NOT NULL);")
            conn.execute("""
            CREATE TABLE IF NOT EXISTS groups (
                group_name TEXT PRIMARY KEY,
                default_workspace TEXT NOT NULL DEFAULT ''
            );
            """)
            conn.execute("""
            CREATE TABLE IF NOT EXISTS workspace_moves (
                move_id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id TEXT NOT NULL,
                conversation_id TEXT NOT NULL,
                prev_workspace TEXT NOT NULL,
                new_workspace TEXT NOT NULL,
                prev_group TEXT NOT NULL DEFAULT '',
                new_group TEXT NOT NULL DEFAULT '',
                moved_at REAL NOT NULL
            );
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_workspace_moves_batch ON workspace_moves(batch_id);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_workspace_moves_cid ON workspace_moves(conversation_id, moved_at DESC);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_mtime ON sessions(last_modified_time DESC);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_group ON sessions(group_name);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_title ON sessions(title);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_cli ON sessions(cli_id);")

            fts_exists = bool(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions_fts';"
                ).fetchone()
            )
            fts_cols = (
                {row[1] for row in conn.execute("PRAGMA table_info(sessions_fts);").fetchall()}
                if fts_exists
                else set()
            )
            if fts_exists and "cli_id" not in fts_cols:
                old_content = {}
                try:
                    for row in conn.execute("SELECT conversation_id, content FROM sessions_fts;").fetchall():
                        old_content[row[0]] = row[1] or ""
                except Exception:
                    pass
                conn.execute("DROP TABLE sessions_fts;")
                conn.execute("""
                CREATE VIRTUAL TABLE sessions_fts USING fts5(
                    conversation_id UNINDEXED,
                    cli_id,
                    title,
                    group_name,
                    workspace,
                    content,
                    tokenize = 'unicode61 remove_diacritics 2'
                );
                """)
                for srow in conn.execute(
                    "SELECT conversation_id, cli_id, title, group_name, workspace FROM sessions;"
                ).fetchall():
                    scid = srow[0]
                    scli = srow[1] or "antigravity"
                    stitle = redact_secrets(str(srow[2] or ""))
                    sgrp = srow[3] or "General"
                    sws = srow[4] or ""
                    scont = redact_secrets(str(old_content.get(scid, "")))
                    conn.execute(
                        "INSERT INTO sessions_fts(conversation_id, cli_id, title, group_name, workspace, content) VALUES (?, ?, ?, ?, ?, ?);",
                        (scid, scli, stitle, sgrp, sws, scont),
                    )
            else:
                conn.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS sessions_fts USING fts5(
                    conversation_id UNINDEXED,
                    cli_id,
                    title,
                    group_name,
                    workspace,
                    content,
                    tokenize = 'unicode61 remove_diacritics 2'
                );
                """)

            if current_ver < SCHEMA_VERSION:
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
    finally:
        if close_after:
            conn.close()


def update_fts_entry(conn, cid, title, group_name, workspace, content="", cli_id="antigravity"):
    """Atomically updates the FTS5 virtual table for a given conversation (pre-index redacted)."""
    try:
        safe_title = redact_secrets(str(title or ""))
        safe_content = redact_secrets(str(content or ""))
        safe_cli = str(cli_id or "antigravity")
        conn.execute("DELETE FROM sessions_fts WHERE conversation_id = ?;", (cid,))
        conn.execute(
            "INSERT INTO sessions_fts(conversation_id, cli_id, title, group_name, workspace, content) VALUES (?, ?, ?, ?, ?, ?);",
            (cid, safe_cli, safe_title, group_name, workspace, safe_content),
        )
    except Exception as exc:
        logger.debug("Failed to update FTS entry for %s: %s", cid, exc)




def get_group_workspace(group_name, db_path=None):
    """Return stored default_workspace for group_name if valid, else infer most common valid workspace."""
    if not group_name:
        return ""
    path = db_path if db_path else config.HISTORY_DB
    if not os.path.exists(path):
        return ""
    init_db(db_path=path)
    conn = get_db_connection(path, read_only=True)
    try:
        row = conn.execute(
            "SELECT default_workspace FROM groups WHERE group_name = ?;", (group_name,)
        ).fetchone()
        if row and row["default_workspace"] and os.path.isdir(row["default_workspace"]):
            return row["default_workspace"]
        rows = conn.execute(
            """
            SELECT workspace, COUNT(*) AS cnt
            FROM sessions
            WHERE group_name = ? AND workspace != ''
            GROUP BY workspace
            ORDER BY cnt DESC;
            """,
            (group_name,),
        ).fetchall()
        for r in rows:
            ws = r["workspace"]
            if ws and os.path.isdir(ws):
                return ws
        return ""
    except Exception:
        return ""
    finally:
        conn.close()


def set_group_workspace(group_name, workspace_path, db_path=None):
    """Validate and persist default_workspace for group_name in groups table."""
    if not group_name:
        raise ValueError("Group name cannot be empty.")
    if not workspace_path:
        raise ValueError("Workspace path cannot be empty.")
    abs_ws = os.path.abspath(os.path.expanduser(str(workspace_path).strip()))
    if not os.path.isdir(abs_ws):
        raise ValueError(f"Workspace directory does not exist: {abs_ws}")
    path = db_path if db_path else config.HISTORY_DB
    init_db(db_path=path)
    conn = get_db_connection(path)
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO groups (group_name, default_workspace)
                VALUES (?, ?)
                ON CONFLICT(group_name) DO UPDATE SET default_workspace = excluded.default_workspace;
                """,
                (group_name, abs_ws),
            )
    finally:
        conn.close()
    return abs_ws


def is_session_deleted(cid, db_path=None, conn=None):
    """Return True if conversation_id exists in deleted_sessions tombstone table."""
    path = db_path if db_path else config.HISTORY_DB
    close_after = False
    if conn is None:
        if not os.path.exists(path):
            return False
        conn = get_db_connection(path, read_only=True)
        close_after = True
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='deleted_sessions';"
        ).fetchone()
        if not row:
            return False
        match = conn.execute(
            "SELECT 1 FROM deleted_sessions WHERE conversation_id = ?;", (cid,)
        ).fetchone()
        return bool(match)
    except Exception as exc:
        logger.debug("Failed to check tombstone for %s: %s", cid, exc)
        return False
    finally:
        if close_after:
            conn.close()


def tombstone_session(cid, db_path=None, conn=None):
    """Record conversation_id in deleted_sessions tombstone table to prevent re-indexing."""
    path = db_path if db_path else config.HISTORY_DB
    close_after = False
    if conn is None:
        init_db(db_path=path)
        conn = get_db_connection(path)
        close_after = True
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS deleted_sessions (conversation_id TEXT PRIMARY KEY, deleted_at REAL NOT NULL);"
            )
            conn.execute(
                "INSERT OR REPLACE INTO deleted_sessions (conversation_id, deleted_at) VALUES (?, ?);",
                (cid, time.time()),
            )
            conn.execute("DELETE FROM sessions WHERE conversation_id = ?;", (cid,))
            conn.execute("DELETE FROM sessions_fts WHERE conversation_id = ?;", (cid,))
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            except Exception:
                pass
    except Exception as exc:
        logger.debug("Failed to tombstone session %s: %s", cid, exc)
    finally:
        if close_after:
            conn.close()


def read_sessions(db_path=None):
    """Reads all sessions from SQLite database."""
    path = db_path if db_path else config.HISTORY_DB
    if not os.path.exists(path):
        return []

    conn = get_db_connection(path)
    records = []
    try:
        cur = conn.cursor()
        rows = cur.execute("""
            SELECT conversation_id, last_modified_time, step_count, group_name, title, workspace, timestamp, relative_time, cli_id, source_path, original_workspace
            FROM sessions
            ORDER BY last_modified_time DESC;
        """).fetchall()

        for r in rows:
            records.append({
                "id": r["conversation_id"],
                "mtime": float(r["last_modified_time"] or 0.0),
                "msgs": int(r["step_count"] or 0),
                "group": r["group_name"] or "General",
                "title": r["title"] or "Untitled Chat",
                "workspace": r["workspace"] or "",
                "original_workspace": r["original_workspace"] or r["workspace"] or "",
                "timestamp": r["timestamp"] or "",
                "relative_time": r["relative_time"] or "",
                "cli_id": r["cli_id"] or "antigravity",
                "source_path": r["source_path"] or "",
            })
    except Exception as exc:
        logger.debug("Failed to read sessions from %s: %s", path, exc)
    finally:
        conn.close()
    return records


def write_session(session_dict, db_path=None):
    """Atomically writes or updates a single session in history.db."""
    path = db_path if db_path else config.HISTORY_DB
    init_db(db_path=path)
    conn = get_db_connection(path)
    try:
        cid = session_dict["id"]
        if is_session_deleted(cid, db_path=path, conn=conn):
            logger.debug("Refusing to write tombstoned/deleted session: %s", cid)
            return
        mtime = float(session_dict.get("mtime", time.time()))
        msgs = int(session_dict.get("msgs", 0))
        group = session_dict.get("group", "General")
        title = session_dict.get("title", "Untitled Chat")
        ws = session_dict.get("workspace", "")
        cli_id = session_dict.get("cli_id") or "antigravity"
        source_path = session_dict.get("source_path") or ""
        dt = datetime.fromtimestamp(mtime)
        iso_time = dt.isoformat()
        rel_label = get_relative_date_label(dt, datetime.now())
        content = session_dict.get("content", "")

        with conn:
            conn.execute("BEGIN IMMEDIATE;")
            existing = conn.execute(
                "SELECT group_name, original_workspace FROM sessions WHERE conversation_id = ?;", (cid,)
            ).fetchone()
            if existing and existing["group_name"] and existing["group_name"] != "General":
                if not group or group == "General":
                    group = existing["group_name"]
            orig_ws = (
                (existing["original_workspace"] if existing and existing["original_workspace"] else "")
                or session_dict.get("original_workspace")
                or ws
                or ""
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO sessions
                (conversation_id, timestamp, relative_time, title, group_name, workspace, step_count, last_modified_time, cli_id, source_path, original_workspace)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (cid, iso_time, rel_label, title, group, ws, msgs, mtime, cli_id, source_path, orig_ws),
            )
            update_fts_entry(conn, cid, title, group, ws, content, cli_id=cli_id)
    finally:
        conn.close()


def search_sessions_fts(query, db_path=None):
    """
    High-performance FTS5 full-text search across titles, groups, workspaces, and content.
    Returns matched records sorted by BM25 relevance score, including contextual `snippet`.
    """
    path = db_path if db_path else config.HISTORY_DB
    if not os.path.exists(path) or not query or not query.strip():
        return []

    init_db(db_path=path)
    conn = get_db_connection(path)
    records = []
    try:
        clean_q = re.sub(r"[^\w\s\*]", " ", query).strip()
        if not clean_q:
            return []

        reserved = {"AND", "OR", "NOT", "NEAR"}
        terms = []
        for t in clean_q.split():
            clean_t = t.rstrip("*")
            if not clean_t or clean_t.upper() in reserved:
                continue
            terms.append(f'"{clean_t}"*')

        if not terms:
            return []

        fts_expr = " ".join(terms)
        cur = conn.cursor()
        rows = cur.execute(
            """
            SELECT s.conversation_id, s.last_modified_time, s.step_count, s.group_name,
                   s.title, s.workspace, s.timestamp, s.relative_time, s.cli_id, s.source_path,
                   snippet(sessions_fts, 5, '[', ']', '...', 18) AS match_snippet
            FROM sessions_fts f
            JOIN sessions s ON f.conversation_id = s.conversation_id
            WHERE sessions_fts MATCH ?
            ORDER BY bm25(sessions_fts) ASC;
            """,
            (fts_expr,),
        ).fetchall()

        now = datetime.now()
        for r in rows:
            dt = datetime.fromtimestamp(float(r["last_modified_time"] or 0.0))
            records.append({
                "id": r["conversation_id"],
                "mtime": float(r["last_modified_time"] or 0.0),
                "msgs": int(r["step_count"] or 0),
                "group": r["group_name"] or "General",
                "title": r["title"] or "Untitled Chat",
                "workspace": r["workspace"] or "",
                "timestamp": r["timestamp"] or "",
                "relative_time": r["relative_time"] or "",
                "cli_id": r["cli_id"] or "antigravity",
                "source_path": r["source_path"] or "",
                "snippet": r["match_snippet"] or "",
                "dt": dt,
                "time_label": get_relative_date_label(dt, now),
                "exact_time": dt.strftime("%H:%M"),
            })
    except Exception as exc:
        logger.debug("FTS5 search fallback to LIKE for %r: %s", query, exc)
        try:
            like_pat = f"%{query.strip()}%"
            rows = conn.execute(
                """
                SELECT conversation_id, last_modified_time, step_count, group_name, title, workspace, timestamp, relative_time
                FROM sessions
                WHERE title LIKE ? OR group_name LIKE ? OR workspace LIKE ?
                ORDER BY last_modified_time DESC;
                """,
                (like_pat, like_pat, like_pat),
            ).fetchall()
            now = datetime.now()
            for r in rows:
                dt = datetime.fromtimestamp(float(r["last_modified_time"] or 0.0))
                records.append({
                    "id": r["conversation_id"],
                    "mtime": float(r["last_modified_time"] or 0.0),
                    "msgs": int(r["step_count"] or 0),
                    "group": r["group_name"] or "General",
                    "title": r["title"] or "Untitled Chat",
                    "workspace": r["workspace"] or "",
                    "timestamp": r["timestamp"] or "",
                    "relative_time": r["relative_time"] or "",
                    "snippet": "",
                    "dt": dt,
                    "time_label": get_relative_date_label(dt, now),
                    "exact_time": dt.strftime("%H:%M"),
                })
        except Exception as fallback_exc:
            logger.debug("LIKE fallback failed for %r: %s", query, fallback_exc)
    finally:
        conn.close()

    return records
