"""Hardened multi-account profile routing, isolated DBs, anti-hijack .ach-profile, and scoped auth env."""

import ast
import concurrent.futures
import contextlib
import fnmatch
import json
import os
import re
import stat
import subprocess
from typing import Dict, List, Optional

from . import config
from .config import logger
from .db import init_db, search_sessions_fts

try:
    import tomllib  # Python 3.11+
except ImportError:
    tomllib = None

_VALID_PROFILE_ID_RE = re.compile(r"\A[a-z0-9][a-z0-9_-]{0,62}\Z")

DANGEROUS_ENV_KEYS = frozenset({
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    "PATH",
    "PYTHONPATH",
    "NODE_OPTIONS",
    "BASH_ENV",
    "ENV",
    "IFS",
})

_SCRUB_ENV_PREFIXES = (
    "ANTHROPIC_",
    "OPENAI_",
    "GEMINI_",
    "GOOGLE_",
    "AWS_",
    "AIDER_",
    "CODEX_",
    "CLAUDE_",
)


def validate_profile_id(profile_id: str) -> str:
    """Validate profile_id against ^[a-z0-9][a-z0-9_-]{0,62}$."""
    if not isinstance(profile_id, str) or not _VALID_PROFILE_ID_RE.fullmatch(profile_id):
        raise ValueError(f"Invalid profile ID: {profile_id!r}")
    return profile_id


def validate_cli_env(cli_env: Dict[str, str]) -> Dict[str, str]:
    """Reject dangerous environment injection keys in cli_env."""
    clean: Dict[str, str] = {}
    for k, v in (cli_env or {}).items():
        key = str(k).strip()
        upper = key.upper()
        if upper in DANGEROUS_ENV_KEYS or upper.startswith("DYLD_"):
            raise ValueError(f"Refused dangerous cli_env key: {key!r}")
        clean[key] = str(v)
    return clean


@contextlib.contextmanager
def private_umask():
    """Temporarily set POSIX umask to 0o077 for atomic private file/SQLite creation."""
    if os.name != "posix":
        yield
        return
    old_umask = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(old_umask)


def _parse_toml_fallback(text: str) -> Dict:
    """Minimal stdlib TOML parser for profiles.toml on Python 3.8-3.10."""
    root: Dict = {}
    current = root
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            header = line[1:-1].strip()
            parts = [p.strip().strip('"').strip("'") for p in header.split(".")]
            target = root
            for p in parts:
                target = target.setdefault(p, {})
            current = target
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            key = k.strip().strip('"').strip("'")
            val_str = v.strip()
            if val_str.lower() == "true":
                val = True
            elif val_str.lower() == "false":
                val = False
            else:
                try:
                    val = ast.literal_eval(val_str)
                except Exception:
                    val = val_str.strip('"').strip("'")
            current[key] = val
    return root


def get_profiles_config_path() -> str:
    env_path = os.environ.get("ACH_PROFILES_FILE")
    if env_path:
        return os.path.expanduser(env_path)
    return os.path.expanduser("~/.config/ach/profiles.toml")


def _check_not_group_or_world_writable(path: str) -> None:
    """Refuse symlinked or group/world-writable config files on POSIX."""
    if os.path.islink(path):
        raise PermissionError(f"Refusing symlinked profiles config file: {path}")
    if os.name != "posix":
        return
    st = os.lstat(path)
    if stat.S_IMODE(st.st_mode) & 0o022:
        raise PermissionError(f"Refusing insecure group/world-writable file: {path}")


def load_profiles_toml(path: Optional[str] = None) -> Dict[str, Dict]:
    """Load and validate profile definitions from profiles.toml."""
    cfg_path = path or get_profiles_config_path()
    if not os.path.isfile(cfg_path):
        return {}
    _check_not_group_or_world_writable(cfg_path)
    with open(cfg_path, "rb") as f:
        raw = f.read()
    data = tomllib.loads(raw.decode("utf-8")) if tomllib else _parse_toml_fallback(raw.decode("utf-8"))
    profiles = data.get("profiles", {})
    if not isinstance(profiles, dict):
        return {}
    normalized = {}
    for pid, pcfg in profiles.items():
        if not isinstance(pcfg, dict):
            continue
        validate_profile_id(pid)
        cli_env = validate_cli_env(dict(pcfg.get("cli_env", {})))
        normalized[pid] = {
            "id": pid,
            "root_paths": list(pcfg.get("root_paths", [])),
            "isolated": bool(pcfg.get("isolated", False)),
            "encrypted": bool(pcfg.get("encrypted", False)),
            "sync": str(pcfg.get("sync", "disabled")),
            "cli_env": cli_env,
        }
    return normalized


