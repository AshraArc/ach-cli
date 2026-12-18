"""Interactive terminal views (TUI) for Ach!."""

import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time

from . import __version__, config
from .redactor import redact_secrets
from .config import (
    detect_antigravity_root,
    get_recent_workspaces,
    load_config,
    resolve_workspace,
)
from .db import create_db_backup, get_db_connection, init_db, search_sessions_fts
from .locking import FileLock
from .ops import (
    _exec_agy,
    do_export_chats,
    purge_chats_from_all_storage,
    render_terminal_table,
    resume_chat,
    search_chats_cli,
    transplant_conversations,
)
from .sync import get_all_chats


def _can_encode(s):
    enc = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        s.encode(enc)
        return True
    except Exception:
        return False


def _ok():
    return "✔" if _can_encode("✔") else "[OK]"


def _err():
    return "❌" if _can_encode("❌") else "[ERR]"


def _hr(n):
    return ("─" if _can_encode("─") else "-") * n


def _dot():
    return "·" if _can_encode("·") else "-"


def clear_screen():
    sys.stdout.write("\033[H\033[2J\033[3J")
    sys.stdout.flush()


def get_prompt_input(prompt_text):
    if not sys.stdin.isatty():
        try:
            return input(prompt_text).strip()
        except (EOFError, KeyboardInterrupt):
            return "esc"

    try:
        import termios
        import tty
    except ImportError:
        try:
            return input(prompt_text).strip()
        except (EOFError, KeyboardInterrupt):
            return "esc"

    try:
        fd = sys.stdin.fileno()
        old_settings = termios.tcgetattr(fd)
    except Exception:
        try:
            return input(prompt_text).strip()
        except (EOFError, KeyboardInterrupt):
            return "esc"
    sys.stdout.write(prompt_text)
    sys.stdout.flush()
    chars = []

    try:
        tty.setraw(fd)
        while True:
            ch = sys.stdin.read(1)
            if ch == "\x1b":
                import select
                r, _, _ = select.select([sys.stdin], [], [], 0.05)
                if not r:
                    sys.stdout.write("\r\n")
                    sys.stdout.flush()
                    return "esc"
                else:
                    for _ in range(8):
                        r_more, _, _ = select.select([sys.stdin], [], [], 0.01)
                        if not r_more:
                            break
                        sys.stdin.read(1)
                    continue
            elif ch in ("\r", "\n"):
                sys.stdout.write("\r\n")
                sys.stdout.flush()
                break
            elif ch in ("\x03", "\x04"):
                sys.stdout.write("\r\n")
                sys.stdout.flush()
                return "esc"
            elif ch in ("\x08", "\x7f"):
                if chars:
                    chars.pop()
                    sys.stdout.write("\b \b")
                    sys.stdout.flush()
            else:
                chars.append(ch)
                sys.stdout.write(ch)
                sys.stdout.flush()
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)

    return "".join(chars).strip()


def select_new_chat_workspace(title="Start New Antigravity Chat", prompt="Select folder [1]: ", current_ws=None):
    cwd = os.path.abspath(os.getcwd())
    default_root = detect_antigravity_root()

    all_recent = get_recent_workspaces(10)
    recent_dirs = [d for d in all_recent if d != cwd and d != default_root]

    clear_screen()
    print(f"ach {_dot()} {title.lower()}")
    print(_hr(52))
    if current_ws:
        print(f"  workspace: {current_ws}")
        print(_hr(52))
    print("  [1] Current Directory (Default)")
    print(f"      {cwd}")

    option_map = {1: cwd}
    next_num = 2

    if default_root and default_root != cwd:
        print(f"  [{next_num}] Antigravity Root")
        print(f"      {default_root}")
        option_map[next_num] = default_root
        next_num += 1

    if recent_dirs:
        print("\n  Recent Project Workspaces:")
        for rdir in recent_dirs:
            print(f"  [{next_num}] {rdir}")
            option_map[next_num] = rdir
            next_num += 1

    custom_key = "c"
    print(f"\n  [{custom_key}] Custom path")
    print("  [q] Cancel")
    print(_hr(52))

    choice = get_prompt_input(f"{prompt.rstrip()} (Esc/q to cancel): ").strip()

    if choice.lower() in ("q", "quit", "esc", "b", "back"):
        return None
    elif choice == "" or choice == "1":
        return cwd
    elif choice.isdigit():
        sel_idx = int(choice)
        if sel_idx in option_map:
            return option_map[sel_idx]
        print("Invalid selection.")
        return None
    elif choice.lower() == custom_key:
        raw_p = get_prompt_input("Enter full folder path (Esc to cancel): ").strip()
        if not raw_p or raw_p.lower() in ("esc", "q", "quit", "cancel"):
            return None
        p = os.path.abspath(os.path.expanduser(raw_p))
        if os.path.isdir(p):
            return p
        else:
            print(f"Error: Directory not found: {p}")
            get_prompt_input("Press Enter to continue...")
            return None

    print("Invalid selection.")
    return None


def start_new_chat():
    import shutil
    from .ops import _exec_cli

    chosen_ws = select_new_chat_workspace()
    if not chosen_ws:
        return False

    cli_candidates = [
        ("antigravity", "agy", []),
        ("claude-code", "claude", []),
        ("codex", "codex", []),
        ("gemini-cli", "gemini", []),
        ("aider", "aider", []),
    ]
    installed = [(cid, bin_name, extra) for cid, bin_name, extra in cli_candidates if shutil.which(bin_name)]

    chosen_cli = ("antigravity", "agy", [])
    if len(installed) > 1:
        print("\nSelect AI CLI to launch:")
        for idx, (cid, bin_name, _) in enumerate(installed, 1):
            print(f"  [{idx}] {cid} ({bin_name})")
        ans = get_prompt_input("Select CLI [1] (Esc/q to cancel): ").strip().lower()
        if ans in ("esc", "q", "quit", "cancel"):
            return False
        if ans == "":
            chosen_cli = installed[0]
        elif ans.isdigit() and 1 <= int(ans) <= len(installed):
            chosen_cli = installed[int(ans) - 1]
        else:
            print("Invalid CLI selection.")
            return False
    elif len(installed) == 1:
        chosen_cli = installed[0]

    try:
        os.chdir(chosen_ws)
    except OSError as e:
        print(f"Cannot switch to {chosen_ws}: {e}")
        get_prompt_input("Press Enter to continue...")
        return False
    clear_screen()
    print(f"Launching new {chosen_cli[0]} chat in {chosen_ws}...")
    if chosen_cli[0] == "antigravity":
        _exec_agy([])
    else:
        _exec_cli([chosen_cli[1]] + list(chosen_cli[2]))
    return True


