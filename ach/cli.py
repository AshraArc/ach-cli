"""Composable argparse CLI entry point for ach."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime

from . import config
from .completions import generate_completions
from .config import filter_chats_by_default_days, get_ach_alias, setup_logging
from .context import format_context
from .db import get_db_connection, search_sessions_fts
from .lifecycle import (
    compute_stats,
    run_backup,
    run_doctor,
    run_init,
    run_prune,
    run_reindex,
    sync_adapters,
)
from .locking import FileLock
from .mcp_server import MCPServer
from .ops import (
    do_export_chats,
    purge_chats_from_all_storage,
    render_terminal_table,
    set_chat_title,
    smart_group,
    transplant_conversations,
)
from .profiles import get_profile_db_path, load_profiles_toml, search_profiles
from .sync import get_all_chats
from .sync_remote import export_delta
from .tui import list_groups_cli, run_fuzzy_tui, run_tui, uninstall_ach
from .watcher import PIDFile, TranscriptWatcher

from . import __version__ as VERSION


def configure_stdio():
    """Ensure stdout/stderr use UTF-8 with replacement on Windows/non-UTF-8 terminals."""
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _ok():
    """Return a checkmark if stdout can encode it, otherwise an ASCII-safe fallback."""
    enc = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        "✔".encode(enc)
        return "✔"
    except Exception:
        return "[OK]"


def _err():
    """Return a cross symbol if stdout can encode it, otherwise an ASCII-safe fallback."""
    enc = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        "❌".encode(enc)
        return "❌"
    except Exception:
        return "[ERR]"


def _copy_to_clipboard(text):
    """Copy text to the OS clipboard using stdlib subprocess. Returns (ok, detail)."""
    import shutil
    import subprocess

    if sys.platform == "darwin":
        candidates = [["pbcopy"]]
    elif sys.platform == "win32":
        candidates = [["clip"]]
    else:
        candidates = [
            ["wl-copy"],
            ["xclip", "-selection", "clipboard"],
            ["xsel", "--clipboard", "--input"],
        ]

    for cmd in candidates:
        exe = shutil.which(cmd[0])
        if not exe:
            continue
        try:
            subprocess.run([exe] + cmd[1:], input=text.encode("utf-8"), check=True)
            return True, cmd[0]
        except Exception as exc:
            return False, f"Clipboard command '{cmd[0]}' failed: {exc}"
    return False, "No clipboard utility found (tried pbcopy, clip, wl-copy, xclip, xsel)."


def _format_mcp_config(cli_name, profile="default"):
    """Return a copy-paste MCP server config snippet for the requested CLI."""
    name = (cli_name or "claude-code").strip().lower()
    args = ["mcp", "--profile", profile]
    if name == "codex":
        args_toml = ", ".join(f'"{a}"' for a in args)
        return (
            "# Add to ~/.codex/config.toml\n"
            "[mcp_servers.ach]\n"
            'command = "ach"\n'
            f"args = [{args_toml}]\n"
        )
    if name in ("claude-code", "antigravity", "gemini-cli"):
        cfg = {
            "mcpServers": {
                "ach": {
                    "command": "ach",
                    "args": args,
                }
            }
        }
        return json.dumps(cfg, indent=2)
    raise ValueError(
        f"Unsupported CLI '{cli_name}'. Choose from: claude-code, codex, antigravity, gemini-cli"
    )


def _positive_float(value: str) -> float:
    try:
        num = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid float value: {value!r}")
    if num <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive number, got: {value!r}")
    return num


def _serialize_chat(c):
    return {
        "id": c.get("id", ""),
        "title": c.get("title", ""),
        "group": c.get("group", "General"),
        "workspace": c.get("workspace", ""),
        "msgs": c.get("msgs", 0),
        "mtime": c.get("mtime", 0.0),
        "timestamp": c.get("timestamp", ""),
        "relative_time": c.get("time_label") or c.get("relative_time", ""),
        "cli_id": c.get("cli_id", "antigravity"),
        "snippet": c.get("snippet", ""),
    }


def _apply_filters(chats, args):
    now_ts = datetime.now().timestamp()
    res = list(chats)
    if args.days is not None:
        res = [c for c in res if (now_ts - c["mtime"]) <= (args.days * 86400)]
    if args.hours is not None:
        res = [c for c in res if (now_ts - c["mtime"]) <= (args.hours * 3600)]
    if args.repo:
        repo_q = args.repo.lower()
        res = [c for c in res if repo_q in (c.get("workspace") or "").lower()]
    if args.tag:
        tag_q = args.tag.lower()
        res = [c for c in res if tag_q in (c.get("group") or "").lower()]
    if args.cli:
        cli_q = args.cli.lower()
        res = [c for c in res if cli_q in (c.get("cli_id", "antigravity")).lower()]
    return res


def _handle_update():
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/AppData/Local")
        install_base = os.path.join(local_app, "ach")
        bin_dir = os.path.join(install_base, "bin")
    else:
        install_base = os.path.expanduser("~/.local/share/ach")
        if not os.path.exists(os.path.join(install_base, ".git")):
            install_base = os.path.expanduser("~/.local/share/sessionlist")
        bin_dir = os.path.expanduser("~/.local/bin")
    if os.path.exists(os.path.join(install_base, ".git")):
        print("Checking for updates...")
        try:
            res = subprocess.run(["git", "-C", install_base, "pull", "--ff-only"], capture_output=True, text=True)
            if res.returncode != 0:
                print(f"{_err()} Update failed:\n{res.stderr.strip() or res.stdout.strip()}")
                return
            print(res.stdout.strip() if res.stdout.strip() else f"{_ok()} ach is already up to date.")

            for root, dirs, files in os.walk(install_base, onerror=lambda _: None):
                for f in files:
                    if f.endswith(".tmp") or f.endswith(".pyc"):
                        try:
                            os.remove(os.path.join(root, f))
                        except OSError:
                            pass
                for d in list(dirs):
                    if d == "__pycache__":
                        shutil.rmtree(os.path.join(root, d), ignore_errors=True)

            cfg_alias = get_ach_alias()
            if cfg_alias and os.path.isdir(bin_dir):
                script_target = os.path.join(install_base, "ach.py")
                try:
                    if sys.platform == "win32":
                        py_exe = sys.executable or "python"
                        with open(os.path.join(bin_dir, f"{cfg_alias}.cmd"), "w", encoding="ascii") as f:
                            f.write(f'@echo off\r\n"{py_exe}" "{script_target}" %*\r\n')
                        with open(os.path.join(bin_dir, f"{cfg_alias}-h.cmd"), "w", encoding="ascii") as f:
                            f.write(f'@echo off\r\n"{py_exe}" "{script_target}" --list %*\r\n')
                        with open(os.path.join(bin_dir, f"{cfg_alias}-m.cmd"), "w", encoding="ascii") as f:
                            f.write(f'@echo off\r\n"{py_exe}" "{script_target}" --menu %*\r\n')
                    else:
                        h_path = os.path.join(bin_dir, f"{cfg_alias}-h")
                        m_path = os.path.join(bin_dir, f"{cfg_alias}-m")
                        base_path = os.path.join(bin_dir, cfg_alias)
                        with open(h_path, "w", encoding="utf-8") as f:
                            f.write(
                                f'#!/bin/sh\nif [ "$#" -eq 0 ]; then\n'
                                f'    exec python3 "{script_target}" --list\nelse\n'
                                f'    exec python3 "{script_target}" "$@"\nfi\n'
                            )
                        with open(m_path, "w", encoding="utf-8") as f:
                            f.write(f'#!/bin/sh\nexec python3 "{script_target}" "$@"\n')
                        os.chmod(h_path, 0o755)
                        os.chmod(m_path, 0o755)
                        if os.path.islink(base_path) or not os.path.exists(base_path):
                            try:
                                os.remove(base_path)
                            except OSError:
                                pass
                            os.symlink(m_path, base_path)
                except Exception:
                    pass

            for stale in ("antig", "antig-h", "antig-m", "ag", "ag-h", "ag-m"):
                if stale != cfg_alias and not stale.startswith(f"{cfg_alias}-"):
                    sp = os.path.join(bin_dir, stale)
                    if os.path.islink(sp):
                        try:
                            os.remove(sp)
                        except OSError:
                            pass
        except Exception as e:
            print(f"Error checking updates: {e}")
    else:
        print("To update, run:")
        print("  curl -fsSL https://raw.githubusercontent.com/AshraArc/ach-cli/main/get.sh | sh")


def _handle_delete(raw_args):
    if not raw_args:
        print("Error: Missing session ID(s) to delete. Example: -d 1,2 or rm 1-3")
        return
    chats = get_all_chats()
    tokens = []
    for item in raw_args:
        tokens.extend(re.split(r"[\s,]+", item.strip()))
    selected = []
    for t in tokens:
        if not t:
            continue
        m = re.match(r"^(\d+)-(\d+)$", t)
        if m:
            start, end = int(m.group(1)), int(m.group(2))
            if start > end:
                start, end = end, start
            for idx in range(start, end + 1):
                if 1 <= idx <= len(chats):
                    target = chats[idx - 1]
                    if target not in selected:
                        selected.append(target)
        elif t.isdigit():
            idx = int(t)
            if 1 <= idx <= len(chats):
                target = chats[idx - 1]
                if target not in selected:
                    selected.append(target)
        else:
            for c in chats:
                if c["id"].startswith(t) and c not in selected:
                    selected.append(c)
    if selected:
        del_ids = [c["id"] for c in selected]
        with FileLock(config.LOCK_FILE):
            report = purge_chats_from_all_storage(del_ids, return_report=True)
        for w in report["warnings"]:
            print(f"Warning: {w}", file=sys.stderr)
        print(f"{_ok()} Deleted {len(report['purged'])} chat(s).")
    else:
        print(f"No chats matched '{' '.join(raw_args)}'.")


def _handle_mv(raw_args):
    if not raw_args:
        print("Usage:")
        print("  ach mv <id|num> [target_dir]")
        print("  ach mv -g, --group <group_name> [target_dir]")
        print("  ach mv --revert <id|num>")
        print("  ach mv --revert -g <group_name>")
        return

    is_revert = "--revert" in raw_args
    clean_args = [a for a in raw_args if a != "--revert"]
    if not clean_args:
        print("Usage: ach mv --revert <id|num> | ach mv --revert -g <group_name>")
        return

    chats = get_all_chats()
    if clean_args[0] in ("-g", "--group"):
        if len(clean_args) < 2:
            print("Error: Missing group name. Example: ach mv -g 'Projects' /path/to/target")
            return
        gname = clean_args[1]
        group_chats = [c for c in chats if c["group"].lower() == gname.lower()]
        if not group_chats:
            print(f"Error: No chats found in group '{gname}'.")
            return
        cids = [c["id"] for c in group_chats]
        if is_revert:
            from .ops import revert_conversations

            rep = revert_conversations(cids)
            for w in rep["warnings"]:
                print(f"Warning: {w}", file=sys.stderr)
            print(f"{_ok()} Reverted {rep['reverted']} chat(s) in group '{gname}' ({rep['unchanged']} unchanged).")
            return
        target_dir = clean_args[2] if len(clean_args) > 2 else os.getcwd()
        try:
            from .adapters import get_adapter
            from .db import set_group_workspace

            tx_cids = []
            skipped_non_agy = 0
            for c in group_chats:
                cli_id = c.get("cli_id") or "antigravity"
                adapter = get_adapter(cli_id)
                can_tx = adapter.capabilities.can_transplant if adapter is not None else (cli_id == "antigravity")
                if can_tx:
                    tx_cids.append(c["id"])
                else:
                    skipped_non_agy += 1
            final_ws = set_group_workspace(gname, target_dir)
            count = 0
            if tx_cids:
                count, final_ws = transplant_conversations(tx_cids, final_ws)
            if skipped_non_agy > 0:
                print(
                    f"Note: {skipped_non_agy} non-Antigravity session(s) kept their original workspace "
                    "(native transplant unsupported)."
                )
            print(f"{_ok()} Successfully moved {count} chat(s) in group '{gname}' to:\n  {final_ws}")
        except Exception as e:
            print(f"Error moving group '{gname}': {e}")
        return
    else:
        target_id = clean_args[0]
        target_dir = clean_args[1] if len(clean_args) > 1 else os.getcwd()
        cid_to_move = None
        chat_title = ""
        if target_id.isdigit():
            idx = int(target_id)
            if not chats:
                print("Error: No recorded chat sessions available.")
                return
            if 1 <= idx <= len(chats):
                cid_to_move = chats[idx - 1]["id"]
                chat_title = chats[idx - 1]["title"]
            else:
                print(f"Error: Chat index {idx} out of range (1-{len(chats)}).")
                return
        else:
            matched = [c for c in chats if c["id"].startswith(target_id)]
            if matched:
                cid_to_move = matched[0]["id"]
                chat_title = matched[0]["title"]
            else:
                print(f"Error: No chat found matching identifier '{target_id}'.")
                return
        if is_revert:
            from .ops import revert_conversations

            rep = revert_conversations([cid_to_move])
            for w in rep["warnings"]:
                print(f"Warning: {w}", file=sys.stderr)
            if rep["reverted"]:
                print(f"{_ok()} Reverted '{chat_title}' to its original workspace.")
            else:
                print(f"No workspace change needed for '{chat_title}'.")
            return
        try:
            _count, final_ws = transplant_conversations([cid_to_move], target_dir)
            print(f"{_ok()} Successfully moved '{chat_title}' to:\n  {final_ws}")
        except Exception as e:
            print(f"Error moving chat '{target_id}': {e}")


def build_parser():
    parser = argparse.ArgumentParser(
        prog="ach",
        description="ach — Archive Chat History (SQLite WAL + FTS5 session manager)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""COMMANDS:
  mv <id|num> [target_dir]       Move/transplant chat to target directory (default: CWD)
  mv -g, --group <name> [dir]    Move all chats in a group to target directory
  mv --revert <id|num|-g NAME>   Revert chat or group to original workspace(s)
  undo                           Undo the most recent move or group migration batch
  -d, --delete, --del, rm <ids>  Delete session(s) non-interactively (e.g. rm 1-3)
  context <id>                   Emit compact cross-CLI context handoff
  sync [--cli NAME] [--remote]   Sync multi-CLI adapters into history.db
  mcp [--profile ID]             Start single-profile local MCP stdio server
  watch [start|stop|status]      Manage background transcript watcher daemon
  init [--force]                 Auto-detect CLIs and scaffold profiles.toml
  doctor [--json]                Run environment, DB, and permissions diagnostics
  backup [--out PATH]            Create a WAL-safe SQLite backup
  reindex                        Rebuild FTS5 full-text search index
  prune --older-than <Nd|Nw>     Prune old sessions (--dry-run / --yes)
  stats [--json]                 Show session analytics by CLI, workspace, and recency
  completions <bash|zsh|fish|pwsh>
                                 Emit shell completion script to stdout
  skill <install|status|uninstall>
                                 Manage cross-CLI SKILL.md auto-discovery

EXAMPLES:
  ach                       Launch interactive menu
  ach -l                    Show 15 most recent sessions
  ach -s "auth bug"         Search transcript contents and titles via FTS5
  ach -s "sqlite" --days 7 --json
                            Composable search + time filter + JSON output
  ach -x 1                  Export session 1 to Markdown
  ach mv 2 ~/projects/api   Move session 2 workspace to ~/projects/api
  ach rm 1-3                Delete sessions 1 through 3""",
    )
    parser.add_argument("-v", "--version", action="store_true", help="Show version information")
    parser.add_argument("-l", "--list", action="store_true", help="Show 15 most recent chats")
    parser.add_argument("-m", "--menu", action="store_true", help="Launch classic interactive menu")
    parser.add_argument("-a", "--all", "--list-all", dest="list_all", action="store_true", help="Show complete uncapped history")
    parser.add_argument("-s", "--search", "--search-cli", dest="search", metavar="QUERY", help="Full-text search (FTS5) across titles, history, and notebooks")
    parser.add_argument("--days", type=_positive_float, metavar="N", help="Filter chats from the last N days")
    parser.add_argument("-H", "--hours", type=_positive_float, metavar="N", help="Filter chats from the last N hours")
    parser.add_argument("--cli", metavar="NAME", help="Filter by AI CLI source (e.g. antigravity, claude-code)")
    parser.add_argument("-p", "--profile", metavar="NAME", help="Select profile(s) for scoped query")
    parser.add_argument("--all-profiles", action="store_true", help="Query across all non-isolated profiles")
    parser.add_argument("--repo", metavar="PATH", help="Filter by workspace / repository path substring")
    parser.add_argument("--tag", metavar="TAG", help="Filter by group / tag name")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Emit machine-readable JSON output")
    parser.add_argument("--verbose", action="store_true", help="Enable debug diagnostics logging")
    parser.add_argument("-x", "--export", nargs="?", const="all", metavar="ID|all", help="Export session(s) directly to Markdown (.md)")
    parser.add_argument("-d", "--delete", "--del", dest="delete", nargs="*", metavar="ID", help="Delete session(s) non-interactively")
    parser.add_argument("--groups-cli", action="store_true", help="List all notebook groups")
    parser.add_argument("--set-title", nargs=2, metavar=("ID", "TITLE"), help="Set clean abstracted session title")
    parser.add_argument("--group-window", nargs="+", metavar="ARG", help="Assign sessions within a time window to a group")
    parser.add_argument("--group-ids", nargs="+", metavar="ARG", help="Assign specific session IDs to a group")
    parser.add_argument("--dir", dest="group_dir", metavar="PATH", default=None, help="Default workspace directory for group assignment")
    parser.add_argument("--no-migrate", action="store_true", help="Assign group without migrating session workspaces")
    parser.add_argument("--update", action="store_true", help="Check and pull latest updates")
    parser.add_argument("--uninstall", action="store_true", help="Uninstall ach and its shortcuts")
    return parser


