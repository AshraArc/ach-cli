"""Transcript extraction and syncing from Antigravity summaries DB and local brain logs."""

import glob
import json
import os
import sqlite3
import time
from datetime import datetime

from . import config
from .config import clean_text, get_relative_date_label, infer_workspace, load_workspaces, logger
from .db import get_db_connection, init_db, read_sessions, update_fts_entry

_LAST_BRAIN_SYNC_TS = 0.0


def extract_transcript_full_content(cid):
    """Extracts first user prompt, turn count, and concatenated textual content for FTS indexing."""
    cand_paths = [
        os.path.join(config.BRAIN_DIR, cid, ".system_generated", "logs", "transcript_full.jsonl"),
        os.path.join(config.BRAIN_DIR, cid, ".system_generated", "logs", "transcript.jsonl"),
    ]
    tpath = None
    for p in cand_paths:
        if os.path.exists(p):
            tpath = p
            break

    first_prompt = ""
    turns = 0
    contents = []

    if tpath:
        try:
            with open(tpath, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    try:
                        entry = json.loads(line)
                        t = entry.get("type")
                        content = clean_text(entry.get("content", ""))
                        if t == "USER_INPUT":
                            if content:
                                turns += 1
                                if not first_prompt:
                                    first_prompt = content
                                contents.append(content)
                        elif t in ("PLANNER_RESPONSE", "SYSTEM_MESSAGE"):
                            if content:
                                if not first_prompt and t == "SYSTEM_MESSAGE":
                                    first_prompt = content[:45]
                                contents.append(content)
                    except Exception as exc:
                        logger.debug("Skipping malformed transcript line in %s: %s", tpath, exc)
        except Exception as exc:
            logger.debug("Failed to read transcript %s: %s", tpath, exc)

    if not first_prompt:
        first_prompt = "(No user input recorded)"

    full_content = " ".join(contents)
    return first_prompt, turns, full_content


def sync_antigravity_summaries_db(conn=None):
    """Direct integration with Antigravity's conversation_summaries.db."""
    home = os.path.expanduser("~")
    cand_paths = [
        os.path.join(home, ".gemini", "antigravity-cli", "conversation_summaries.db"),
        os.path.join(home, ".config", "antigravity-cli", "conversation_summaries.db"),
    ]
    agy_db_path = None
    for p in cand_paths:
        if os.path.isfile(p):
            agy_db_path = p
            break

    if not agy_db_path:
        return 0

    close_after = False
    if conn is None:
        init_db()
        conn = get_db_connection()
        close_after = True

    synced_count = 0
    try:
        agy_conn = sqlite3.connect(agy_db_path, timeout=5.0)
        agy_conn.row_factory = sqlite3.Row
        cur_agy = agy_conn.cursor()

        cur_agy.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='conversation_summaries';")
        if not cur_agy.fetchone():
            agy_conn.close()
            return 0

        rows = cur_agy.execute("""
            SELECT conversation_id, title, group_id, workspace_uris, step_count, last_modified_time
            FROM conversation_summaries;
        """).fetchall()

        now = datetime.now()
        with conn:
            conn.execute("BEGIN IMMEDIATE;")
            cur = conn.cursor()
            existing_rows = {
                r[0]: (r[1], r[2], r[3] or 0)
                for r in cur.execute("SELECT conversation_id, last_modified_time, group_name, step_count FROM sessions;").fetchall()
            }

            deleted_ids = set()
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='deleted_sessions';").fetchone():
                deleted_ids = set(r[0] for r in conn.execute("SELECT conversation_id FROM deleted_sessions;").fetchall())

            for r in rows:
                cid = r["conversation_id"]
                if cid in deleted_ids:
                    continue
                title = r["title"] or "Untitled Chat"
                group = r["group_id"] or "General"
                ws_uris_raw = r["workspace_uris"] or "[]"
                ws = ""
                try:
                    ws_list = json.loads(ws_uris_raw)
                    if isinstance(ws_list, list) and ws_list:
                        ws = ws_list[0]
                except Exception:
                    ws = ws_uris_raw

                step_count = r["step_count"] or 0
                mtime_raw = r["last_modified_time"] or 0.0
                try:
                    mtime = float(mtime_raw)
                    if mtime > 1e11:
                        mtime /= 1000.0
                except Exception:
                    mtime = 0.0

                if cid not in existing_rows or existing_rows[cid][0] < mtime or existing_rows[cid][2] != step_count:
                    if cid in existing_rows and existing_rows[cid][1] and existing_rows[cid][1] != "General":
                        group = existing_rows[cid][1]

                    dt = datetime.fromtimestamp(mtime) if mtime > 0 else now
                    iso_time = dt.isoformat()
                    rel_label = get_relative_date_label(dt, now)
                    _, _, content = extract_transcript_full_content(cid)

                    cur.execute(
                        """
                        INSERT OR REPLACE INTO sessions
                        (conversation_id, timestamp, relative_time, title, group_name, workspace, step_count, last_modified_time)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (cid, iso_time, rel_label, title, group, ws, step_count, mtime),
                    )
                    update_fts_entry(conn, cid, title, group, ws, content)
                    synced_count += 1

        agy_conn.close()
    except Exception as exc:
        logger.debug("Error syncing conversation_summaries.db: %s", exc)
    finally:
        if close_after:
            conn.close()

    return synced_count


def sync_active_sessions_to_db(conn=None, force=False):
    """Scans the local brain directory for active sessions (throttled to 30s unless force=True)."""
    global _LAST_BRAIN_SYNC_TS
    now_ts = time.time()
    if not force and (now_ts - _LAST_BRAIN_SYNC_TS < 30.0):
        return

    cand_transcripts = glob.glob(os.path.join(config.BRAIN_DIR, "*", ".system_generated", "logs", "transcript*.jsonl"))
    if not cand_transcripts:
        _LAST_BRAIN_SYNC_TS = now_ts
        return

    cid_files = {}
    for fpath in cand_transcripts:
        cid = fpath.split(os.sep)[-4]
        if cid not in cid_files or "transcript_full" in fpath:
            cid_files[cid] = fpath

    close_after = False
    if conn is None:
        init_db()
        conn = get_db_connection()
        close_after = True

    try:
        now = datetime.now()
        workspaces = load_workspaces()
        with conn:
            conn.execute("BEGIN IMMEDIATE;")
            cur = conn.cursor()
            existing_rows = {
                r[0]: (r[1], r[2], r[3])
                for r in cur.execute("SELECT conversation_id, last_modified_time, group_name, title FROM sessions;").fetchall()
            }

            deleted_ids = set()
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='deleted_sessions';").fetchone():
                deleted_ids = set(r[0] for r in conn.execute("SELECT conversation_id FROM deleted_sessions;").fetchall())

            for cid, fpath in cid_files.items():
                if cid in deleted_ids:
                    continue
                mtime = os.path.getmtime(fpath)
                existing = existing_rows.get(cid)

                if not existing or existing[0] < mtime:
                    prompt, turns, content = extract_transcript_full_content(cid)
                    existing_title = existing[2] if existing and existing[2] and existing[2] != "Untitled Chat" else None
                    title = existing_title or (prompt[:45] + ("..." if len(prompt) > 45 else ""))
                    group = existing[1] if existing and existing[1] else "General"
                    ws = workspaces.get(cid) or infer_workspace(cid) or ""
                    dt = datetime.fromtimestamp(mtime)
                    iso_time = dt.isoformat()
                    rel_label = get_relative_date_label(dt, now)

                    cur.execute(
                        """
                        INSERT OR REPLACE INTO sessions
                        (conversation_id, timestamp, relative_time, title, group_name, workspace, step_count, last_modified_time)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (cid, iso_time, rel_label, title, group, ws, turns, mtime),
                    )
                    update_fts_entry(conn, cid, title, group, ws, content)
        _LAST_BRAIN_SYNC_TS = now_ts
    except Exception as exc:
        logger.debug("Error syncing active brain sessions: %s", exc)
    finally:
        if close_after:
            conn.close()


_AUTO_SYNCED_DBS = set()


def get_all_chats():
    init_db()
    sync_antigravity_summaries_db()
    sync_active_sessions_to_db()

    records = read_sessions()
    if not records and os.environ.get("ACH_NO_AUTO_SYNC") != "1":
        db_key = os.path.abspath(config.HISTORY_DB)
        if db_key not in _AUTO_SYNCED_DBS:
            _AUTO_SYNCED_DBS.add(db_key)
            try:
                from .lifecycle import sync_adapters

                res = sync_adapters()
                if res.get("synced", 0) > 0:
                    records = read_sessions()
            except Exception:
                pass
    now = datetime.now()

    for c in records:
        dt = datetime.fromtimestamp(c["mtime"]) if c["mtime"] > 0 else now
        c["dt"] = dt
        c["time_label"] = get_relative_date_label(dt, now)
        c["exact_time"] = dt.strftime("%H:%M")

    records.sort(key=lambda x: x["mtime"], reverse=True)
    return records