def delete_chats_multi(chats_to_delete):
    if not chats_to_delete:
        return
    print(f"\nSelected for deletion ({len(chats_to_delete)} chat{'s' if len(chats_to_delete) != 1 else ''}):")
    for idx, c in enumerate(chats_to_delete, 1):
        print(f"  [{idx}] {c['title']} (ID: {c['id'][:8]}...)")

    confirm = get_prompt_input("\nAre you sure you want to delete? (y/N, Esc to cancel): ").strip().lower()
    if confirm == "y":
        del_ids = [c["id"] for c in chats_to_delete]
        with FileLock(config.LOCK_FILE):
            report = purge_chats_from_all_storage(del_ids, return_report=True)
        for w in report["warnings"]:
            print(f"Warning: {w}", file=sys.stderr)
        print(f"\n{_ok()} Deleted {len(report['purged'])} chat(s). Refreshing...")
        time.sleep(0.5)


def move_or_rename_chat(chat):
    cid = chat["id"]
    print(f"\nEdit chat #{chat.get('index', '')}: {chat['title']}")
    new_title = get_prompt_input(f"New title [Enter to keep: '{chat['title']}'] (Esc to cancel): ").strip()
    if new_title.lower() == "esc":
        return
    new_group = get_prompt_input(f"Assign to group [Enter to keep: '{chat['group']}'] (Esc to cancel): ").strip()
    if new_group.lower() == "esc":
        return

    title_val = new_title.replace("\t", " ").replace("\n", " ").replace("\r", " ").strip() if new_title else None
    group_val = new_group.replace("\t", " ").replace("\n", " ").replace("\r", " ").strip() if new_group else None

    if title_val or group_val:
        init_db()
        with FileLock(config.LOCK_FILE):
            conn = get_db_connection()
            try:
                with conn:
                    conn.execute("BEGIN IMMEDIATE;")
                    if title_val:
                        conn.execute("UPDATE sessions SET title = ? WHERE conversation_id = ?;", (title_val, cid))
                        conn.execute("UPDATE sessions_fts SET title = ? WHERE conversation_id = ?;", (title_val, cid))
                    if group_val:
                        conn.execute("UPDATE sessions SET group_name = ? WHERE conversation_id = ?;", (group_val, cid))
                        conn.execute("UPDATE sessions_fts SET group_name = ? WHERE conversation_id = ?;", (group_val, cid))
            finally:
                conn.close()

        if group_val:
            from .adapters import get_adapter
            from .db import get_group_workspace, set_group_workspace

            group_ws = get_group_workspace(group_val)
            cur_ws = chat.get("workspace") or ""
            if not group_ws:
                init_ws = cur_ws if (cur_ws and os.path.isdir(cur_ws)) else os.getcwd()
                if os.path.isdir(init_ws):
                    try:
                        group_ws = set_group_workspace(group_val, init_ws)
                    except Exception:
                        group_ws = ""
            if group_ws and os.path.isdir(group_ws):
                norm_g = os.path.normcase(os.path.abspath(group_ws))
                norm_c = os.path.normcase(os.path.abspath(cur_ws)) if cur_ws else ""
                cli_id = chat.get("cli_id") or "antigravity"
                adapter = get_adapter(cli_id)
                can_tx = adapter.capabilities.can_transplant if adapter is not None else (cli_id == "antigravity")
                if norm_g != norm_c and can_tx:
                    try:
                        transplant_conversations([cid], group_ws)
                        print(f"\n{_ok()} Migrated workspace to: {group_ws}")
                    except Exception as exc:
                        print(f"\nWarning: Could not migrate workspace: {exc}")

        print(f"\n{_ok()} Updated. Refreshing...")
        time.sleep(0.5)