def main(argv=None):
    configure_stdio()
    raw_argv = list(sys.argv[1:] if argv is None else argv)

    # Subcommand dispatch for positional verbs (`mv`/`move`, `rm`, `update`, `context`, `completions`)
    if raw_argv:
        cmd = raw_argv[0].lower()
        if cmd == "completions":
            if len(raw_argv) < 2:
                print("Usage: ach completions <bash|zsh|fish|pwsh>", file=sys.stderr)
                sys.exit(2)
            try:
                sys.stdout.write(generate_completions(raw_argv[1]))
                sys.stdout.flush()
            except ValueError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                sys.exit(2)
            return
        if cmd in ("mv", "move"):
            setup_logging("--verbose" in raw_argv)
            _handle_mv([a for a in raw_argv[1:] if a != "--verbose"])
            return
        if cmd == "rm":
            setup_logging("--verbose" in raw_argv)
            _handle_delete([a for a in raw_argv[1:] if a != "--verbose"])
            return
        if cmd == "update":
            setup_logging("--verbose" in raw_argv)
            _handle_update()
            return
        if cmd == "context":
            p = argparse.ArgumentParser(prog="ach context")
            p.add_argument("target", help="Chat ID prefix or list number")
            p.add_argument("--max-tokens", type=int, default=2000)
            p.add_argument("--max-chars", type=int, default=None)
            p.add_argument("--include-tools", action="store_true")
            p.add_argument("--no-git", action="store_true")
            p.add_argument("--no-redact", action="store_true")
            p.add_argument("-c", "--copy", action="store_true", help="Copy handoff block to clipboard")
            p.add_argument("--verbose", action="store_true")
            ns = p.parse_args(raw_argv[1:])
            setup_logging(ns.verbose)
            target_id = ns.target
            chats = get_all_chats()
            target = None
            if target_id.isdigit():
                idx = int(target_id)
                if 1 <= idx <= len(chats):
                    target = dict(chats[idx - 1])
            else:
                matched = [c for c in chats if c["id"].startswith(target_id)]
                if matched:
                    target = dict(matched[0])
            if not target:
                print(f"Error: No chat found matching '{target_id}'.", file=sys.stderr)
                sys.exit(1)

            source_path = target.get("source_path") or ""
            cli_id = target.get("cli_id") or "antigravity"
            hydrated_turns = False
            if source_path and os.path.exists(source_path):
                try:
                    from .adapters import get_adapter

                    adapter = get_adapter(cli_id)
                    if adapter is not None:
                        parsed = adapter.parse(source_path)
                        if parsed and parsed.turns:
                            target["turns"] = parsed.turns
                            hydrated_turns = True
                except Exception:
                    pass

            if not hydrated_turns:
                conn = get_db_connection(read_only=True)
                try:
                    row = conn.execute(
                        "SELECT content FROM sessions_fts WHERE conversation_id = ?;", (target["id"],)
                    ).fetchone()
                    if row and row["content"]:
                        target["content"] = row["content"]
                finally:
                    conn.close()

            handoff = format_context(
                target,
                max_tokens=ns.max_tokens,
                max_chars=ns.max_chars,
                include_tools=ns.include_tools,
                check_git=not ns.no_git,
                redact=not ns.no_redact,
            )
            if ns.copy:
                ok_copy, detail = _copy_to_clipboard(handoff)
                if ok_copy:
                    print(f"{_ok()} Copied context handoff to clipboard ({detail}).", file=sys.stderr)
                else:
                    print(f"Warning: {detail}", file=sys.stderr)
            print(handoff)
            return
        if cmd == "sync":
            p = argparse.ArgumentParser(prog="ach sync")
            p.add_argument("--cli", dest="cli_filter", default=None)
            p.add_argument("--remote", action="store_true")
            p.add_argument("--remote-dir", dest="remote_dir", default=None)
            p.add_argument("--push", action="store_true")
            p.add_argument("--pull", action="store_true")
            p.add_argument("--verbose", action="store_true")
            ns = p.parse_args(raw_argv[1:])
            setup_logging(ns.verbose)
            try:
                res = sync_adapters(cli_filter=ns.cli_filter)
            except ValueError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                sys.exit(2)
            if "per_adapter" in res:
                if res["per_adapter"]:
                    summary = ", ".join(f"{k} ({v})" for k, v in res["per_adapter"].items())
                    print(f"{_ok()} Synced {res['synced']} session(s) from {summary}.")
                else:
                    print(f"{_ok()} Synced 0 session(s) (no transcripts found on this machine).")
            else:
                print(f"{_ok()} Synced {res['synced']} session(s) across {', '.join(res['adapters_run'])}.")
            if ns.remote or ns.push or ns.pull or ns.remote_dir:
                remote_dir = (ns.remote_dir or os.environ.get("ACH_REMOTE_DIR", "")).strip()
                if not remote_dir:
                    print("Note: Remote delta sync skipped (set --remote-dir or ACH_REMOTE_DIR to enable).", file=sys.stderr)
                else:
                    from .db import read_sessions
                    from .sync_remote import sync_remote_dir

                    do_push = ns.push or (not ns.pull)
                    do_pull = ns.pull or (not ns.push)
                    try:
                        r_res = sync_remote_dir(
                            remote_dir,
                            read_sessions(),
                            push=do_push,
                            pull=do_pull,
                        )
                    except ValueError as exc:
                        print(f"Error: Remote delta verification failed: {exc}", file=sys.stderr)
                        sys.exit(2)
                    if r_res["pushed_path"]:
                        print(f"{_ok()} Pushed hash-chained envelope: {r_res['pushed_path']}")
                    if do_pull:
                        print(f"{_ok()} Pulled {r_res['pulled']} updated session(s) from {len(r_res['devices_pulled'])} device(s).")
            return
        if cmd == "mcp":
            if len(raw_argv) > 1 and raw_argv[1] == "config":
                p = argparse.ArgumentParser(prog="ach mcp config")
                p.add_argument(
                    "cli",
                    nargs="?",
                    default="claude-code",
                    help="Target CLI (claude-code, codex, antigravity, gemini-cli)",
                )
                p.add_argument("-p", "--profile", default="default")
                ns = p.parse_args(raw_argv[2:])
                try:
                    print(_format_mcp_config(ns.cli, profile=ns.profile))
                except ValueError as exc:
                    print(f"Error: {exc}", file=sys.stderr)
                    sys.exit(2)
                return
            p = argparse.ArgumentParser(prog="ach mcp")
            p.add_argument("-p", "--profile", default="default")
            ns = p.parse_args(raw_argv[1:])
            setup_logging(False)
            try:
                db_path = get_profile_db_path(ns.profile) if ns.profile != "default" else config.HISTORY_DB
            except ValueError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                sys.exit(2)
            server = MCPServer(db_path=db_path, profile_id=ns.profile)
            server.serve_stdio()
            return
        if cmd == "watch":
            action = raw_argv[1].lower() if len(raw_argv) > 1 else "status"
            pid_path = os.path.join(config.DATA_DIR, "watcher.pid")
            pf = PIDFile(pid_path)
            if action == "status":
                running = pf.is_running()
                pid = pf.read()
                print(f"Watcher: {'running (PID ' + str(pid) + ')' if running else 'stopped'}")
            elif action == "stop":
                pid = pf.read()
                if pid and pf.is_running():
                    try:
                        os.kill(pid, 15)
                    except OSError:
                        pass
                pf.remove()
                print(f"{_ok()} Watcher stopped.")
            elif action == "start":
                if pf.is_running():
                    print(f"Watcher is already running (PID {pf.read()}).")
                    return
                from .adapters import list_adapters

                watch_dirs = []
                for adapter in list_adapters():
                    for r in adapter.watch_roots():
                        if r and os.path.isdir(r) and r not in watch_dirs:
                            watch_dirs.append(r)
                if not watch_dirs:
                    watch_dirs = [config.BRAIN_DIR]
                print(f"Watching {len(watch_dirs)} root(s): {', '.join(watch_dirs)}")
                watcher = TranscriptWatcher(watch_dirs, on_change=lambda _p: sync_adapters(), pid_file=pid_path)
                watcher.start(blocking=True)
            else:
                print("Usage: ach watch [start|stop|status]", file=sys.stderr)
                sys.exit(2)
            return
        if cmd == "undo":
            from .ops import undo_last_move

            rep = undo_last_move()
            for w in rep["warnings"]:
                print(f"Warning: {w}", file=sys.stderr)
            if rep["batch_id"]:
                print(f"{_ok()} Undid batch {rep['batch_id']} ({rep['undone']} session(s) restored).")
            else:
                print("Nothing to undo.")
            return
        if cmd == "skill":
            from .skills import get_skill_status, install_skills, uninstall_skills

            sub = raw_argv[1].lower() if len(raw_argv) > 1 else "status"
            if sub == "install":
                p = argparse.ArgumentParser(prog="ach skill install")
                p.add_argument("--cli", dest="cli_targets", action="append", default=None)
                p.add_argument("--all", dest="include_all", action="store_true")
                p.add_argument("--project", action="store_true")
                ns = p.parse_args(raw_argv[2:])
                try:
                    res = install_skills(
                        targets=ns.cli_targets,
                        include_all=ns.include_all,
                        project_dir=os.getcwd() if ns.project else None,
                    )
                except ValueError as exc:
                    print(f"Error: {exc}", file=sys.stderr)
                    sys.exit(2)
                if res["installed"]:
                    print(f"{_ok()} Installed ach SKILL.md to {len(res['installed'])} location(s):")
                    for pth in res["installed"]:
                        print(f"  - {pth}")
                else:
                    print("No supported AI CLI config directories detected (use --all to install everywhere).")
                return
            if sub == "status":
                p = argparse.ArgumentParser(prog="ach skill status")
                p.add_argument("--json", dest="as_json", action="store_true")
                ns = p.parse_args(raw_argv[2:])
                st = get_skill_status()
                if ns.as_json:
                    print(json.dumps(st, indent=2))
                else:
                    for k, info in st.items():
                        state = "up-to-date" if info["up_to_date"] else ("outdated" if info["installed"] else "missing")
                        det = "detected" if info["detected"] else "not detected"
                        print(f"  {k:<12} {det:<13} {state:<11} {info['path']}")
                return
            if sub == "uninstall":
                removed = uninstall_skills()
                print(f"{_ok()} Removed {len(removed)} ach SKILL.md file(s).")
                return
            print("Usage: ach skill <install|status|uninstall>", file=sys.stderr)
            sys.exit(2)
        if cmd == "init":
            p = argparse.ArgumentParser(prog="ach init")
            p.add_argument("--force", action="store_true")
            ns = p.parse_args(raw_argv[1:])
            res = run_init(force=ns.force)
            if res["created"]:
                print(f"{_ok()} Created {res['path']} (detected CLIs: {', '.join(res['detected_clis']) or 'none'})")
            else:
                print(f"Config already exists at {res['path']} (use --force to overwrite).")
            if res.get("skills_installed"):
                print(f"{_ok()} Registered ach SKILL.md in {len(res['skills_installed'])} location(s):")
                for sp in res["skills_installed"]:
                    print(f"  - {sp}")
            return
        if cmd == "doctor":
            p = argparse.ArgumentParser(prog="ach doctor")
            p.add_argument("--json", dest="as_json", action="store_true")
            ns = p.parse_args(raw_argv[1:])
            diag = run_doctor()
            if ns.as_json:
                print(json.dumps(diag, indent=2))
            else:
                print(f"Python: {diag['python_version']} | SQLite: {diag['sqlite_version']} | FTS5: {diag['fts5_available']} | WAL: {diag['wal_mode']}")
                print(f"DB Integrity: {diag['db_integrity']} ({diag['db_path']})")
                print(f"Profiles: {diag['profiles_status']} ({diag['profiles_path']})")
                print(f"Detected CLIs: {', '.join(diag['detected_clis']) or 'none'}")
                print(f"Optional extras: {diag['optional_extras']}")
            return
        if cmd == "backup":
            p = argparse.ArgumentParser(prog="ach backup")
            p.add_argument("--out", default=None)
            ns = p.parse_args(raw_argv[1:])
            try:
                dst = run_backup(out_path=ns.out)
                print(f"{_ok()} Backup created: {dst}")
            except Exception as exc:
                print(f"Error: {exc}", file=sys.stderr)
                sys.exit(1)
            return
        if cmd == "reindex":
            run_reindex()
            print(f"{_ok()} FTS5 index rebuilt.")
            return
        if cmd == "prune":
            p = argparse.ArgumentParser(prog="ach prune")
            p.add_argument("--older-than", required=True)
            p.add_argument("--dry-run", action="store_true")
            p.add_argument("--yes", action="store_true")
            ns = p.parse_args(raw_argv[1:])
            try:
                res = run_prune(ns.older_than, dry_run=ns.dry_run, yes=ns.yes)
            except ValueError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                sys.exit(2)
            if res["dry_run"]:
                if res["requires_yes"]:
                    print(f"Would prune {res['candidate_count']} session(s). Re-run with --yes to confirm.")
                else:
                    print(f"[dry-run] Would prune {res['candidate_count']} session(s).")
            else:
                print(f"{_ok()} Pruned {len(res['purged'])} session(s).")
            return
        if cmd == "stats":
            p = argparse.ArgumentParser(prog="ach stats")
            p.add_argument("--json", dest="as_json", action="store_true")
            ns = p.parse_args(raw_argv[1:])
            st = compute_stats()
            if ns.as_json:
                print(json.dumps(st, indent=2))
            else:
                print(f"Total Sessions: {st['total_sessions']} | Total Messages: {st['total_messages']}")
                print(f"By CLI: {st['by_cli']}")
                print(f"Recency: {st['recency']}")
            return

    if not raw_argv:
        setup_logging(False)
        if os.environ.get("ACH_TUI", "").strip().lower() == "classic":
            run_tui()
        else:
            run_fuzzy_tui()
        return

    parser = build_parser()
    args = parser.parse_args(raw_argv)
    setup_logging(args.verbose)

    if args.menu:
        run_tui()
        return

    if args.version:
        print(f"ach v{VERSION} — Archive Chat History")
        return

    if args.update:
        _handle_update()
        return

    if args.uninstall:
        uninstall_ach()
        return

    if args.set_title:
        set_chat_title(args.set_title[0], args.set_title[1])
        return

    if args.group_window:
        gname = args.group_window[0]
        unit = args.group_window[1].lower() if len(args.group_window) > 1 else "--hours"
        try:
            val = float(args.group_window[2]) if len(args.group_window) > 2 else 1.0
        except ValueError:
            print(f"Error: Invalid numeric window value: {args.group_window[2]!r}", file=sys.stderr)
            sys.exit(2)
        if val <= 0:
            print(f"Error: Window value must be positive, got: {val}", file=sys.stderr)
            sys.exit(2)
        sec = val * 86400 if "day" in unit else val * 3600
        q = args.group_window[4] if len(args.group_window) > 4 and args.group_window[3] == "--match" else None
        smart_group(gname, max_age_seconds=sec, query=q, target_dir=args.group_dir, migrate=not args.no_migrate)
        return

    if args.group_ids:
        gname = args.group_ids[0]
        ids = args.group_ids[1:]
        smart_group(gname, ids=ids, target_dir=args.group_dir, migrate=not args.no_migrate)
        return

    if args.groups_cli:
        list_groups_cli(interactive=False)
        return

    if args.delete is not None:
        _handle_delete(args.delete)
        return

    if args.export is not None:
        target_arg = args.export
        chats = get_all_chats()
        targets = []
        if target_arg.lower() == "all":
            targets = chats
        elif target_arg.isdigit():
            idx = int(target_arg)
            if not chats:
                print("Error: No recorded chat sessions available.")
                return
            if 1 <= idx <= len(chats):
                targets = [chats[idx - 1]]
            else:
                print(f"Error: Chat index {idx} out of range (1-{len(chats)}).")
                return
        else:
            matched = [c for c in chats if c["id"].startswith(target_arg)]
            if matched:
                targets = [matched[0]]
            else:
                print(f"Error: No chat found matching identifier '{target_arg}'.")
                return
        count, edir = do_export_chats(targets)
        print(f"{_ok()} Successfully exported {count} conversation(s) to:\n  {edir}")
        return

    if args.search is not None:
        try:
            profiles = load_profiles_toml()
            if profiles and (args.all_profiles or args.profile):
                req = [p.strip() for p in args.profile.split(",") if p.strip()] if args.profile else None
                matched = search_profiles(args.search, profiles, requested_profiles=req, all_profiles=args.all_profiles)
            else:
                matched = search_sessions_fts(args.search)
                if not matched:
                    chats = get_all_chats()
                    q = args.search.lower()
                    matched = [
                        c for c in chats
                        if q in c["title"].lower() or q in c["group"].lower() or q in c["time_label"].lower()
                    ]
        except (ValueError, PermissionError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(1)
        matched = _apply_filters(matched, args)
        if args.as_json:
            print(json.dumps([_serialize_chat(c) for c in matched], indent=2))
        else:
            print(f"Found {len(matched)} chat(s) matching '{args.search}':")
            render_terminal_table(matched)
        return

    if args.list or args.list_all or args.days is not None or args.hours is not None or args.repo or args.tag or args.cli or args.as_json:
        chats = get_all_chats()
        if args.days is None and args.hours is None and not args.list_all:
            chats = filter_chats_by_default_days(chats)
        chats = _apply_filters(chats, args)
        limit = None if (args.list_all or args.days is not None or args.hours is not None) else 15
        if args.as_json:
            displayed = chats if limit is None else chats[:limit]
            print(json.dumps([_serialize_chat(c) for c in displayed], indent=2))
        else:
            render_terminal_table(chats, limit=limit)
        return

    run_tui()
