"""Lifecycle commands for Ach! v3: sync, init, doctor, backup, reindex, prune, stats."""

import os
import re
import sqlite3
import stat
import sys
import time
from typing import Any, Dict, List, Optional

from . import config
from .adapters import get_adapter, list_adapters
from .config import logger
from .crypto import is_keyring_available, is_sqlcipher_available
from .db import create_db_backup, get_db_connection, init_db, read_sessions, write_session
from .locking import FileLock
from .ops import get_active_conversation_id, purge_chats_from_all_storage
from .profiles import get_profiles_config_path, load_profiles_toml, private_umask
from .redactor import redact_secrets
from .watcher import is_watchdog_available

_DURATION_RE = re.compile(r"\A(\d+)\s*([dw])\Z", re.IGNORECASE)


def sync_adapters(
    cli_filter: Optional[str] = None,
    db_path: Optional[str] = None,
    profile: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run registered multi-CLI adapters, redact secrets, and upsert into history.db."""
    target_db = db_path or config.HISTORY_DB
    init_db(db_path=target_db)
    profile_id = (profile or {}).get("id", "default")

    norm_filter = cli_filter.strip() if isinstance(cli_filter, str) else ""
    if norm_filter and norm_filter.lower() != "all":
        adapter = get_adapter(norm_filter)
        if adapter is None:
            valid = ", ".join(a.cli_id for a in list_adapters())
            raise ValueError(f"Unknown CLI adapter {cli_filter!r}. Valid adapters: {valid}")
        adapters = [adapter]
    else:
        adapters = list_adapters()

    synced = 0
    per_adapter: Dict[str, int] = {}
    errors: List[str] = []
    for adapter in adapters:
        adapter_synced = 0
        try:
            sources = adapter.detect_sources(profile=profile)
            for src in sources:
                try:
                    sess = adapter.parse(src, profile_id=profile_id)
                    if not sess:
                        continue
                    write_session(
                        {
                            "id": sess.native_id,
                            "mtime": sess.updated_at or sess.source_mtime or time.time(),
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
                    adapter_synced += 1
                except Exception as exc:
                    msg = f"{adapter.cli_id} failed on {src}: {exc}"
                    logger.warning(msg)
                    errors.append(msg)
        except Exception as exc:
            msg = f"{adapter.cli_id} detect_sources failed: {exc}"
            logger.warning(msg)
            errors.append(msg)
        if adapter_synced > 0:
            per_adapter[adapter.cli_id] = adapter_synced

    return {
        "synced": synced,
        "adapters_run": [a.cli_id for a in adapters],
        "per_adapter": per_adapter,
        "errors": errors,
    }


def detect_installed_clis() -> List[str]:
    """Auto-detect installed AI CLI history locations on this machine."""
    home = os.path.expanduser("~")
    detected: List[str] = []
    checks = [
        ("antigravity", os.path.join(home, ".gemini", "antigravity-cli")),
        ("claude-code", os.path.join(home, ".claude")),
        ("codex", os.path.join(home, ".codex")),
        ("gemini-cli", os.path.join(home, ".gemini", "tmp")),
        ("aider", os.path.join(os.getcwd(), ".aider.chat.history.md")),
    ]
    for name, path in checks:
        if os.path.exists(path):
            detected.append(name)
    return detected


def run_init(config_path: Optional[str] = None, force: bool = False) -> Dict[str, Any]:
    """Scaffold profiles.toml (schema_version = 1, 0o600 perms) without overwriting unless force=True."""
    target = config_path or get_profiles_config_path()
    detected = detect_installed_clis()

    if os.path.exists(target) and not force:
        return {"created": False, "path": target, "detected_clis": detected, "reason": "already_exists"}

    parent = os.path.dirname(os.path.abspath(target))
    with private_umask():
        os.makedirs(parent, mode=0o700, exist_ok=True)
        content = (
            "schema_version = 1\n\n"
            "[profiles.default]\n"
            'root_paths = ["~/**"]\n'
            "isolated = false\n"
            "encrypted = false\n"
            'sync = "disabled"\n'
        )
        with open(target, "w", encoding="utf-8") as fh:
            fh.write(content)
        if os.name == "posix":
            os.chmod(target, 0o600)

    from .skills import install_skills

    skill_res = install_skills()
    return {
        "created": True,
        "path": target,
        "detected_clis": detected,
        "skills_installed": skill_res.get("installed", []),
    }


def run_doctor(db_path: Optional[str] = None, profiles_path: Optional[str] = None) -> Dict[str, Any]:
    """Run diagnostics on Python, SQLite WAL/FTS5, profiles.toml perms, DB integrity, adapters, and extras."""
    target_db = db_path or config.HISTORY_DB
    prof_path = profiles_path or get_profiles_config_path()

    # Check SQLite WAL + FTS5 capability
    wal_ok = False
    fts5_ok = False
    db_integrity = "missing"
    try:
        mem = sqlite3.connect(":memory:")
        mem.execute("CREATE VIRTUAL TABLE _t USING fts5(x);")
        fts5_ok = True
        mem.close()
    except Exception:
        fts5_ok = False

    if os.path.isfile(target_db):
        try:
            with open(target_db, "rb") as fh:
                magic = fh.read(16)
            if magic != b"SQLite format 3\x00":
                db_integrity = "encrypted_or_non_plaintext"
                wal_ok = True
            else:
                conn = get_db_connection(target_db, read_only=True)
                try:
                    mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
                    wal_ok = str(mode).lower() == "wal"
                    res = conn.execute("PRAGMA quick_check;").fetchone()[0]
                    db_integrity = str(res)
                finally:
                    conn.close()
        except Exception as exc:
            db_integrity = f"error: {exc}"

    profiles_status = "not_configured"
    if os.path.lexists(prof_path):
        if os.path.islink(prof_path):
            profiles_status = "insecure_symlink"
        elif os.name == "posix" and (stat.S_IMODE(os.lstat(prof_path).st_mode) & 0o022):
            profiles_status = "insecure_permissions"
        else:
            try:
                load_profiles_toml(prof_path)
                profiles_status = "ok"
            except Exception as exc:
                profiles_status = f"error: {exc}"

    from .skills import get_skill_status

    return {
        "python_version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "sqlite_version": sqlite3.sqlite_version,
        "fts5_available": fts5_ok,
        "wal_mode": wal_ok,
        "db_path": target_db,
        "db_integrity": db_integrity,
        "profiles_path": prof_path,
        "profiles_status": profiles_status,
        "detected_clis": detect_installed_clis(),
        "registered_adapters": [a.cli_id for a in list_adapters()],
        "skills": get_skill_status(),
        "optional_extras": {
            "sqlcipher3": is_sqlcipher_available(),
            "keyring": is_keyring_available(),
            "watchdog": is_watchdog_available(),
        },
    }


def run_backup(out_path: Optional[str] = None, db_path: Optional[str] = None) -> str:
    """Create a WAL-safe backup of history.db."""
    src = db_path or config.HISTORY_DB
    with FileLock(config.LOCK_FILE):
        return create_db_backup(src_db=src, dst_db=out_path)


def run_reindex(db_path: Optional[str] = None) -> bool:
    """Rebuild the FTS5 index atomically under FileLock."""
    target_db = db_path or config.HISTORY_DB
    init_db(db_path=target_db)
    with FileLock(config.LOCK_FILE):
        conn = get_db_connection(target_db)
        try:
            with conn:
                conn.execute("INSERT INTO sessions_fts(sessions_fts) VALUES('rebuild');")
        finally:
            conn.close()
    return True


def parse_duration_seconds(spec: str) -> float:
    """Parse `<N>d` or `<N>w` duration into positive seconds; raises ValueError on invalid input."""
    if not isinstance(spec, str):
        raise ValueError(f"Invalid duration: {spec!r}")
    m = _DURATION_RE.fullmatch(spec.strip())
    if not m:
        raise ValueError(f"Invalid duration format {spec!r}. Expected e.g. '30d' or '4w'.")
    val = int(m.group(1))
    if val <= 0:
        raise ValueError(f"Duration must be positive, got: {spec!r}")
    unit = m.group(2).lower()
    return float(val * (86400 if unit == "d" else 7 * 86400))


def run_prune(
    older_than: str,
    dry_run: bool = False,
    yes: bool = False,
    db_path: Optional[str] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Prune sessions older than `older_than` (e.g. '90d', '4w'), protecting active session."""
    max_age_sec = parse_duration_seconds(older_than)
    target_db = db_path or config.HISTORY_DB
    now = now_ts if now_ts is not None else time.time()
    active_cid = get_active_conversation_id()

    sessions = read_sessions(db_path=target_db)
    candidates = []
    skipped_active = []
    for s in sessions:
        if (now - float(s.get("mtime", 0.0))) > max_age_sec:
            if active_cid and s["id"] == active_cid:
                skipped_active.append(s["id"])
            else:
                candidates.append(s)

    if dry_run or not yes:
        return {
            "dry_run": True,
            "requires_yes": (not dry_run and not yes),
            "candidate_count": len(candidates),
            "candidate_ids": [c["id"] for c in candidates],
            "skipped_active": skipped_active,
            "purged": [],
        }

    del_ids = [c["id"] for c in candidates]
    if db_path and os.path.abspath(target_db) != os.path.abspath(config.HISTORY_DB):
        with FileLock(config.LOCK_FILE):
            conn = get_db_connection(target_db)
            try:
                with conn:
                    conn.execute("BEGIN IMMEDIATE;")
                    for cid in del_ids:
                        conn.execute("DELETE FROM sessions WHERE conversation_id = ?;", (cid,))
                        conn.execute("DELETE FROM sessions_fts WHERE conversation_id = ?;", (cid,))
            finally:
                conn.close()
        return {
            "dry_run": False,
            "requires_yes": False,
            "candidate_count": len(candidates),
            "candidate_ids": del_ids,
            "skipped_active": skipped_active,
            "purged": del_ids,
            "warnings": [],
        }

    with FileLock(config.LOCK_FILE):
        report = purge_chats_from_all_storage(del_ids, return_report=True)
    return {
        "dry_run": False,
        "requires_yes": False,
        "candidate_count": len(candidates),
        "candidate_ids": del_ids,
        "skipped_active": skipped_active,
        "purged": report["purged"],
        "warnings": report["warnings"],
    }


def compute_stats(db_path: Optional[str] = None, now_ts: Optional[float] = None) -> Dict[str, Any]:
    """Compute session counts by CLI/group, workspace, and recency buckets (safe on empty DB)."""
    target_db = db_path or config.HISTORY_DB
    sessions = read_sessions(db_path=target_db)
    now = now_ts if now_ts is not None else time.time()

    by_cli: Dict[str, int] = {}
    by_workspace: Dict[str, int] = {}
    recency = {"24h": 0, "7d": 0, "30d": 0, "older": 0}
    total_msgs = 0

    for s in sessions:
        total_msgs += int(s.get("msgs", 0))
        cli_key = str(s.get("cli_id") or "antigravity")
        by_cli[cli_key] = by_cli.get(cli_key, 0) + 1

        ws = str(s.get("workspace") or "(unknown)")
        by_workspace[ws] = by_workspace.get(ws, 0) + 1

        age = max(0.0, now - float(s.get("mtime", 0.0)))
        if age <= 86400:
            recency["24h"] += 1
        elif age <= 7 * 86400:
            recency["7d"] += 1
        elif age <= 30 * 86400:
            recency["30d"] += 1
        else:
            recency["older"] += 1

    return {
        "total_sessions": len(sessions),
        "total_messages": total_msgs,
        "by_cli": by_cli,
        "by_workspace": by_workspace,
        "recency": recency,
    }