def configure_alias_interactive():
    clear_screen()
    cfg = load_config()
    current_alias = cfg.get("cli_command", "agy")
    print(f"ach {_dot()} cli alias & shortcuts")
    print(_hr(46))
    print(f"  Launcher alias:   {current_alias}")
    print(f"  Shortcuts:        {current_alias}-h (list), {current_alias}-m (menu)")
    print(_hr(46))
    print("Enter new alias name (e.g. 'ag', 'antig', 'ai', 'agy')")
    print("Or press Enter / ESC to keep current.")
    print(_hr(46))
    new_alias = get_prompt_input("New Alias > ")

    if not new_alias or new_alias == "esc" or new_alias == current_alias:
        return

    cfg["cli_command"] = new_alias
    try:
        with open(config.CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except Exception as e:
        print(f"Error saving config: {e}")

    script_dir = os.path.dirname(os.path.abspath(__file__))
    bin_cand = os.path.abspath(os.path.join(script_dir, "..", "..", "bin"))
    if not os.path.isdir(bin_cand):
        root = detect_antigravity_root()
        bin_cand = os.path.join(root, "bin") if root else ""

    setup_script = os.path.join(bin_cand, "setup_alias.sh") if bin_cand else ""
    if setup_script and os.path.exists(setup_script):
        try:
            subprocess.run([setup_script, new_alias], check=True, stdout=subprocess.DEVNULL)
            print(f"\n{_ok()} Successfully switched alias to '{new_alias}'!")
            print(f"   - Quick list:        {new_alias}-h")
            print(f"   - Interactive menu:  {new_alias}-m")
        except Exception:
            print(f"\n{_ok()} Updated config to '{new_alias}'.")
    else:
        print(f"\n{_ok()} Updated config to '{new_alias}'.")

    time.sleep(1.2)


def configure_time_window():
    clear_screen()
    cfg = load_config()
    cur_days = cfg.get("default_days", 0)
    cur_str = f"Past {cur_days} days" if cur_days > 0 else "All time (No limit)"

    print(f"ach {_dot()} default time window filter")
    print(_hr(46))
    print(f"  Current default: {cur_str}")
    print(_hr(46))
    print("  [1] All time (Show all chats)")
    print("  [2] Past 7 days")
    print("  [3] Past 14 days")
    print("  [4] Past 30 days")
    print("  [5] Custom number of days")
    print("  [b] Cancel / ESC")
    print(_hr(46))
    ch = get_prompt_input("Select > ").lower()

    if ch in ("b", "back", "esc"):
        return
    elif ch == "1":
        cfg["default_days"] = 0
    elif ch == "2":
        cfg["default_days"] = 7
    elif ch == "3":
        cfg["default_days"] = 14
    elif ch == "4":
        cfg["default_days"] = 30
    elif ch == "5":
        raw = get_prompt_input("Enter days (e.g. 3): ")
        if raw.isdigit():
            cfg["default_days"] = int(raw)
        else:
            return

    try:
        with open(config.CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
        print(f"\n{_ok()} Saved default time filter.")
    except Exception as e:
        print(f"Error saving: {e}")
    time.sleep(0.8)


def show_storage_info():
    clear_screen()
    records = get_all_chats()
    db_size = os.path.getsize(config.HISTORY_DB) if os.path.exists(config.HISTORY_DB) else 0

    print(f"ach {_dot()} storage & diagnostics")
    print(_hr(46))
    print(f"  Data Directory:      {config.DATA_DIR}")
    print(f"  SQLite Database:     {config.HISTORY_DB}")
    print(f"  DB Size on Disk:     {db_size} bytes ({db_size/1024:.2f} KB)")
    print(f"  Total Chats Saved:   {len(records)} sessions")
    print(f"  Antigravity Brain:   {config.BRAIN_DIR}")
    print(_hr(46))
    get_prompt_input("Press Enter or ESC to return...")


def backup_history_log():
    clear_screen()
    if not os.path.exists(config.HISTORY_DB):
        print("No history database found to backup.")
        time.sleep(1)
        return

    try:
        with FileLock(config.LOCK_FILE):
            bak_db_path = create_db_backup(config.HISTORY_DB)

        print(f"ach {_dot()} history backup created")
        print(_hr(46))
        print(f"  SQLite DB Backup saved to:\n  {bak_db_path}")
        print(_hr(46))
    except Exception as e:
        print(f"Error creating backup: {e}")

    get_prompt_input("Press Enter or ESC to return...")


def restore_history_log():
    clear_screen()
    print(f"ach {_dot()} restore history database (sqlite)")
    print(_hr(46))

    baks = sorted(glob.glob(os.path.join(config.DATA_DIR, "history_backup_*.db")), reverse=True)
    if not baks:
        print("  No previous backups found in:")
        print(f"  {config.DATA_DIR}")
        print(_hr(46))
        get_prompt_input("Press Enter or ESC to return...")
        return

    print("Available backups:")
    for idx, b in enumerate(baks[:10], 1):
        bname = os.path.basename(b)
        size = os.path.getsize(b)
        print(f"  [{idx}] {bname} ({size} bytes)")
    print(_hr(46))
    print("Enter number to restore, or ESC/b to cancel")
    choice = get_prompt_input("Select > ")

    if choice.isdigit() and 1 <= int(choice) <= len(baks):
        selected_bak = baks[int(choice) - 1]
        try:
            with FileLock(config.LOCK_FILE):
                shutil.copy2(selected_bak, config.HISTORY_DB)
                for mirror_name in ("ach", "sessionlist"):
                    mirror_dir = os.path.expanduser(f"~/.gemini/antigravity-cli/plugin_data/{mirror_name}")
                    if os.path.exists(mirror_dir) and mirror_dir != os.path.dirname(config.HISTORY_DB):
                        shutil.copy2(config.HISTORY_DB, os.path.join(mirror_dir, "history.db"))
            print(f"\n{_ok()} Successfully restored history database from:")
            print(f"  {os.path.basename(selected_bak)}")
        except Exception as e:
            print(f"\nError restoring backup: {e}")
        time.sleep(1.5)


def export_chat_to_markdown():
    clear_screen()
    chats = get_all_chats()
    if not chats:
        print("No chats found to export.")
        time.sleep(1)
        return

    print(f"ach {_dot()} export conversation to md")
    print(_hr(46))
    for idx, c in enumerate(chats[:15], 1):
        print(f"  [{idx:2d}] {c['time_label']:<10} {c['title'][:36]}")
    print(_hr(46))
    print("Options: <num> export chat | 'all' export all | ESC back")
    choice = get_prompt_input("Select > ").strip().lower()

    if choice in ("b", "back", "q", "quit", "esc", ""):
        return

    targets = []
    if choice == "all":
        targets = chats
    elif choice.isdigit() and 1 <= int(choice) <= len(chats):
        targets = [chats[int(choice) - 1]]
    else:
        print("Invalid choice.")
        time.sleep(1)
        return

    exported_count, export_dir = do_export_chats(targets)
    print(f"\n{_ok()} Successfully exported {exported_count} conversation(s) to:")
    print(f"  {export_dir}")
    get_prompt_input("\nPress Enter or ESC to return...")


def uninstall_ach():
    clear_screen()
    print(f"ach {_dot()} uninstall")
    print(_hr(46))
    print("This will remove ach binaries and")
    print("shortcuts from ~/.local/bin/ and")
    print("~/.local/share/ach/.")
    print("\nYour conversation history will remain safe.")
    print(_hr(46))
    confirm = get_prompt_input("Are you sure you want to uninstall? (y/N): ").strip().lower()

    if confirm != "y":
        print("\nUninstall cancelled.")
        time.sleep(1)
        return

    bin_dir = os.path.expanduser("~/.local/bin")
    install_bases = [
        os.path.expanduser("~/.local/share/ach"),
        os.path.expanduser("~/.local/share/sessionlist"),
    ]
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/AppData/Local")
        win_base = os.path.join(local_app, "ach")
        win_bin = os.path.join(win_base, "bin")
        if win_base not in install_bases:
            install_bases.append(win_base)
    else:
        win_bin = ""

    removed_files = []
    cfg = load_config()
    current_alias = cfg.get("cli_command") or cfg.get("alias") or ""
    prefixes = {"ach", "antig", "ag"}
    if current_alias and current_alias.lower() not in ("agy", "antigravity"):
        prefixes.add(current_alias)

    bin_dirs = [bin_dir] + ([win_bin] if win_bin else [])
    exts = ["", ".cmd"] if sys.platform == "win32" else [""]
    for bdir in bin_dirs:
        for p in prefixes:
            for suffix in ["", "-h", "-m"]:
                for ext in exts:
                    fpath = os.path.join(bdir, f"{p}{suffix}{ext}")
                    if os.path.exists(fpath):
                        try:
                            os.remove(fpath)
                            removed_files.append(os.path.basename(fpath))
                        except Exception:
                            pass

    for install_base in install_bases:
        if os.path.exists(install_base):
            try:
                shutil.rmtree(install_base)
            except Exception:
                pass

    print(f"\n{_ok()} Successfully uninstalled ach.")
    if removed_files:
        print(f"  Removed binaries: {', '.join(removed_files)}")
    print("\nThank you for using ach.")
    sys.exit(0)


def settings_view():
    while True:
        clear_screen()
        print(f"ach {_dot()} settings")
        print(_hr(46))
        print("  [1] CLI Alias & Shortcuts (Rename)")
        print("  [2] Default Time Window Filter")
        print("  [3] Export Chats to Markdown (.md)")
        print("  [4] Backup History Database (SQLite)")
        print("  [5] Restore History Database from Backup")
        print("  [6] Storage & Diagnostics Info")
        print("  [7] Uninstall ach")
        print("  [b] Back / ESC")
        print(_hr(46))
        choice = get_prompt_input("Select > ").lower()

        if choice in ("b", "back", "q", "quit", "esc"):
            break
        elif choice == "1":
            configure_alias_interactive()
        elif choice == "2":
            configure_time_window()
        elif choice == "3":
            export_chat_to_markdown()
        elif choice == "4":
            backup_history_log()
        elif choice == "5":
            restore_history_log()
        elif choice == "6":
            show_storage_info()
        elif choice == "7":
            uninstall_ach()


def all_chats_view():
    while True:
        clear_screen()
        chats = get_all_chats()
        for idx, c in enumerate(chats, 1):
            c["index"] = idx
        print(f"ach {_dot()} all chats")
        print(_hr(76))
        render_terminal_table(chats, limit=None)
        print("\nCmds: <num> resume | m <num> move | r <num> revert | u undo | e <num> edit | x <num|all> export | d <n1,n2..> del | n new | Esc/b back")
        cmd = get_prompt_input("Select > ")

        if cmd.lower() in ("b", "back", "q", "quit", "esc"):
            break
        elif cmd.lower() in ("n", "new"):
            if start_new_chat():
                break
        elif cmd.lower().startswith("r ") or cmd.lower() == "r":
            from .ops import revert_conversations

            part = cmd[2:].strip() if len(cmd) > 1 else ""
            if not part:
                part = get_prompt_input("Group number to revert (Esc to cancel): ").strip()
            if part.isdigit() and 1 <= int(part) <= len(sorted_groups):
                gname, clist = sorted_groups[int(part) - 1]
                rep = revert_conversations([c["id"] for c in clist])
                for w in rep["warnings"]:
                    print(f"Warning: {w}", file=sys.stderr)
                print(f"\n{_ok()} Reverted {rep['reverted']} chat(s) in group '{gname}' ({rep['unchanged']} unchanged).")
                time.sleep(1.2)
        elif cmd.lower().startswith("m ") or cmd.lower() == "m":
            part = cmd[2:].strip() if len(cmd) > 1 else ""
            if not part:
                part = get_prompt_input("Move chat number: ").strip()
            if part.isdigit() and 1 <= int(part) <= len(chats):
                target = chats[int(part) - 1]
                curr_ws = target.get("workspace") or resolve_workspace(target["id"]) or os.getcwd()
                chosen_ws = select_new_chat_workspace(
                    title=f"Move Chat #{part}: '{target['title'][:20]}'",
                    prompt="Move to [1]: ",
                    current_ws=curr_ws,
                )
                if chosen_ws:
                    try:
                        _count, final_ws = transplant_conversations([target["id"]], chosen_ws)
                        print(f"\n{_ok()} Successfully moved chat #{part} to:\n  {final_ws}")
                    except Exception as e:
                        print(f"\n{_err()} Error moving chat: {e}")
                    time.sleep(1.0)
        elif cmd.lower() in ("u", "undo"):
            from .ops import undo_last_move

            rep = undo_last_move()
            for w in rep["warnings"]:
                print(f"Warning: {w}", file=sys.stderr)
            if rep["batch_id"]:
                print(f"\n{_ok()} Undid batch {rep['batch_id']} ({rep['undone']} session(s) restored).")
            else:
                print("\nNothing to undo.")
            time.sleep(1.0)
        elif cmd.lower().startswith("r ") or cmd.lower() == "r":
            from .ops import revert_conversations

            part = cmd[2:].strip() if len(cmd) > 1 else ""
            if not part:
                part = get_prompt_input("Revert chat number (Esc to cancel): ").strip()
            if part.isdigit() and 1 <= int(part) <= len(chats):
                target = chats[int(part) - 1]
                rep = revert_conversations([target["id"]])
                for w in rep["warnings"]:
                    print(f"Warning: {w}", file=sys.stderr)
                if rep["reverted"]:
                    print(f"\n{_ok()} Reverted chat #{part} to its original workspace.")
                else:
                    print(f"\nNo workspace change needed for chat #{part}.")
                time.sleep(1.0)
        elif cmd.lower().startswith("e "):
            part = cmd[2:].strip()
            if part.isdigit() and 1 <= int(part) <= len(chats):
                move_or_rename_chat(chats[int(part) - 1])
        elif cmd.lower().startswith("x ") or cmd.lower() == "x":
            part = cmd[2:].strip().lower() if len(cmd) > 1 else ""
            if not part:
                part = get_prompt_input("Export chat number or 'all' (Esc to cancel): ").strip().lower()
            if not part or part == "esc":
                continue
            if part == "all":
                count, edir = do_export_chats(chats)
                print(f"\n{_ok()} Successfully exported {count} conversation(s) to:\n  {edir}")
                get_prompt_input("Press Enter to continue...")
            elif part.isdigit() and 1 <= int(part) <= len(chats):
                target = chats[int(part) - 1]
                _count, edir = do_export_chats([target])
                print(f"\n{_ok()} Successfully exported '{target['title']}' to:\n  {edir}")
                get_prompt_input("Press Enter to continue...")
            else:
                print("Invalid export option. Usage: x <num> or x all")
                time.sleep(1)
        elif cmd.lower().startswith("d ") or cmd.lower().startswith("del ") or cmd.lower().startswith("d,") or cmd.lower().startswith("del,"):
            raw_input = re.sub(r"^(del|d)[\s,]*", "", cmd, flags=re.I).strip()
            tokens = re.split(r"[\s,]+", raw_input)
            selected = []
            for t in tokens:
                if "-" in t:
                    parts = t.split("-", 1)
                    if parts[0].isdigit() and parts[1].isdigit():
                        lo, hi = int(parts[0]), int(parts[1])
                        for idx in range(min(lo, hi), max(lo, hi) + 1):
                            if 1 <= idx <= len(chats) and chats[idx - 1] not in selected:
                                selected.append(chats[idx - 1])
                elif t.isdigit():
                    idx = int(t)
                    if 1 <= idx <= len(chats):
                        target = chats[idx - 1]
                        if target not in selected:
                            selected.append(target)
            if selected:
                delete_chats_multi(selected)
            else:
                print("Invalid chat numbers. Usage: d 1,2,4 or d 1-3")
                get_prompt_input("Press Enter to continue...")
        elif cmd.isdigit() and 1 <= int(cmd) <= len(chats):
            sel_chat = chats[int(cmd) - 1]
            resume_chat(sel_chat["id"], cli_id=sel_chat.get("cli_id"), workspace=sel_chat.get("workspace"))


def list_groups_cli(interactive=False):
    while True:
        if interactive:
            clear_screen()
        chats = get_all_chats()
        groups = {}
        for c in chats:
            groups.setdefault(c["group"], []).append(c)
        sorted_groups = sorted(groups.items())
        from .db import get_group_workspace, set_group_workspace

        print("Groups & Notebooks:")
        for idx, (g, clist) in enumerate(sorted_groups, 1):
            g_ws = get_group_workspace(g)
            ws_base = os.path.basename(g_ws.rstrip("/\\")) if g_ws else ""
            ws_tag = f"  [{ws_base}]" if ws_base else ""
            print(f"  [{idx}] {g} ({len(clist)} chat{'s' if len(clist) != 1 else ''}){ws_tag}")

        if not interactive:
            return

        print("\nCmds: <num> view group | m <num> move entire group | Enter/Esc/b back")
        cmd = get_prompt_input("Select > ").strip()
        if not cmd or cmd.lower() in ("b", "back", "q", "quit", "esc"):
            return
        if cmd.isdigit() and 1 <= int(cmd) <= len(sorted_groups):
            gname, clist = sorted_groups[int(cmd) - 1]
            clear_screen()
            for c_idx, c in enumerate(clist, 1):
                c["index"] = c_idx
            print(f"ach {_dot()} group: {gname} ({len(clist)} chats)")
            print(_hr(76))
            render_terminal_table(clist, limit=None)
            print("\nCmds: <num> resume | Enter/Esc/b back to groups")
            sub = get_prompt_input("Select > ").strip()
            if sub.isdigit() and 1 <= int(sub) <= len(clist):
                sel_chat = clist[int(sub) - 1]
                if resume_chat(sel_chat["id"], cli_id=sel_chat.get("cli_id"), workspace=sel_chat.get("workspace")):
                    return
        elif cmd.lower().startswith("r ") or cmd.lower() == "r":
            from .ops import revert_conversations

            part = cmd[2:].strip() if len(cmd) > 1 else ""
            if not part:
                part = get_prompt_input("Group number to revert (Esc to cancel): ").strip()
            if part.isdigit() and 1 <= int(part) <= len(sorted_groups):
                gname, clist = sorted_groups[int(part) - 1]
                rep = revert_conversations([c["id"] for c in clist])
                for w in rep["warnings"]:
                    print(f"Warning: {w}", file=sys.stderr)
                print(f"\n{_ok()} Reverted {rep['reverted']} chat(s) in group '{gname}' ({rep['unchanged']} unchanged).")
                time.sleep(1.2)
        elif cmd.lower().startswith("m ") or cmd.lower() == "m":
            part = cmd[2:].strip() if len(cmd) > 1 else ""
            if not part:
                part = get_prompt_input("Group number to move: ").strip()
            if part.isdigit() and 1 <= int(part) <= len(sorted_groups):
                gname, clist = sorted_groups[int(part) - 1]
                chosen_ws = select_new_chat_workspace(
                    title=f"Move Group: '{gname}' ({len(clist)} chats)",
                    prompt="Move all to folder [1]: ",
                )
                if chosen_ws:
                    from .adapters import get_adapter

                    tx_cids = []
                    skipped_non_agy = 0
                    for c in clist:
                        cli_id = c.get("cli_id") or "antigravity"
                        adapter = get_adapter(cli_id)
                        can_tx = adapter.capabilities.can_transplant if adapter is not None else (cli_id == "antigravity")
                        if can_tx:
                            tx_cids.append(c["id"])
                        else:
                            skipped_non_agy += 1
                    try:
                        final_ws = set_group_workspace(gname, chosen_ws)
                        count = 0
                        if tx_cids:
                            count, final_ws = transplant_conversations(tx_cids, final_ws)
                        if skipped_non_agy > 0:
                            print(
                                f"\nNote: {skipped_non_agy} non-Antigravity session(s) kept their original workspace "
                                "(native transplant unsupported)."
                            )
                        print(f"\n{_ok()} Successfully moved {count} chat(s) in group '{gname}' to:\n  {final_ws}")
                    except Exception as e:
                        print(f"\n{_err()} Error moving group: {e}")
                    time.sleep(1.2)


_CLI_BADGES = {
    "antigravity": "agy",
    "claude-code": "claude",
    "codex": "codex",
    "gemini-cli": "gemini",
    "aider": "aider",
}


def _cli_badge(cli_id):
    return f"[{_CLI_BADGES.get(cli_id or 'antigravity', cli_id or 'agy')}]"


def run_tui():
    while True:
        clear_screen()
        print(f"ach v{__version__}")
        print(_hr(46))
        print("  [1] All Chats        (resume, move, edit, export, batch del)")
        print("  [2] Search & Resume  (FTS5 full-text search)")
        print("  [3] Groups & Notebooks (browse or move entire groups)")
        print("  [4] Settings         (alias, time window, backup, restore)")
        print("  [q] Quit")
        print(_hr(58))
        print("Cmds: 1-4 open | s settings | q/Esc quit")
        choice = get_prompt_input("Select > ").lower()

        if choice in ("q", "quit", "exit", "esc"):
            clear_screen()
            break
        elif choice == "1":
            all_chats_view()
        elif choice == "2":
            q = get_prompt_input("Search query: ")
            if q and q != "esc":
                search_chats_cli(q)
                print("\nOptions: <num> resume | n new chat | Enter/Esc return")
                sub = get_prompt_input("Select > ").lower()
                if sub in ("n", "new"):
                    if start_new_chat():
                        break
                elif sub.isdigit():
                    matched = search_sessions_fts(q)
                    if not matched:
                        matched = [
                            c for c in get_all_chats()
                            if q.lower() in c["title"].lower() or q.lower() in c["group"].lower() or q.lower() in c["time_label"].lower()
                        ]
                    if 1 <= int(sub) <= len(matched):
                        sel_chat = matched[int(sub) - 1]
                        if resume_chat(sel_chat["id"], cli_id=sel_chat.get("cli_id"), workspace=sel_chat.get("workspace")):
                            break
        elif choice == "3":
            list_groups_cli(interactive=True)
        elif choice in ("4", "s", "set", "settings"):
            settings_view()


# ==========================================
# STAGE 5: FUZZY SPLIT-PANE TUI (CURSES + FALLBACK)
# ==========================================

def _safe_truncate(text, max_width):
    """Truncate text safely to fit within `max_width` terminal columns."""
    if max_width <= 0:
        return ""
    s = str(text or "").replace("\r", " ").replace("\n", " ")
    if len(s) <= max_width:
        return s
    if max_width <= 3:
        return s[:max_width]
    return s[: max_width - 3] + "..."


def compute_pane_layout(width, height):
    """
    Compute split-pane dimensions for the fuzzy TUI.
    Automatically collapses the right preview pane if width < 60 or height < 12.
    """
    w = max(1, int(width))
    h = max(1, int(height))
    show_preview = w >= 60 and h >= 12
    if show_preview:
        right_width = max(15, w // 4)
        left_width = max(24, w - right_width - 1)
    else:
        left_width = w
        right_width = 0
    list_rows = max(1, h - 5)
    return {
        "show_preview": show_preview,
        "left_width": left_width,
        "right_width": right_width,
        "list_rows": list_rows,
    }


def _fuzzy_score(query, haystack):
    """Return a positive relevance score if `query` matches `haystack`, else 0."""
    q = query.strip().lower()
    if not q:
        return 1
    h = haystack.lower()
    if q in h:
        return 100 + max(0, 50 - h.find(q))
    # Subsequence match
    qi = 0
    for ch in h:
        if ch == q[qi]:
            qi += 1
            if qi == len(q):
                return 25
    return 0


_CLI_ALIASES = {
    "agy": "antigravity",
    "antigravity": "antigravity",
    "claude": "claude-code",
    "claude-code": "claude-code",
    "codex": "codex",
    "gemini": "gemini-cli",
    "gemini-cli": "gemini-cli",
    "aider": "aider",
}


def filter_sessions_fuzzy(query, sessions, limit=50):
    """Filter and rank sessions by fuzzy match across title, group, workspace, cli_id, and snippet."""
    if not query or not query.strip():
        return list(sessions)[:limit]
    tokens = query.strip().split()
    cli_filter = None
    rem_tokens = []
    for tok in tokens:
        if tok.lower().startswith("cli:") and len(tok) > 4:
            raw_cli = tok[4:].strip().lower()
            cli_filter = _CLI_ALIASES.get(raw_cli, raw_cli)
        else:
            rem_tokens.append(tok)

    eff_query = " ".join(rem_tokens).strip()
    scored = []
    for s in sessions:
        s_cli = str(s.get("cli_id") or "antigravity").lower()
        if cli_filter and cli_filter not in s_cli:
            continue
        if not eff_query:
            scored.append((100, float(s.get("mtime", 0.0) or 0.0), s))
            continue
        short_alias = _CLI_BADGES.get(s_cli, s_cli)
        haystack = " ".join(
            [
                str(s.get("title", "") or ""),
                str(s.get("group", "") or ""),
                str(s.get("workspace", "") or ""),
                s_cli,
                short_alias,
                str(s.get("snippet", "") or ""),
            ]
        )
        sc = _fuzzy_score(eff_query, haystack)
        if sc > 0:
            scored.append((sc, float(s.get("mtime", 0.0) or 0.0), s))
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in scored[:limit]]


def should_use_fuzzy_tui(term=None, is_tty=None, has_curses=None):
    """Return True only when interactive curses TUI is supported."""
    if is_tty is None:
        is_tty = bool(sys.stdout.isatty() and sys.stdin.isatty())
    if not is_tty:
        return False
    env_term = os.environ.get("TERM", "") if term is None else term
    if not env_term or env_term.lower() == "dumb":
        return False
    if has_curses is None:
        try:
            os.environ.setdefault("ESCDELAY", "25")
    import curses

    if hasattr(curses, "set_escdelay"):
        try:
            curses.set_escdelay(25)
        except Exception:
            pass  # noqa: F401
            has_curses = True
        except ImportError:
            has_curses = False
    return bool(has_curses)


def _safe_addnstr(win, y, x, text, max_chars, attr=0):
    try:
        if max_chars > 0:
            win.addnstr(y, x, _safe_truncate(text, max_chars), max_chars, attr)
    except Exception:
        pass


def compute_scroll_window(selected, total, visible_rows, scroll_offset=0):
    """Compute (clamped_selected, new_scroll_offset) so selected item stays inside the visible viewport."""
    if total <= 0 or visible_rows <= 0:
        return 0, 0
    sel = max(0, min(int(selected), int(total) - 1))
    off = max(0, int(scroll_offset))
    if sel < off:
        off = sel
    elif sel >= off + visible_rows:
        off = sel - visible_rows + 1
    max_off = max(0, total - visible_rows)
    off = min(off, max_off)
    return sel, off


def format_preview_lines(session, width, max_lines=10):
    """Redact and wrap session preview text into bounded terminal lines."""
    raw = str(session.get("snippet") or session.get("content") or "(No preview available)")
    redacted = redact_secrets(raw).replace("\r", "")
    w = max(1, int(width))
    lines = []
    for para in redacted.splitlines() or [""]:
        if not para:
            lines.append("")
        else:
            for i in range(0, len(para), w):
                lines.append(para[i : i + w])
                if len(lines) >= max_lines:
                    return lines[:max_lines]
        if len(lines) >= max_lines:
            return lines[:max_lines]
    return lines[:max_lines]


def run_fuzzy_tui(sessions=None, fallback_fn=None):
    """
    Launch interactive split-pane fuzzy TUI using stdlib `curses`.
    Automatically falls back to the classic 76-col menu when curses is unavailable,
    TERM=dumb, or stdout/stdin is not a TTY.
    """
    if not should_use_fuzzy_tui():
        if fallback_fn is not None:
            return fallback_fn()
        return run_tui()

    os.environ.setdefault("ESCDELAY", "25")
    import curses

    if hasattr(curses, "set_escdelay"):
        try:
            curses.set_escdelay(25)
        except Exception:
            pass

    all_sessions = list(sessions) if sessions is not None else get_all_chats()

    def _loop(stdscr, initial_status=""):
        try:
            curses.curs_set(1)
        except curses.error:
            pass
        query = ""
        selected = 0
        scroll_offset = 0
        status_msg = initial_status
        confirm_delete_id = None
        preview_cache = {}
        while True:
            stdscr.erase()
            height, width = stdscr.getmaxyx()
            layout = compute_pane_layout(width, height)
            filtered = filter_sessions_fuzzy(query, all_sessions, limit=max(50, layout["list_rows"] * 4))
            selected, scroll_offset = compute_scroll_window(
                selected, len(filtered), layout["list_rows"], scroll_offset
            )

            _safe_addnstr(stdscr, 0, 0, f"ach Fuzzy Search > {query}", width - 1, curses.A_BOLD)
            col_hdr = f"  {'#':<3} {'Tool':<8} {'Time':<12} {'Steps':<5} {'Group':<10} {'Workspace':<13} Title"
            _safe_addnstr(stdscr, 1, 0, col_hdr, layout["left_width"] - 1, curses.A_DIM)
            _safe_addnstr(stdscr, 2, 0, "-" * max(1, width - 1), width - 1)

            visible_slice = filtered[scroll_offset : scroll_offset + layout["list_rows"]]
            for view_idx, sess in enumerate(visible_slice):
                actual_idx = scroll_offset + view_idx
                marker = ">" if actual_idx == selected else " "
                badge = _cli_badge(sess.get("cli_id"))
                t_lbl = _safe_truncate(sess.get("time_label") or get_relative_date_label(sess.get("mtime", 0)), 12)
                steps = sess.get("msgs") if sess.get("msgs") is not None else (sess.get("step_count") if sess.get("step_count") is not None else sess.get("turn_count", 0))
                grp = _safe_truncate(sess.get("group", "General"), 10)
                ws_raw = sess.get("workspace", "")
                ws_lbl = _safe_truncate(os.path.basename(ws_raw.rstrip("/\\")) if ws_raw else "-", 13)
                title = sess.get("title", "Untitled")
                label = f"{marker} {actual_idx + 1:<3} {badge:<8} {t_lbl:<12} {steps:<5} {grp:<10} {ws_lbl:<13} {title}"
                attr = curses.A_REVERSE if actual_idx == selected else 0
                _safe_addnstr(stdscr, 3 + view_idx, 0, label, layout["left_width"] - 1, attr)

            if layout["show_preview"] and filtered:
                cur = dict(filtered[selected])
                cid_cur = cur.get("id", "")
                if cid_cur and not cur.get("snippet") and not cur.get("content"):
                    if cid_cur not in preview_cache:
                        loaded = ""
                        try:
                            conn_p = get_db_connection(read_only=True)
                            try:
                                prow = conn_p.execute(
                                    "SELECT content FROM sessions_fts WHERE conversation_id = ?;", (cid_cur,)
                                ).fetchone()
                                if prow and prow["content"]:
                                    loaded = redact_secrets(str(prow["content"]))
                            finally:
                                conn_p.close()
                        except Exception:
                            loaded = ""
                        preview_cache[cid_cur] = loaded
                    if preview_cache[cid_cur]:
                        cur["content"] = preview_cache[cid_cur]
                rx = layout["left_width"] + 1
                rw = layout["right_width"] - 1
                for row in range(2, height - 1):
                    _safe_addnstr(stdscr, row, layout["left_width"], "|", 1)
                _safe_addnstr(stdscr, 3, rx, f"Title: {redact_secrets(str(cur.get('title', '')))}", rw, curses.A_BOLD)
                _safe_addnstr(stdscr, 4, rx, f"Tool: {cur.get('cli_id') or 'antigravity'}", rw)
                _safe_addnstr(stdscr, 5, rx, f"Time: {cur.get('time_label') or get_relative_date_label(cur.get('mtime', 0))}", rw)
                _safe_addnstr(stdscr, 6, rx, f"Group: {cur.get('group', 'General')}", rw)
                _safe_addnstr(stdscr, 7, rx, f"Workspace: {cur.get('workspace', '')}", rw)
                _safe_addnstr(stdscr, 8, rx, f"ID: {cur.get('id', '')}", rw)
                avail_preview_rows = max(1, height - 11)
                for p_idx, line in enumerate(format_preview_lines(cur, rw, max_lines=avail_preview_rows)):
                    _safe_addnstr(stdscr, 10 + p_idx, rx, line, rw)

            if confirm_delete_id and filtered:
                cur_title = _safe_truncate(filtered[selected].get("title", "Untitled"), 32)
                footer = f"Delete '{cur_title}'? [y/N]"
            elif status_msg:
                footer = status_msg
            else:
                footer = "Enter: Resume | Del/Ctrl-D: Delete | Tab: Menu/Groups | Esc: Quit"
            _safe_addnstr(stdscr, height - 1, 0, footer, width - 1, curses.A_BOLD if confirm_delete_id else 0)
            stdscr.refresh()

            try:
                ch = stdscr.get_wch() if hasattr(stdscr, "get_wch") else stdscr.getch()
            except (KeyboardInterrupt, curses.error):
                return None

            if ch == getattr(curses, "KEY_RESIZE", -999):
                continue

            if confirm_delete_id:
                is_yes = (isinstance(ch, str) and ch.lower() == "y") or ch in (ord("y"), ord("Y"))
                if is_yes:
                    try:
                        with FileLock(config.LOCK_FILE):
                            report = purge_chats_from_all_storage([confirm_delete_id], return_report=True)
                        if confirm_delete_id in report.get("purged", []):
                            del_sess = next((s for s in all_sessions if s.get("id") == confirm_delete_id), None)
                            del_cli = (del_sess.get("cli_id") if del_sess else None) or "antigravity"
                            all_sessions[:] = [s for s in all_sessions if s.get("id") != confirm_delete_id]
                            if report.get("warnings"):
                                status_msg = f"Deleted with warning: {report['warnings'][0]}"
                            elif del_cli == "antigravity":
                                status_msg = "Deleted from ach + Antigravity storage."
                            else:
                                status_msg = f"Removed from ach index (native {del_cli} file untouched)."
                        elif report.get("skipped"):
                            status_msg = "Skipped: cannot delete active session."
                        elif report.get("warnings"):
                            status_msg = f"Not deleted: {report['warnings'][0]}"
                        else:
                            status_msg = "Session was not deleted."
                    except Exception as exc:
                        status_msg = f"Delete failed: {exc}"
                else:
                    status_msg = "Delete cancelled."
                confirm_delete_id = None
                continue

            status_msg = ""
            if ch in ("\x1b", "\x03", 27, 3):
                return None
            if ch in ("\t", 9):
                return "__CLASSIC_MENU__"
            if ch in ("\n", "\r", 10, 13) or ch == curses.KEY_ENTER:
                return filtered[selected]["id"] if filtered else None
            if ch == curses.KEY_DC or ch in ("\x04", 4):
                if filtered:
                    confirm_delete_id = filtered[selected]["id"]
            elif ch == curses.KEY_UP:
                selected = max(0, selected - 1)
            elif ch == curses.KEY_DOWN:
                selected = min(max(0, len(filtered) - 1), selected + 1)
            elif ch in ("\x08", "\x7f", 8, 127, curses.KEY_BACKSPACE):
                query = query[:-1]
                selected = 0
                scroll_offset = 0
            elif isinstance(ch, str) and ch.isprintable():
                query += ch
                selected = 0
                scroll_offset = 0
            elif isinstance(ch, int) and 32 <= ch <= 126:
                query += chr(ch)
                selected = 0
                scroll_offset = 0

    initial_status = ""
    while True:
        try:
            chosen_id = curses.wrapper(lambda stdscr: _loop(stdscr, initial_status))
        except (curses.error, OSError):
            if fallback_fn is not None:
                return fallback_fn()
            return run_tui()
        initial_status = ""
        if chosen_id == "__CLASSIC_MENU__":
            if fallback_fn is not None:
                return fallback_fn()
            return run_tui()
        if not chosen_id:
            return None
        chosen_sess = next((s for s in all_sessions if s.get("id") == chosen_id), None)
        resumed = resume_chat(
            chosen_id,
            cli_id=chosen_sess.get("cli_id") if chosen_sess else None,
            workspace=chosen_sess.get("workspace") if chosen_sess else None,
        )
        if resumed:
            return chosen_id
        initial_status = "Resume cancelled."
