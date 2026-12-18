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
    agy_brain_env = os.environ.get("AGY_BRAIN_DIR", "").strip()
    if agy_brain_env:
        cand_paths = [
            os.path.join(os.path.dirname(os.path.abspath(os.path.expanduser(agy_brain_env))), "conversation_summaries.db"),
        ]
    else:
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
                r[0]: (r[1], r[2], r[3], r[4])
                for r in cur.execute("SELECT conversation_id, last_modified_time, group_name, title, original_workspace FROM sessions;").fetchall()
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
                    orig_ws = (existing[3] if existing and existing[3] else "") or ws
                    dt = datetime.fromtimestamp(mtime)
                    iso_time = dt.isoformat()
                    rel_label = get_relative_date_label(dt, now)

                    cur.execute(
                        """
                        INSERT OR REPLACE INTO sessions
                        (conversation_id, timestamp, relative_time, title, group_name, workspace, step_count, last_modified_time, cli_id, source_path, original_workspace)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (cid, iso_time, rel_label, title, group, ws, turns, mtime, "antigravity", fpath or "", orig_ws),
                    )
                    update_fts_entry(conn, cid, title, group, ws, content, cli_id="antigravity")
        _LAST_BRAIN_SYNC_TS = now_ts
    except Exception as exc:
        logger.debug("Error syncing active brain sessions: %s", exc)
    finally:
        if close_after:
            conn.close()


_LAST_ADAPTER_SYNC_TS = {}


def sync_adapters_incremental(db_path=None, force=False, throttle_seconds=10.0):
    """Lightweight mtime-aware incremental sync across non-Antigravity adapters."""
    if os.environ.get("ACH_NO_AUTO_SYNC") == "1":
        return 0
    target_db = db_path or config.HISTORY_DB
    db_key = os.path.abspath(target_db)
    now_ts = time.time()
    last_ts = _LAST_ADAPTER_SYNC_TS.get(db_key, 0.0)
    if not force and (now_ts - last_ts) < throttle_seconds:
        return 0
    _LAST_ADAPTER_SYNC_TS[db_key] = now_ts

    try:
        from .adapters import list_adapters
        from .db import write_session
        from .redactor import redact_secrets

        existing_mtimes = {}
        for s in read_sessions(db_path=target_db):
            sp = s.get("source_path") or ""
            if sp:
                existing_mtimes[os.path.abspath(sp)] = float(s.get("mtime", 0.0))

        synced = 0
        for adapter in list_adapters():
            if adapter.cli_id == "antigravity":
                continue
            try:
                sources = adapter.detect_sources()
            except Exception:
                continue
            for src in sources:
                try:
                    abs_src = os.path.abspath(src)
                    src_mtime = os.path.getmtime(src)
                    prev_mtime = existing_mtimes.get(abs_src)
                    if prev_mtime is not None and abs(src_mtime - prev_mtime) < 1.0:
                        continue
                    sess = adapter.parse(src)
                    if not sess:
                        continue
                    write_session(
                        {
                            "id": sess.native_id,
                            "mtime": sess.updated_at or sess.source_mtime or src_mtime,
                            "msgs": sess.turn_count,
                            "group": os.path.basename(sess.workspace_path) if sess.workspace_path else "General",
                            "title": redact_secrets(sess.title),
                            "workspace": sess.workspace_path,
                            "cli_id": sess.cli_id,
                            "source_path": sess.source_path,
                            "content": redact_secrets(sess.full_text()),
                        },
                        db_path=target_db,
                    )
                    synced += 1
                except Exception:
                    continue
        return synced
    except Exception:
        return 0


def get_all_chats():
    init_db()
    sync_antigravity_summaries_db()
    sync_active_sessions_to_db()
    sync_adapters_incremental()

    records = read_sessions()
    now = datetime.now()

    for c in records:
        dt = datetime.fromtimestamp(c["mtime"]) if c["mtime"] > 0 else now
        c["dt"] = dt
        c["time_label"] = get_relative_date_label(dt, now)
        c["exact_time"] = dt.strftime("%H:%M")

    records.sort(key=lambda x: x["mtime"], reverse=True)
    return records
