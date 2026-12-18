"""Configuration, path discovery, workspace resolution, text sanitization, and logging."""

import glob
import json
import logging
import os
import re
import shutil
from datetime import datetime, timedelta

logger = logging.getLogger("ach")


def setup_logging(verbose=False):
    """Configure ach package logging (silent by default unless --verbose or ACH_DEBUG=1)."""
    debug_env = os.environ.get("ACH_DEBUG", "").strip().lower() in ("1", "true", "yes")
    level = logging.DEBUG if (verbose or debug_env) else logging.WARNING
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("[ach %(levelname)s] %(message)s"))
        logger.addHandler(handler)
    logger.setLevel(level)
    return logger


def get_data_dir():
    # 1. Environment variable override
    for env_var in ("ACH_DATA_DIR", "SESSIONLIST_DATA_DIR"):
        if os.environ.get(env_var) and os.path.isdir(os.environ.get(env_var)):
            return os.environ.get(env_var)

    # 2. Look upwards from CWD for active workspace root containing .agents or .gemini
    try:
        curr = os.path.abspath(os.getcwd())
        while curr and curr != os.path.dirname(curr):
            agents_dir = os.path.join(curr, ".agents")
            if os.path.isdir(agents_dir):
                legacy_target = os.path.join(agents_dir, "sessionlist_data")
                target = legacy_target if os.path.isdir(legacy_target) else os.path.join(agents_dir, "ach_data")
                try:
                    os.makedirs(target, exist_ok=True)
                    test = os.path.join(target, ".write_test")
                    with open(test, "w") as f:
                        f.write("1")
                    os.remove(test)
                    return target
                except Exception:
                    pass
            curr = os.path.dirname(curr)
    except Exception:
        pass

    # 3. Dynamic lookup relative to this package
    try:
        script_dir = os.path.dirname(os.path.abspath(__file__))
        cand_root = os.path.abspath(os.path.join(script_dir, "..", "..", ".."))
        legacy_agents = os.path.join(cand_root, ".agents", "sessionlist_data")
        cand_agents = legacy_agents if os.path.isdir(legacy_agents) else os.path.join(cand_root, ".agents", "ach_data")
        if os.path.isdir(os.path.dirname(cand_agents)):
            try:
                os.makedirs(cand_agents, exist_ok=True)
                test = os.path.join(cand_agents, ".write_test")
                with open(test, "w") as f:
                    f.write("1")
                os.remove(test)
                return cand_agents
            except Exception:
                pass
    except Exception:
        pass

    # 4. Standard persistent fallbacks across Linux, macOS, WSL
    home = os.path.expanduser("~")
    fallbacks = [
        os.path.join(home, ".gemini", "antigravity-cli", "plugin_data", "ach"),
        os.path.join(home, ".config", "ach"),
        os.path.join(home, ".cache", "ach"),
        "/tmp/ach",
    ]
    for p in fallbacks:
        try:
            os.makedirs(p, exist_ok=True)
            test_file = os.path.join(p, ".write_test")
            with open(test_file, "w") as f:
                f.write("1")
            os.remove(test_file)
            return p
        except Exception:
            continue
    return "/tmp"


def get_brain_dir():
    if os.environ.get("AGY_BRAIN_DIR") and os.path.isdir(os.environ.get("AGY_BRAIN_DIR")):
        return os.environ.get("AGY_BRAIN_DIR")

    home = os.path.expanduser("~")
    candidates = [
        os.path.join(home, ".gemini", "antigravity-cli", "brain"),
        os.path.join(home, ".config", "antigravity-cli", "brain"),
        os.path.join(home, ".antigravity", "brain"),
        os.path.join(os.environ.get("XDG_DATA_HOME", os.path.join(home, ".local", "share")), "antigravity-cli", "brain"),
    ]
    for c in candidates:
        if os.path.isdir(c):
            return c
    return os.path.join(home, ".gemini", "antigravity-cli", "brain")


DATA_DIR = get_data_dir()
HISTORY_DB = os.path.join(DATA_DIR, "history.db")
LOCK_FILE = os.path.join(DATA_DIR, "history.lock")
CONFIG_FILE = os.path.join(DATA_DIR, "config.json")
BRAIN_DIR = get_brain_dir()
WORKSPACES_FILE = os.path.join(DATA_DIR, "workspaces.json")


