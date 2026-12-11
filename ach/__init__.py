"""Ach! — Archive Chat History package."""

__version__ = "3.0.0"

import shutil
import subprocess
import sys
import types

from . import config, db, locking, ops, sync, tui
from .cli import VERSION, build_parser, main
from .config import (
    clean_text,
    detect_antigravity_root,
    detect_cli_command,
    filter_chats_by_default_days,
    get_ach_alias,
    get_all_data_dirs,
    get_brain_dir,
    get_data_dir,
    get_default_days,
    get_recent_workspaces,
    get_relative_date_label,
    infer_workspace,
    load_config,
    load_workspaces,
    logger,
    resolve_workspace,
    sanitize_markdown,
    save_workspace,
    scan_project_workspaces,
    setup_logging,
)
from .db import (
    SCHEMA_VERSION,
    create_db_backup,
    get_db_connection,
    get_schema_version,
    init_db,
    read_sessions,
    search_sessions_fts,
    update_fts_entry,
    write_session,
)
from .locking import FileLock
from .ops import (
    _exec_agy,
    _is_parent_within,
    _is_strictly_within,
    _safe_remove_file,
    _safe_remove_tree,
    do_export_chats,
    get_active_conversation_id,
    purge_chats_from_all_storage,
    render_terminal_table,
    resume_chat,
    search_chats_cli,
    set_chat_title,
    smart_group,
    transplant_conversations,
    validate_conversation_id,
)
from .sync import (
    extract_transcript_full_content,
    get_all_chats,
    sync_active_sessions_to_db,
    sync_antigravity_summaries_db,
)
from .tui import (
    all_chats_view,
    backup_history_log,
    clear_screen,
    configure_alias_interactive,
    configure_time_window,
    delete_chats_multi,
    export_chat_to_markdown,
    get_prompt_input,
    list_groups_cli,
    move_or_rename_chat,
    restore_history_log,
    run_tui,
    select_new_chat_workspace,
    settings_view,
    show_storage_info,
    start_new_chat,
    uninstall_ach,
)

_CONFIG_ATTRS = frozenset({
    "DATA_DIR",
    "HISTORY_DB",
    "LOCK_FILE",
    "CONFIG_FILE",
    "BRAIN_DIR",
    "WORKSPACES_FILE",
})


class _AchModule(types.ModuleType):
    def __getattr__(self, name):
        if name in _CONFIG_ATTRS:
            return getattr(config, name)
        raise AttributeError(f"module 'ach' has no attribute {name!r}")

    def __setattr__(self, name, value):
        if name in _CONFIG_ATTRS:
            setattr(config, name, value)
        super().__setattr__(name, value)


sys.modules[__name__].__class__ = _AchModule