def harden_profile_permissions(profile_dir: str, db_path: Optional[str] = None) -> None:
    """Enforce POSIX 0700 on profile dir and 0600 on history.db (and WAL/SHM sidecars)."""
    if os.name != "posix":
        return
    try:
        if os.path.isdir(profile_dir):
            os.chmod(profile_dir, 0o700)
        if db_path:
            for cand in (db_path, f"{db_path}-wal", f"{db_path}-shm"):
                if os.path.isfile(cand):
                    os.chmod(cand, 0o600)
    except OSError as exc:
        logger.debug("Permission hardening skipped for %s: %s", profile_dir, exc)


def get_profile_db_path(profile_id: str, base_dir: Optional[str] = None) -> str:
    """Return isolated SQLite path `<base_dir>/profiles/<profile_id>/history.db` with 0700 dir."""
    validate_profile_id(profile_id)
    root = base_dir or config.DATA_DIR
    prof_dir = os.path.join(root, "profiles", profile_id)
    with private_umask():
        os.makedirs(prof_dir, mode=0o700, exist_ok=True)
    db_path = os.path.join(prof_dir, "history.db")
    harden_profile_permissions(prof_dir, db_path if os.path.isfile(db_path) else None)
    return db_path


def _load_trusted_dirs(trusted_dirs_path: Optional[str] = None) -> List[str]:
    path = trusted_dirs_path or os.path.join(config.DATA_DIR, "trusted_dirs.json")
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return [os.path.abspath(os.path.expanduser(d)) for d in data if isinstance(d, str)]
    except Exception:
        return []


def _matches_root_paths(target_dir: str, root_paths: List[str]) -> bool:
    for pattern in root_paths:
        expanded = os.path.abspath(os.path.expanduser(pattern.rstrip("*").rstrip("/")))
        if target_dir == expanded or target_dir.startswith(expanded + os.sep):
            return True
        if fnmatch.fnmatch(target_dir, os.path.expanduser(pattern)):
            return True
    return False


def _find_dot_ach_profile(
    cwd: str,
    profiles: Dict[str, Dict],
    trusted_dirs_path: Optional[str] = None,
) -> Optional[str]:
    """
    Anti-hijack `.ach-profile` resolution:
    - Single-line valid profile ID only.
    - Reject symlinks and group/world-writable files.
    - Directory must match the target profile's `root_paths` or `trusted_dirs.json`.
    - Never auto-activate an `isolated = true` profile.
    """
    trusted_dirs = _load_trusted_dirs(trusted_dirs_path)
    curr = os.path.abspath(cwd)
    while curr and curr != os.path.dirname(curr):
        marker = os.path.join(curr, ".ach-profile")
        if os.path.lexists(marker):
            if os.path.islink(marker):
                logger.warning("Ignoring symlinked .ach-profile at %s", marker)
                return None
            if os.name == "posix":
                st = os.lstat(marker)
                if stat.S_IMODE(st.st_mode) & 0o022:
                    logger.warning("Ignoring group/world-writable .ach-profile at %s", marker)
                    return None
            try:
                with open(marker, "r", encoding="utf-8") as f:
                    lines = [ln.strip() for ln in f.read().splitlines() if ln.strip()]
                if len(lines) != 1:
                    logger.warning("Ignoring multi-line .ach-profile at %s", marker)
                    return None
                pid = validate_profile_id(lines[0])
            except Exception as exc:
                logger.warning("Ignoring invalid .ach-profile at %s: %s", marker, exc)
                return None

            pcfg = profiles.get(pid)
            if not pcfg:
                return None
            if pcfg.get("isolated", False):
                logger.warning("Refusing to auto-activate isolated profile %r via .ach-profile", pid)
                return None
            in_roots = _matches_root_paths(curr, pcfg.get("root_paths", []))
            in_trusted = any(curr == td or curr.startswith(td + os.sep) for td in trusted_dirs)
            if not (in_roots or in_trusted):
                logger.warning("Ignoring untrusted .ach-profile for %r at %s", pid, marker)
                return None
            return pid
        curr = os.path.dirname(curr)
    return None


def resolve_active_profile(
    cwd: Optional[str] = None,
    explicit_profile: Optional[str] = None,
    profiles: Optional[Dict[str, Dict]] = None,
    trusted_dirs_path: Optional[str] = None,
) -> str:
    """
    Resolve active profile in priority order:
    1. explicit `-p <id>`
    2. `ACH_PROFILE` env var
    3. verified `.ach-profile` file walking up from CWD
    4. `root_paths` prefix/glob match in `profiles.toml` (excluding `isolated = true`)
    5. `"default"`
    """
    if explicit_profile:
        return validate_profile_id(explicit_profile.strip())

    env_prof = os.environ.get("ACH_PROFILE", "").strip()
    if env_prof:
        return validate_profile_id(env_prof)

    target_cwd = os.path.abspath(cwd or os.getcwd())
    profs = profiles if profiles is not None else load_profiles_toml()

    marker_prof = _find_dot_ach_profile(target_cwd, profs, trusted_dirs_path=trusted_dirs_path)
    if marker_prof:
        return marker_prof

    for pid, pcfg in profs.items():
        if pcfg.get("isolated", False):
            continue
        if _matches_root_paths(target_cwd, pcfg.get("root_paths", [])):
            return pid

    return "default"