def load_workspaces():
    try:
        with open(WORKSPACES_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_workspace(cid, path):
    data = load_workspaces()
    data[cid] = path
    try:
        tmp = WORKSPACES_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, WORKSPACES_FILE)
    except Exception as exc:
        logger.debug("Failed to save workspace %s: %s", cid, exc)


def detect_antigravity_root():
    """Detects primary Antigravity workspace root."""
    if os.environ.get("AGY_ROOT") and os.path.isdir(os.environ.get("AGY_ROOT")):
        return os.path.abspath(os.environ.get("AGY_ROOT"))

    antig_candidates = [
        os.path.expanduser("~/anti-g"),
        os.path.join(os.path.expanduser("~"), "antigravity"),
    ]
    for cand in antig_candidates:
        if os.path.isdir(cand):
            return os.path.abspath(cand)

    for p in [
        os.path.expanduser("~/.zshrc"),
        os.path.expanduser("~/.zprofile"),
        os.path.expanduser("~/.bashrc"),
        os.path.expanduser("~/.profile"),
    ]:
        if os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        m = re.search(r'export\s+(?:AGY_ROOT|ANTIGRAVITY_ROOT)=["\']?([^"\'\s]+)', line)
                        if m and os.path.isdir(m.group(1)):
                            return os.path.abspath(m.group(1))
            except Exception:
                pass

    try:
        curr = os.path.abspath(os.getcwd())
        while curr and curr != os.path.dirname(curr):
            if os.path.isdir(os.path.join(curr, ".agents")) or os.path.isdir(os.path.join(curr, ".gemini")):
                return curr
            curr = os.path.dirname(curr)
    except Exception:
        pass

    return None


def infer_workspace(cid):
    """Best-effort guess of a chat's folder from the directories its tools ran in."""
    counts = {}
    fpath = os.path.join(BRAIN_DIR, cid, ".system_generated", "logs", "transcript_full.jsonl")
    if not os.path.exists(fpath):
        fpath = os.path.join(BRAIN_DIR, cid, ".system_generated", "logs", "transcript.jsonl")
    pat = re.compile(r'"(?:Cwd|cwd)":\s*"(/[^"]+)"|\bcd (/[^\s"&;\\]+)')
    try:
        with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                for m in pat.finditer(line):
                    d = m.group(1) or m.group(2)
                    if d and os.path.isdir(d):
                        counts[d] = counts.get(d, 0) + 1
    except Exception:
        return None
    return max(counts, key=counts.get) if counts else None


def scan_project_workspaces(root=None):
    """Discovers project workspaces under the given root."""
    if not root:
        root = detect_antigravity_root()
    if not root or not os.path.isdir(root):
        return []

    projects_dir = os.path.join(root, "projects")
    if not os.path.isdir(projects_dir):
        return []

    candidates = []
    seen = set()
    ignore = {"__pycache__", "node_modules", ".git", ".idea", ".vscode"}

    for dirpath, dirnames, _filenames in os.walk(projects_dir):
        dirnames[:] = [d for d in dirnames if d not in ignore and not d.startswith(".")]
        if os.path.isdir(os.path.join(dirpath, ".git")):
            candidates.append(dirpath)
            seen.add(dirpath)

    for dirpath, dirnames, _filenames in os.walk(projects_dir):
        dirnames[:] = [d for d in dirnames if d not in ignore and not d.startswith(".")]
        if dirpath != projects_dir and dirpath not in seen:
            rel = os.path.relpath(dirpath, projects_dir)
            parts = rel.split(os.sep)
            if any(dirpath.startswith(c + os.sep) for c in candidates):
                continue
            if len(parts) == 1 or (len(parts) == 2 and parts[0].startswith("v")):
                candidates.append(dirpath)
                seen.add(dirpath)

    return candidates


def get_recent_workspaces(limit=10):
    seen = set()
    recent = []

    workspaces = load_workspaces()
    for ws in reversed(list(workspaces.values())):
        if ws and os.path.isdir(ws) and ws not in seen:
            seen.add(ws)
            recent.append(ws)

    for cid_folder in glob.glob(os.path.join(BRAIN_DIR, "*")):
        cid = os.path.basename(cid_folder)
        if cid not in workspaces:
            inferred = infer_workspace(cid)
            if inferred and os.path.isdir(inferred):
                save_workspace(cid, inferred)
                if inferred not in seen:
                    seen.add(inferred)
                    recent.append(inferred)

    root = detect_antigravity_root()
    if root:
        for pdir in scan_project_workspaces(root):
            if pdir not in seen and os.path.isdir(pdir):
                seen.add(pdir)
                recent.append(pdir)

    return recent[:limit]


