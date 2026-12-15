import time
"""Core session operations: deletion, transplanting, export, titling, grouping, and exec handoff."""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime

from . import config
from .config import (
    detect_cli_command,
    get_all_data_dirs,
    logger,
    resolve_workspace,
    sanitize_markdown,
    save_workspace,
)
from .db import get_db_connection, init_db, search_sessions_fts, update_fts_entry
from .locking import FileLock
from .sync import extract_transcript_full_content, get_all_chats

_VALID_CID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")


def render_terminal_table(chats, limit=None):
    if not chats:
        print("No recorded chat sessions found.")
        return

    try:
        term_width = max(60, min(140, shutil.get_terminal_size((80, 24)).columns))
    except Exception:
        term_width = 78

    displayed = chats if limit is None else chats[:limit]

    avail = term_width - 41
    if avail >= 36:
        ws_width = max(12, min(22, avail // 3))
        title_width = avail - ws_width
    else:
        ws_width = 0
        title_width = max(20, avail)

    divider = "-" * term_width
    print(divider)
    if ws_width > 0:
        header = f"{'#':<4} {'Period':<12} {'Time':<7} {'Group':<12} {'Msgs':<6} {'Workspace':<{ws_width}} {'Title':<{title_width}}"
    else:
        header = f"{'#':<4} {'Period':<12} {'Time':<7} {'Group':<12} {'Msgs':<6} {'Title':<{title_width}}"
    print(header)
    print(divider)

    for idx, c in enumerate(displayed, 1):
        num_str = f"{idx:<4}"
        period = (c.get("time_label", "") or "")[:11]
        time_str = (c.get("exact_time", "") or "")[:6]
        group_raw = str(c.get("group", "General") or "General")
        group = (group_raw[:9] + "...") if len(group_raw) > 12 else group_raw
        msgs = str(c.get("msgs", 0))

        raw_title = str(c.get("title", "Untitled")).replace("\r", " ").replace("\n", " ").strip()
        title = (raw_title[: title_width - 3] + "...") if len(raw_title) > title_width else raw_title

        if ws_width > 0:
            raw_ws = str(c.get("workspace", "") or "")
            ws_base = os.path.basename(raw_ws.rstrip("/\\")) if raw_ws else "-"
            ws = (ws_base[: ws_width - 3] + "...") if len(ws_base) > ws_width else ws_base
            row = f"{num_str} {period:<12} {time_str:<7} {group:<12} {msgs:<6} {ws:<{ws_width}} {title:<{title_width}}"
        else:
            row = f"{num_str} {period:<12} {time_str:<7} {group:<12} {msgs:<6} {title:<{title_width}}"

        print(row)

    print(divider)
    if limit is not None and len(chats) > limit:
        print(f"Showing {limit} of {len(chats)} sessions. To see all, run with --all.")


def set_chat_title(cid, new_title):
    if not cid or not new_title:
        return
    sanitized_title = str(new_title).replace("\t", " ").replace("\n", " ").replace("\r", " ").strip()
    if not sanitized_title:
        return

    init_db()
    with FileLock(config.LOCK_FILE):
        conn = get_db_connection()
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE;")
                conn.execute("UPDATE sessions SET title = ? WHERE conversation_id = ?;", (sanitized_title, cid))
                conn.execute("UPDATE sessions_fts SET title = ? WHERE conversation_id = ?;", (sanitized_title, cid))
        finally:
            conn.close()

    print(f"✔ Abstracted title saved: '{sanitized_title}'")


def smart_group(group_name, ids=None, query=None, max_age_seconds=None):
    if not group_name:
        return
    sanitized_group = str(group_name).replace("\t", " ").replace("\n", " ").replace("\r", " ").strip()
    if not sanitized_group:
        return
    chats = get_all_chats()
    now_ts = datetime.now().timestamp()
    matching_ids = set()

    for c in chats:
        match = True
        if max_age_seconds is not None and (now_ts - c["mtime"]) > max_age_seconds:
            match = False
        if query and (query.lower() not in c["title"].lower() and query.lower() not in c["group"].lower()):
            match = False
        if ids and c["id"] not in ids:
            match = False
        if match:
            matching_ids.add(c["id"])

    if not matching_ids:
        print(f"No chats matched criteria for group '{sanitized_group}'.")
        return

    init_db()
    with FileLock(config.LOCK_FILE):
        conn = get_db_connection()
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE;")
                for cid in matching_ids:
                    conn.execute("UPDATE sessions SET group_name = ? WHERE conversation_id = ?;", (sanitized_group, cid))
                    conn.execute("UPDATE sessions_fts SET group_name = ? WHERE conversation_id = ?;", (sanitized_group, cid))
        finally:
            conn.close()

    print(f"✔ Successfully assigned {len(matching_ids)} session(s) to group '{sanitized_group}'.")


def validate_conversation_id(cid):
    """Return True if cid is a safe, well-formed conversation identifier."""
    if not isinstance(cid, str) or not cid:
        return False
    return bool(_VALID_CID_RE.fullmatch(cid))


def get_active_conversation_id():
    """Return the currently active conversation ID from the environment, if any."""
    for env_var in ("AGY_CONVERSATION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CONVERSATION_ID"):
        val = os.environ.get(env_var, "").strip()
        if val and validate_conversation_id(val):
            return val
    return None


def _is_strictly_within(target_path, base_dir):
    try:
        real_base = os.path.realpath(base_dir)
        real_target = os.path.realpath(target_path)
        return os.path.commonpath([real_base, real_target]) == real_base and real_target != real_base
    except (ValueError, OSError):
        return False


def _is_parent_within(target_path, base_dir):
    try:
        real_base = os.path.realpath(base_dir)
        real_parent = os.path.realpath(os.path.dirname(os.path.abspath(target_path)))
        return os.path.commonpath([real_base, real_parent]) == real_base
    except (ValueError, OSError):
        return False


def _safe_remove_file(path, base_dir, warnings):
    if not os.path.lexists(path):
        return False
    if os.path.islink(path):
        if not _is_parent_within(path, base_dir):
            warnings.append(f"Refused to unlink symlink outside target directory: {path}")
            return False
        try:
            os.unlink(path)
            return True
        except FileNotFoundError:
            return False
        except OSError as exc:
            warnings.append(f"Failed to unlink {path}: {exc}")
            return False

    if not _is_strictly_within(path, base_dir):
        warnings.append(f"Refused to remove file outside target directory: {path}")
        return False
    try:
        os.remove(path)
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        warnings.append(f"Failed to remove {path}: {exc}")
        return False


def _safe_remove_tree(path, base_dir, warnings):
    if not os.path.lexists(path):
        return False
    if os.path.islink(path):
        return _safe_remove_file(path, base_dir, warnings)
    if not _is_strictly_within(path, base_dir):
        warnings.append(f"Refused to remove directory outside target directory: {path}")
        return False
    if not os.path.isdir(path):
        return _safe_remove_file(path, base_dir, warnings)

    tree_errors = []

    def _on_error(_func, err_path, exc_info):
        exc = exc_info[1] if isinstance(exc_info, tuple) else exc_info
        if isinstance(exc, FileNotFoundError):
            return
        tree_errors.append(f"Failed to remove {err_path}: {exc}")

    try:
        shutil.rmtree(path, onerror=_on_error)
    except FileNotFoundError:
        return False
    except OSError as exc:
        tree_errors.append(f"Failed to remove {path}: {exc}")

    warnings.extend(tree_errors)
    return not tree_errors


def purge_chats_from_all_storage(cids, *, agy_cli_dir=None, brain_dir=None, force=False, return_report=False):
    """Completely and safely purges sessions across all Antigravity CLI storage layers."""
    report = {
        "purged": [],
        "skipped": [],
        "invalid": [],
        "warnings": [],
    }
    if not cids:
        return report if return_report else 0

    active_cid = None if force else get_active_conversation_id()
    valid_cids = []
    seen = set()
    for cid in cids:
        if not validate_conversation_id(cid):
            report["invalid"].append(cid)
            report["warnings"].append(f"Rejected invalid conversation ID: {cid!r}")
            continue
        if cid in seen:
            continue
        seen.add(cid)
        if active_cid and cid == active_cid:
            report["skipped"].append(cid)
            report["warnings"].append(f"Skipped active session: {cid}")
            continue
        valid_cids.append(cid)

    if not valid_cids:
        return report if return_report else 0

    home = os.path.expanduser("~")
    cli_dir = agy_cli_dir or os.path.join(home, ".gemini", "antigravity-cli")
    target_brain_dir = brain_dir or config.BRAIN_DIR
    conv_dir = os.path.join(cli_dir, "conversations")
    annot_dir = os.path.join(cli_dir, "annotations")
    warnings = report["warnings"]

    conv_entries = []
    if os.path.isdir(conv_dir):
        try:
            conv_entries = os.listdir(conv_dir)
        except OSError as exc:
            warnings.append(f"Failed to list conversations directory {conv_dir}: {exc}")

    for cid in valid_cids:
        folder = os.path.join(target_brain_dir, cid)
        _safe_remove_tree(folder, target_brain_dir, warnings)

        prefix = f"{cid}."
        for entry in conv_entries:
            if entry == cid or entry.startswith(prefix):
                _safe_remove_file(os.path.join(conv_dir, entry), conv_dir, warnings)

        annot_path = os.path.join(annot_dir, f"{cid}.pbtxt")
        _safe_remove_file(annot_path, annot_dir, warnings)

    sum_db = os.path.join(cli_dir, "conversation_summaries.db")
    if os.path.exists(sum_db):
        conn = None
        try:
            conn = sqlite3.connect(sum_db, timeout=5.0)
            cur = conn.cursor()
            cur.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view');")
            tables = {row[0] for row in cur.fetchall()}

            for cid in valid_cids:
                if "conversation_summaries" in tables:
                    try:
                        cur.execute("DELETE FROM conversation_summaries WHERE conversation_id = ?;", (cid,))
                    except Exception as exc:
                        warnings.append(f"Failed to delete {cid} from conversation_summaries: {exc}")
                if "conversations_fts" in tables:
                    try:
                        cur.execute("DELETE FROM conversations_fts WHERE conversation_id = ?;", (cid,))
                    except Exception as exc:
                        warnings.append(f"Failed to delete {cid} from conversations_fts: {exc}")
                if "conversation_parents" in tables:
                    try:
                        cur.execute("DELETE FROM conversation_parents WHERE conversation_id = ? OR parent_id = ?;", (cid, cid))
                    except Exception as exc:
                        warnings.append(f"Failed to delete {cid} from conversation_parents: {exc}")

            conn.commit()
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            except Exception:
                pass
        except Exception as exc:
            warnings.append(f"Failed to update {sum_db}: {exc}")
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    all_dirs = get_all_data_dirs()
    for d in all_dirs:
        db_file = os.path.join(d, "history.db")
        if os.path.exists(db_file):
            conn_h = None
            try:
                conn_h = get_db_connection(db_file)
                with conn_h:
                    conn_h.execute("BEGIN IMMEDIATE;")
                    cur_h = conn_h.cursor()
                    cur_h.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view');")
                    t_names = {row[0] for row in cur_h.fetchall()}
                    cur_h.execute("CREATE TABLE IF NOT EXISTS deleted_sessions (conversation_id TEXT PRIMARY KEY, deleted_at REAL NOT NULL);")
                    for cid in valid_cids:
                        cur_h.execute("INSERT OR REPLACE INTO deleted_sessions (conversation_id, deleted_at) VALUES (?, ?);", (cid, time.time()))
                        if "sessions" in t_names:
                            cur_h.execute("DELETE FROM sessions WHERE conversation_id = ?;", (cid,))
                        if "sessions_fts" in t_names:
                            cur_h.execute("DELETE FROM sessions_fts WHERE conversation_id = ?;", (cid,))
                    try:
                        conn_h.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                    except Exception:
                        pass
            except Exception as exc:
                warnings.append(f"Failed to update {db_file}: {exc}")
            finally:
                if conn_h is not None:
                    try:
                        conn_h.close()
                    except Exception:
                        pass

        ws_path = os.path.join(d, "workspaces.json")
        if os.path.exists(ws_path):
            try:
                with open(ws_path, "r", encoding="utf-8") as f:
                    ws_data = json.load(f)
                if isinstance(ws_data, dict):
                    modified = False
                    for cid in valid_cids:
                        if cid in ws_data:
                            del ws_data[cid]
                            modified = True
                    if modified:
                        tmp_ws = ws_path + ".tmp"
                        with open(tmp_ws, "w", encoding="utf-8") as f:
                            json.dump(ws_data, f, indent=1)
                        os.replace(tmp_ws, ws_path)
            except Exception as exc:
                warnings.append(f"Failed to update {ws_path}: {exc}")

    report["purged"] = valid_cids
    return report if return_report else len(valid_cids)


def transplant_conversations(cids, new_workspace, target_db_path=None):
    """Transplants conversations across directories/workspaces."""
    if not cids:
        return 0, None
    if not new_workspace:
        raise ValueError("Target workspace path cannot be empty.")

    abs_ws = os.path.abspath(os.path.expanduser(str(new_workspace).strip()))
    if not os.path.isdir(abs_ws):
        raise ValueError(f"Target workspace directory does not exist: {abs_ws}")

    cid_list = list(cids)
    ws_uri_json = json.dumps(["file://" + abs_ws])

    home = os.path.expanduser("~")
    sum_db_candidates = []
    if target_db_path:
        sum_db_candidates.append(target_db_path)
    if os.environ.get("AGY_SUMMARIES_DB"):
        sum_db_candidates.append(os.environ.get("AGY_SUMMARIES_DB"))
    sum_db_candidates.extend([
        os.path.join(home, ".gemini", "antigravity-cli", "conversation_summaries.db"),
        os.path.join(home, ".config", "antigravity-cli", "conversation_summaries.db"),
    ])
    for sdb in sum_db_candidates:
        if os.path.isfile(sdb):
            try:
                conn_sum = sqlite3.connect(sdb, timeout=5.0)
                cur_sum = conn_sum.cursor()
                cur_sum.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view');")
                tables = {row[0] for row in cur_sum.fetchall()}
                with conn_sum:
                    for cid in cid_list:
                        if "conversation_summaries" in tables:
                            try:
                                cur_sum.execute(
                                    "UPDATE conversation_summaries SET workspace_uris = ? WHERE conversation_id = ?;",
                                    (ws_uri_json, cid),
                                )
                            except Exception as exc:
                                logger.debug("Transplant summaries update failed: %s", exc)
                        if "conversations_fts" in tables:
                            try:
                                cur_sum.execute(
                                    "UPDATE conversations_fts SET workspace = ? WHERE conversation_id = ?;",
                                    (abs_ws, cid),
                                )
                            except Exception as exc:
                                logger.debug("Transplant conversations_fts update failed: %s", exc)
                conn_sum.close()
            except Exception as exc:
                logger.debug("Transplant summaries DB open failed: %s", exc)

    all_dirs = get_all_data_dirs()
    for d in all_dirs:
        hdb = os.path.join(d, "history.db")
        if os.path.exists(hdb):
            try:
                conn_h = get_db_connection(hdb)
                with conn_h:
                    conn_h.execute("BEGIN IMMEDIATE;")
                    cur_h = conn_h.cursor()
                    cur_h.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view');")
                    t_names = {row[0] for row in cur_h.fetchall()}
                    for cid in cid_list:
                        if "sessions" in t_names:
                            cur_h.execute(
                                "UPDATE sessions SET workspace = ? WHERE conversation_id = ?;",
                                (abs_ws, cid),
                            )
                        if "sessions_fts" in t_names:
                            row = cur_h.execute(
                                "SELECT title, group_name FROM sessions WHERE conversation_id = ?;",
                                (cid,),
                            ).fetchone()
                            t = row["title"] if row else ""
                            g = row["group_name"] if row else ""
                            _, _, content = extract_transcript_full_content(cid)
                            update_fts_entry(conn_h, cid, t, g, abs_ws, content)
                conn_h.close()
            except Exception as exc:
                logger.debug("Transplant history.db update failed: %s", exc)

    for cid in cid_list:
        save_workspace(cid, abs_ws)

    return len(cid_list), abs_ws


def do_export_chats(targets):
    if not targets:
        print("No chats to export.")
        return 0, ""

    export_dir = os.path.abspath(os.path.join(config.DATA_DIR, "..", "exported_chats"))
    os.makedirs(export_dir, exist_ok=True)

    exported_count = 0
    for c in targets:
        cid = c["id"]
        cand_paths = [
            os.path.join(config.BRAIN_DIR, cid, ".system_generated", "logs", "transcript.jsonl"),
            os.path.join(config.BRAIN_DIR, cid, ".system_generated", "logs", "transcript_full.jsonl"),
        ]
        tpath = None
        for p in cand_paths:
            if os.path.exists(p):
                tpath = p
                break

        clean_slug = re.sub(r"[^\w\-_\. ]", "_", c["title"]).strip().replace(" ", "_")[:35]
        if not clean_slug:
            clean_slug = "chat"
        time_part = c.get("exact_time", "").replace(":", "") if c.get("exact_time") else "0000"
        md_filename = f"{time_part}_{clean_slug}_{cid[:6]}.md"
        out_path = os.path.abspath(os.path.join(export_dir, md_filename))

        try:
            if os.path.commonpath([export_dir, out_path]) != export_dir:
                continue
        except Exception:
            continue

        md_lines = [
            f"# {c['title']}\n",
            f"- **Session ID**: `{cid}`",
            f"- **Group**: {c['group']}",
            f"- **Date**: {c['time_label']} at {c['exact_time']}",
            f"- **Messages Recorded**: {c['msgs']}\n",
            "---\n\n",
        ]

        if tpath:
            try:
                with open(tpath, "r", encoding="utf-8", errors="ignore") as f:
                    turn = 1
                    for line in f:
                        try:
                            entry = json.loads(line)
                            t = entry.get("type")
                            content = entry.get("content", "")
                            cleaned = sanitize_markdown(content)

                            if t == "USER_INPUT" and cleaned:
                                md_lines.append(f"### Turn {turn} (User)\n\n{cleaned}\n\n")
                                turn += 1
                            elif t == "PLANNER_RESPONSE" and cleaned:
                                md_lines.append(f"**Assistant**:\n\n{cleaned}\n\n")
                        except Exception:
                            pass
            except Exception as e:
                md_lines.append(f"*(Error parsing transcript: {e})*\n")
        else:
            md_lines.append("*(Transcript file not found on disk for this sandbox)*\n")

        with open(out_path, "w", encoding="utf-8") as f:
            f.writelines(md_lines)
        exported_count += 1

    return exported_count, export_dir


def _exec_cli(argv):
    """Clean process hand-off for any CLI: os.execvp on POSIX, subprocess.run on Windows."""
    if not argv:
        return
    binary = argv[0]
    resolved_bin = binary if os.path.isabs(binary) and os.path.exists(binary) else shutil.which(binary)
    if not resolved_bin:
        print(f"CLI binary '{binary}' not found in PATH.")
        print(f"Command that would have been executed: {' '.join(argv)}")
        sys.exit(127)
    if sys.platform != "win32" and hasattr(os, "execvp"):
        try:
            os.execvp(resolved_bin, [resolved_bin] + list(argv[1:]))
        except Exception:
            pass
    try:
        res = subprocess.run([resolved_bin] + list(argv[1:]))
        rc = res.returncode
    except FileNotFoundError:
        print(f"CLI binary '{binary}' not found in PATH.")
        print(f"Command that would have been executed: {' '.join(argv)}")
        rc = 127
    sys.exit(rc or 0)


def _exec_agy(extra_args):
    """Clean process hand-off for Antigravity CLI."""
    cli_cmd = detect_cli_command()
    _exec_cli(cli_cmd.split() + list(extra_args))


def search_chats_cli(query):
    matched = search_sessions_fts(query)
    if not matched:
        chats = get_all_chats()
        q = query.lower()
        matched = [
            c for c in chats
            if q in c["title"].lower() or q in c["group"].lower() or q in c["time_label"].lower()
        ]
    print(f"Found {len(matched)} chat(s) matching '{query}':")
    render_terminal_table(matched)
    return matched


def resume_chat(cid, cli_id=None, workspace=None):
    from .adapters import NormalizedSession, get_adapter
    from .db import read_sessions

    record = None
    if cli_id is None or workspace is None:
        for s in read_sessions():
            if s.get("id") == cid:
                record = s
                break

    eff_cli = cli_id or (record.get("cli_id") if record else None) or "antigravity"
    ws = workspace or (record.get("workspace") if record else None) or resolve_workspace(cid)
    if not ws:
        from .tui import get_prompt_input

        print("\nOriginal folder of this chat is unknown.")
        try:
            ans = get_prompt_input(f"Folder to resume in [{os.getcwd()}] (Esc/q to cancel): ").strip()
        except (EOFError, KeyboardInterrupt):
            ans = "esc"
        if ans.lower() in ("esc", "q", "quit", "cancel"):
            print("Cancelled.")
            return False
        ws = os.path.expanduser(ans) if ans else os.getcwd()
        if not os.path.isdir(ws):
            print(f"Not a folder: {ws}")
            return False
        save_workspace(cid, ws)
    try:
        os.chdir(ws)
    except OSError as e:
        print(f"Cannot enter {ws}: {e}")
        return False
    sys.stdout.write("\033[H\033[2J\033[3J")
    sys.stdout.flush()
    print(f"Resuming in {ws} ...")

    adapter = get_adapter(eff_cli)
    if adapter is not None and adapter.capabilities.can_resume:
        sess = NormalizedSession(
            uid=f"{adapter.cli_id}:{cid}",
            cli_id=adapter.cli_id,
            native_id=cid,
            profile_id="default",
            title=(record.get("title") if record else "") or "",
            workspace_path=ws,
            source_path=(record.get("source_path") if record else "") or "",
        )
        cmd = adapter.resume_cmd(sess)
        if cmd:
            _exec_cli(cmd)
            return True
    _exec_agy(["--conversation", cid])
    return True