def build_scoped_env(
    profile: Optional[Dict],
    cli_id: Optional[str] = None,
    base_env: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    """
    Build a scoped environment overlay for resuming a session under a profile's auth boundaries:
    1. Scrubs parent AI/cloud credential env vars (`ANTHROPIC_*`, `OPENAI_*`, `GEMINI_*`, etc.).
    2. Validates and applies profile's `cli_env`.
    """
    raw_env = dict(base_env if base_env is not None else os.environ)
    env = {
        k: v for k, v in raw_env.items()
        if not any(k.upper().startswith(pfx) for pfx in _SCRUB_ENV_PREFIXES)
    }
    if not profile:
        return env
    clean_cli_env = validate_cli_env(profile.get("cli_env") or {})
    for k, v in clean_cli_env.items():
        env[k] = os.path.expanduser(v)
    return env


def resolve_query_profiles(
    profiles: Dict[str, Dict],
    requested_profiles: Optional[List[str]] = None,
    all_profiles: bool = False,
    base_dir: Optional[str] = None,
) -> List[str]:
    """
    Single policy gate for cross-profile queries:
    - `--all-profiles` excludes any profile with `isolated = true`.
    - Explicit `-p a,b` rejects mixing an `isolated = true` profile with any other profile.
    """
    if requested_profiles:
        cleaned = [validate_profile_id(p.strip()) for p in requested_profiles if p.strip()]
        if len(cleaned) > 1:
            for pid in cleaned:
                if (profiles.get(pid) or {}).get("isolated", False):
                    raise ValueError(
                        f"Policy violation: isolated profile {pid!r} cannot be mixed in multi-profile query {cleaned}."
                    )
        return [
            pid for pid in cleaned
            if pid in profiles or os.path.isfile(get_profile_db_path(pid, base_dir=base_dir))
        ]
    if all_profiles:
        return [pid for pid, pcfg in profiles.items() if not pcfg.get("isolated", False)]
    return []


def _search_single_profile(pid: str, db_path: str, query: str) -> List[Dict]:
    if not os.path.isfile(db_path):
        return []
    init_db(db_path=db_path)
    hits = search_sessions_fts(query, db_path=db_path)
    for h in hits:
        h["profile_id"] = pid
    return hits


def search_profiles(
    query: str,
    profiles: Dict[str, Dict],
    requested_profiles: Optional[List[str]] = None,
    all_profiles: bool = False,
    base_dir: Optional[str] = None,
) -> List[Dict]:
    """Parallel read-only FTS5 search across policy-approved profile DBs."""
    target_ids = resolve_query_profiles(
        profiles,
        requested_profiles=requested_profiles,
        all_profiles=all_profiles,
        base_dir=base_dir,
    )
    if not target_ids:
        return []

    results: List[Dict] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(8, len(target_ids)))) as pool:
        futures = {
            pool.submit(_search_single_profile, pid, get_profile_db_path(pid, base_dir=base_dir), query): pid
            for pid in target_ids
        }
        for fut in concurrent.futures.as_completed(futures):
            try:
                results.extend(fut.result())
            except Exception as exc:
                logger.debug("Cross-profile search error for %s: %s", futures[fut], exc)

    results.sort(key=lambda r: r.get("mtime", 0.0), reverse=True)
    return results


def compute_auto_tags(cli_id: str, workspace_path: str = "", branch: Optional[str] = None) -> List[str]:
    """Generate canonical auto-tags: cli:<name>, repo:<name>, branch:<name>."""
    tags = [f"cli:{cli_id}"]
    if workspace_path:
        repo_name = os.path.basename(os.path.normpath(workspace_path))
        if repo_name:
            tags.append(f"repo:{repo_name}")
        if branch is None and os.path.isdir(os.path.join(workspace_path, ".git")):
            try:
                res = subprocess.run(
                    ["git", "-C", workspace_path, "rev-parse", "--abbrev-ref", "HEAD"],
                    capture_output=True,
                    text=True,
                    timeout=1.0,
                )
                if res.returncode == 0 and res.stdout.strip():
                    branch = res.stdout.strip()
            except Exception:
                pass
    if branch:
        tags.append(f"branch:{branch}")
    return tags


def deduplicate_sessions(sessions: List[Dict]) -> List[Dict]:
    """Deduplicate sessions by exact `uid` (or `id`) and `content_hash`."""
    seen_uids = set()
    seen_hashes = set()
    unique = []
    for s in sessions:
        uid = s.get("uid") or s.get("id")
        chash = s.get("content_hash")
        if uid and uid in seen_uids:
            continue
        if chash and chash in seen_hashes:
            continue
        if uid:
            seen_uids.add(uid)
        if chash:
            seen_hashes.add(chash)
        unique.append(s)
    return unique