def resolve_workspace(cid):
    ws = load_workspaces().get(cid)
    if ws and os.path.isdir(ws):
        return ws
    ws = infer_workspace(cid)
    if ws:
        save_workspace(cid, ws)
        return ws
    return None


def get_all_data_dirs():
    """Returns all known ach data directories (active and mirrors)."""
    home = os.path.expanduser("~")
    dirs = [
        DATA_DIR,
        os.path.join(home, ".gemini", "antigravity-cli", "plugin_data", "ach"),
        os.path.join(home, ".gemini", "antigravity-cli", "plugin_data", "sessionlist"),
    ]
    root = detect_antigravity_root()
    if root:
        dirs.append(os.path.join(root, ".agents", "ach_data"))
        dirs.append(os.path.join(root, ".agents", "sessionlist_data"))
    unique_dirs = []
    seen = set()
    for d in dirs:
        norm = os.path.abspath(d)
        if norm not in seen:
            seen.add(norm)
            unique_dirs.append(norm)
    return unique_dirs


def clean_text(text):
    if not text:
        return ""
    text = re.sub(r"<USER_SETTINGS_CHANGE>[\s\S]*?</USER_SETTINGS_CHANGE>", "", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = text.replace("\t", " ").replace("\n", " ").replace("\r", " ")
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def sanitize_markdown(text):
    """Sanitize transcript content for Markdown export while preserving newlines and code blocks."""
    if not text:
        return ""
    text = re.sub(r"<USER_SETTINGS_CHANGE>[\s\S]*?</USER_SETTINGS_CHANGE>", "", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.strip()


def get_relative_date_label(dt, now):
    today_start = datetime(now.year, now.month, now.day)
    yesterday_start = today_start - timedelta(days=1)

    if dt >= today_start:
        return "Today"
    elif dt >= yesterday_start:
        return "Yesterday"
    else:
        days_ago = (today_start - datetime(dt.year, dt.month, dt.day)).days
        if days_ago <= 20:
            return f"{days_ago} days ago"
        else:
            return dt.strftime("%b %d")


def load_config(config_path=None):
    path = config_path if config_path else CONFIG_FILE
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except Exception as exc:
            logger.debug("Failed to load config %s: %s", path, exc)
    return {}


def get_default_days(config_path=None):
    cfg = load_config(config_path)
    try:
        days = float(cfg.get("default_days", 0) or 0)
        return days if days > 0 else 0
    except (TypeError, ValueError):
        return 0


def filter_chats_by_default_days(chats, config_path=None, now_ts=None):
    days = get_default_days(config_path)
    if days <= 0:
        return chats
    now = now_ts if now_ts is not None else datetime.now().timestamp()
    return [c for c in chats if (now - c["mtime"]) <= (days * 86400)]


def get_ach_alias(config_path=None):
    """Resolve the Ach! launcher alias (never returns 'agy' or 'antigravity')."""
    cfg = load_config(config_path)
    for key in ("ach_alias", "alias", "cli_command"):
        val = str(cfg.get(key, "") or "").strip()
        if val and val.lower() not in ("agy", "antigravity"):
            return val
    return "ach"


def detect_cli_command():
    """Robust multi-tier resolution for the target Antigravity CLI binary."""
    candidates = []

    if os.environ.get("AGY_CMD"):
        candidates.append(os.environ.get("AGY_CMD"))

    cfg = load_config()
    if cfg.get("cli_command"):
        candidates.append(cfg["cli_command"])

    candidates.extend(["agy", "antigravity", "ag", "antig"])

    home = os.path.expanduser("~")
    candidates.extend([
        os.path.join(home, ".local", "bin", "agy"),
        os.path.join(home, "bin", "agy"),
        "/usr/local/bin/agy",
        "/usr/bin/agy",
    ])

    for cmd in candidates:
        if not cmd:
            continue
        parts = cmd.split()
        binary = parts[0]
        if os.path.isfile(binary) and os.access(binary, os.X_OK):
            return cmd
        if shutil.which(binary):
            return cmd

    return "agy"
