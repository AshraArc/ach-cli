# Ach! v3 -> v4 Master Implementation Plan (Hardened Edition)

> **Note**: This is a hardened copy of `ach-v3-master-plan.md` incorporating loophole-free security, isolation, redaction, handoff, sync, and MCP mitigations. The original plan remains untouched.

**Scope**: End-to-end roadmap transforming `ach-cli` (`v2.2.1`, single-file Antigravity session manager) into a **multi-account, multi-CLI, local-first AI session memory manager** (`v3`) and **encrypted, synced, MCP-enabled memory hub** (`v4`).

**Baseline**: `projects/v2.2.1/ach-cli` — 2,388-LOC single-file Python stdlib monolith (`ach.py`), SQLite WAL + FTS5 (`history.db`), 26 passing `unittest` tests across 5 files, 24 tracked (+3 untracked) files on `main`.

---

## Non-Goals / Out of Scope

To prevent scope creep across the v3 -> v4 roadmap, the following are explicitly **out of scope**:
- **Hosted SaaS or central sync server**: Sync is strictly client-side and user-owned (Git, S3/R2, Syncthing).
- **Real-time multi-user collaboration**: `ach` is a personal/local-first memory manager, not a shared team chat platform.
- **Desktop GUI / Electron app**: Terminal-first CLI + TUI + MCP server only.
- **Automatic LLM-based summarization during background indexing**: Indexing remains offline, deterministic, fast, and zero-cost.

---

## Non-Functional Requirements (Performance Budgets)

| Metric | Target | Enforcement / Strategy |
| :--- | :--- | :--- |
| **CLI Cold Start (`ach --help` / `ach -l`)** | `< 50 ms` | Lazy-import adapters and optional extras; zero-dep stdlib core. |
| **FTS5 Query (10k sessions)** | `< 10 ms` p95 | SQLite WAL + FTS5 `bm25()`, indexed metadata columns. |
| **Incremental Sync (no changes)** | `< 30 ms` | mtime/cursor short-circuiting before file parsing. |
| **Background Watcher RSS Memory** | `< 40 MB` | Lightweight `watchdog` daemon with bounded buffers and log rotation. |

---

## Master Overview Flowchart

```mermaid
flowchart TD
    V2["Baseline: ach-cli v2.2.1 (Single-file Antigravity Monolith)"]
    S1["Step 1: Git main Hygiene (27 -> ~15 files, orphan gh-pages)"]
    S2["Step 2: Critical v2.2.1 Bug Fixes (WAL backup, --update, config drift)"]
    S3["Step 3: Modularization & CLI Ergonomics (ach/ pkg, argparse, --json, snippets)"]
    S4["Step 4: Pluggable Multi-CLI Adapters & Secret Redaction"]
    S5["Step 5: Multi-Account Profiles & Per-Profile Isolated Storage"]
    S6["Step 6: Fuzzy Split-Pane TUI & Cross-CLI Context Handoff"]
    V3["Milestone: ach-cli v3.0 (Multi-Account, Multi-CLI Local-First)"]
    S7["Step 7: SQLCipher, Encrypted Delta Sync, FS Watcher & Local MCP Hub"]
    V4["Milestone: ach-cli v4.0 (Synced Cross-Agent Memory Hub)"]

    V2 --> S1 --> S2 --> S3 --> S4 --> S5 --> S6 --> V3 --> S7 --> V4
```

---

## Step 1: Git `main` Branch Cleanup & Hygiene

### Goal
Slim the `main` branch of `projects/v2.2.1/ach-cli` from **24 tracked (+3 untracked) files down to ~15 clean code/packaging files**, eliminate redundant installer/uninstaller scripts, move GitHub Pages to an orphan branch, and harden `.gitignore` without losing git history.

### Flowchart
```mermaid
flowchart LR
    M0["main: 24 tracked + 3 untracked"] --> R1["Remove install.* & uninstall.* (-4 files)"]
    R1 --> R2["Move v2.2.1.md to GitHub Release (-1 file)"]
    R2 --> R3["Move docs/ & pages.yml to orphan gh-pages (-5 files)"]
    R3 --> R4["Merge publish.yml into release.yml (-1 file)"]
    R4 --> R5["Harden .gitignore (dist, build, *.db-wal, *.lock)"]
    R5 --> M1["Clean main: ~15 pure code & packaging files"]
```

### Exact Files / Modules Affected
- **Remove from `main`**: `install.sh`, `install.ps1`, `uninstall.sh`, `uninstall.ps1`, `v2.2.1.md`
- **Move to orphan `gh-pages` branch**: `docs/index.html`, `docs/google04c5556c23e66695.html`, `docs/robots.txt`, `docs/sitemap.xml`, `.github/workflows/pages.yml`
- **Consolidate**: `.github/workflows/publish.yml` -> merge into `.github/workflows/release.yml`, then remove `publish.yml`
- **Edit**: `.gitignore`, `README.md` (update install instructions if needed)

### Detailed Sub-steps
1. **Verify tag preservation**: Confirm `v1.2.0`, `v2.0.0`, `v2.2.0`, and `v2.2.1` tags exist so removed scripts and release notes remain accessible in git history.
2. **Create orphan `gh-pages` branch**: Check out an orphan `gh-pages` branch containing `docs/index.html`, `docs/google04c5556c23e66695.html`, `docs/robots.txt`, and `docs/sitemap.xml`; configure GitHub Pages to serve from `gh-pages` root.
3. **Prune `main`**:
   - Delete `install.sh`, `install.ps1` (duplicated by `get.sh`/`get.ps1` and `pyproject.toml` `uv`/`pipx`). *Breaking-change policy*: either keep thin deprecation shims pointing to `get.sh`/`get.ps1` for one minor release or explicitly document the URL removal in release notes.
   - Delete `uninstall.sh`, `uninstall.ps1` (duplicated by `ach --uninstall`).
   - Delete `v2.2.1.md` after attaching its contents to the `v2.2.1` GitHub Release.
   - Remove `docs/` and `.github/workflows/pages.yml` from `main`.
4. **Consolidate workflows**: Merge PyPI/package publishing steps from `.github/workflows/publish.yml` into `.github/workflows/release.yml` and remove `publish.yml`.
5. **Harden `.gitignore`**: Append `dist/`, `build/`, `*.egg-info/`, `.pytest_cache/`, `*.db`, `*.db-wal`, `*.db-shm`, `*.lock`.

### Verification / Exit Criteria
- `git ls-files | wc -l` on `main` is `<= 16` (target ~15).
- `git status` is clean with zero untracked build/docs artifacts.
- CI (`ci.yml`) runs a 3-OS (`ubuntu-latest`, `macos-latest`, `windows-latest`) × supported Python versions matrix and all 26 existing `unittest` tests pass on `main`.
- GitHub Pages serves cleanly from the `gh-pages` branch.

---

## Step 2: Critical `v2.2.1` Bug Fixes

### Goal
Eliminate all high-severity correctness, data-safety, and portability bugs in `ach.py` before refactoring into a multi-CLI package.

### Flowchart
```mermaid
flowchart TD
    B0["v2.2.1 ach.py Audit Findings"]
    B1["Fix --update alias collision (do not overwrite agy)"]
    B2["Replace shutil.copy2 with sqlite3.Connection.backup()"]
    B3["Wire default_days config setting into list/query path"]
    B4["Unify config key (cli_command vs alias) & plugin_data/ach"]
    B5["Remove hardcoded /mnt/a/anti-g paths & dead GROUPS_FILE"]
    B6["Preserve newlines & code blocks in Markdown export"]
    B7["Regression Tests (all 26 + new bugfix tests pass)"]

    B0 --> B1 --> B7
    B0 --> B2 --> B7
    B0 --> B3 --> B7
    B0 --> B4 --> B7
    B0 --> B5 --> B7
    B0 --> B6 --> B7
```

### Exact Files / Modules Affected
- `ach.py` (specifically L92, L141, L382, L979-980, L1552, L1597, L1646, L1836, L2105)
- `tests/test_core.py`, `tests/test_sqlite_engine.py`, `tests/test_cli.py`

### Detailed Sub-steps
1. **Fix `--update` alias collision (`ach.py:2105`)**: Separate the target AI binary (`agy`) from the `ach` wrapper alias (`ach_alias`, defaulting to `"ach"` or `cfg["cli_command"]`) so `--update` never overwrites `~/.local/bin/agy`.
2. **WAL-safe SQLite backups (`ach.py:1646`)**: Replace `shutil.copy2` in `backup_history_log()` with `src_conn.backup(dst_conn)` (Python stdlib `sqlite3.Connection.backup()`), ensuring atomic, consistent snapshots under WAL mode.
3. **Wire `default_days` (`ach.py:1597`)**: Read `default_days` from `config.json` in default list/dashboard views when no explicit `--days`/`--hours`/`--all` flag is supplied.
4. **Unify config keys & data paths (`ach.py:1836`)**: Standardize on `cli_command` across installers, settings, and `--uninstall` (with fallback read of `alias` for backward compatibility). Standardize default plugin data directory to `plugin_data/ach` (removing `plugin_data/sessionlist` drift).
5. **Remove hardcoded paths & dead constants**: Remove hardcoded `/mnt/a/anti-g` (L141, L979-980, L1552) in favor of env (`AGY_ROOT`) and CWD ancestor discovery; remove unused `GROUPS_FILE` (L92).
6. **Fix Markdown export (`do_export_chats`)**: Stop running single-line `clean_text()` on exported Markdown transcripts. Use a dedicated `sanitize_markdown()` helper that strips internal XML tags (`<USER_SETTINGS_CHANGE>`) while preserving newlines, indentation, and fenced code blocks.
7. **Cross-platform process resume**: Use `os.execvp` on POSIX and `sys.exit(subprocess.run(cmd, env=env).returncode)` on Windows (`sys.platform == "win32"`) so interactive sessions and exit codes work reliably on all OSes.

### Verification / Exit Criteria
- Unit tests verify: `--update` targets `ach` (never `agy`), backup produces a valid SQLite DB during active WAL writes, `default_days` filters default listings, `--uninstall` resolves `cli_command`, and `ach -x` preserves multi-line code blocks.
- `grep -rn "/mnt/a/anti-g" ach.py` returns 0 matches.

---

## Step 3: Modularization & CLI Ergonomics

### Goal
Break the 2,388-LOC `ach.py` monolith into a clean, maintainable `ach/` Python package with `argparse` composable flags, `--json` machine-readable output, real FTS5 `snippet()` support, cross-platform file locking, and `--verbose` diagnostics.

### Flowchart
```mermaid
flowchart TD
    Mono["ach.py (2,388 LOC Monolith)"] --> Pkg["ach/ Package"]
    Pkg --> Cfg["ach/config.py (paths, config, logging)"]
    Pkg --> DB["ach/db.py (SQLite WAL, FTS5 + snippet())"]
    Pkg --> Lock["ach/lock.py (flock on Unix, msvcrt on Windows)"]
    Pkg --> Ops["ach/ops.py (export, mv, rm, titling)"]
    Pkg --> CLI["ach/cli.py (argparse, composable flags, --json)"]
    Pkg --> TUI["ach/tui.py (interactive dashboard)"]
    CLI --> Entry["pyproject.toml: ach = ach.cli:main"]
```

### Exact Files / Modules Affected
- **New package**: `ach/__init__.py`, `ach/config.py`, `ach/lock.py`, `ach/db.py`, `ach/sync.py`, `ach/ops.py`, `ach/cli.py`, `ach/tui.py`
- **Compatibility shim**: `ach.py` (thin entrypoint calling `ach.cli:main` for direct `python3 ach.py` invocations)
- **Updated**: `pyproject.toml`, `skills/ach/SKILL.md`, `tests/*`

### Detailed Sub-steps
1. **Package split**: Extract cohesive modules (`config`, `lock`, `db`, `sync`, `ops`, `cli`, `tui`) while keeping zero third-party runtime dependencies for the core engine.
2. **Replace hand-rolled `sys.argv` with `argparse`**:
   - Support composable flags: e.g., `ach -s "oauth" --days 14 --group backend --json`.
   - Validate integer flags (`--days`, `--hours`) cleanly without raw `ValueError` tracebacks; reject unknown flags with exit code 2 instead of silently opening the TUI.
   - Add `--json` output for scripting and agent skills, while preserving the 76-col pre-formatted table as the default human/in-chat fast path.
3. **Real FTS5 snippets**: Update `search_sessions_fts()` in `ach/db.py` to select `snippet(sessions_fts, 4, '[', ']', '...', 18)` so `-s` / `/find` / `/recall` return actual contextual match excerpts.
4. **Cross-platform locking (`ach/lock.py`)**: Keep `fcntl.flock` on POSIX and add `msvcrt.locking` fallback on Windows so multi-terminal writes are safe on all OSes.
5. **Structured logging (`--verbose` / `ACH_DEBUG=1`)**: Replace silent `except Exception: pass` blocks in sync/DB paths with Python `logging` (silent by default, detailed diagnostics with `--verbose`).

### Verification / Exit Criteria
- `ach -s "sqlite" --days 7 --json` returns valid JSON with `snippet` fields.
- Unknown flags (`ach --bogus`) exit non-zero with usage message.
- All existing 26 tests migrated to `ach/` imports + new tests for `argparse`, `--json`, `snippet()`, and Windows/POSIX lock abstraction pass across the 3-OS CI matrix (`ubuntu-latest`, `macos-latest`, `windows-latest`).
- CLI cold start (`ach --help` / `ach -l`) stays `< 50 ms`.

---

## Step 4: Pluggable Multi-CLI Adapter Engine & Secret Redaction

### Goal
Decouple `ach` from Antigravity-only ingestion by introducing a `BaseAdapter` plugin contract, a canonical `NormalizedSession` schema, adapters for the top 5 AI CLIs, and a pre-index secret redaction pipeline.

### Flowchart
```mermaid
flowchart LR
    subgraph Sources["AI CLI Transcript Sources"]
        AGY["Antigravity (summaries.db + brain/*.jsonl)"]
        CC["Claude Code (~/.claude/projects/*.jsonl)"]
        CDX["Codex CLI (~/.codex/sessions/*.jsonl)"]
        GEM["Gemini CLI (~/.gemini/tmp/*/chats/*.json)"]
        AID["Aider (.aider.chat.history.md)"]
    end

    subgraph Engine["Adapter & Normalizer Pipeline"]
        REG["AdapterRegistry (Capability Flags)"]
        NORM["NormalizedSession (uid = sha256(profile:cli:native_id))"]
        RED["Secret Redactor (Regex + Entropy Scrubber)"]
    end

    STORE["SQLite WAL + FTS5 (sessions + sessions_fts)"]

    AGY --> REG
    CC --> REG
    CDX --> REG
    GEM --> REG
    AID --> REG
    REG --> NORM --> RED --> STORE
```

### Exact Files / Modules Affected
- **New**: `ach/adapters/__init__.py`, `ach/adapters/base.py`, `ach/adapters/antigravity.py`, `ach/adapters/claude_code.py`, `ach/adapters/codex.py`, `ach/adapters/gemini_cli.py`, `ach/adapters/aider.py`
- **New**: `ach/redact.py`
- **Updated**: `ach/db.py` (schema migration v2 -> v3 adding `uid`, `cli_id`, `native_id`, `git_repo_id`, `content_hash`, `model_tags`), `ach/sync.py`, `ach/cli.py` (add `--cli <name>` filter and `--redact` export flag)

### Detailed Sub-steps
1. **Define `BaseAdapter`, Capability Flags & Fault Isolation (`ach/adapters/base.py`)**:
   - Methods: `detect_sources(profile)`, `scan_modified(cursor)`, `parse(ref) -> NormalizedSession`, `resume_cmd(session, profile) -> list[str]`.
   - Capabilities dataclass: `can_resume`, `can_delete`, `can_transplant` (gracefully disables unsupported ops per CLI).
   - **Fault-isolation contract (schema-drift resilience)**: Malformed JSON/JSONL lines or unknown event types must log a warning (visible under `--verbose`) and skip the bad record rather than aborting the entire sync.
2. **Canonical `NormalizedSession` schema**:
   - `uid = sha256(f"{profile_id}:{cli_id}:{native_id}")` (collision-free primary key).
   - Fields: `uid`, `native_id`, `profile_id`, `cli_id`, `workspace_path`, `git_repo_id`, `git_branch`, `git_head_sha`, `title`, `created_at`, `updated_at`, `turn_count`, `model_tags`, `source_path`, `source_mtime`, `content_hash`, `turns[]` (`seq`, `role`, `text`, `tool_name`, `ts`).
3. **Implement 5 Core Adapters**:
   - `antigravity`: `conversation_summaries.db` + `brain/<cid>/.../transcript*.jsonl`; resume `agy --conversation <id>` (supports `resume`, `delete`, `transplant`).
   - `claude-code`: `~/.claude/projects/<encoded-cwd>/<uuid>.jsonl`; resume `claude --resume <id>`.
   - `codex`: `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`; resume `codex resume <id>`.
   - `gemini-cli`: `~/.gemini/tmp/<project-hash>/chats/session-*.json`; resume `gemini --resume <id>`.
   - `aider`: `<workspace>/.aider.chat.history.md` (markdown turn splitter); resume `aider --restore-chat-history`.
4. **Hardened Pre-Index & Export Secret Redaction (`ach/redact.py`)**:
   - **3-stage ordered, idempotent pipeline** (runs at ingest pre-FTS5 AND at export/handoff/MCP read time; typed placeholders like `[REDACTED:PRIVATE_KEY]`):
     1. *Whole-text `re.DOTALL` & structural pass*: full and truncated multiline PEM/RSA/EC/SSH/PGP private keys (including JSON-escaped `\\n` PEMs), URI-embedded credentials (`https://u:pass@host`, `postgres://...`, preserving scheme/host), Auth/Cookie headers (`Authorization`, `X-API-Key`, `Cookie`), and zero-FP provider prefixes (`sk-proj-`, `sk-ant-`, `ghp_`, `github_pat_`, `AKIA[0-9A-Z]{16}`, `AIza...`, `xox[baprs]-`, 3-part `eyJ...` JWTs) using explicit delimiter classes instead of `\b`.
     2. *Contextual KV & selective Base64 pass*: key-value assignments (`secret|token|password|api_key|private_key`) allowing JSON/shell quotes, plus decoding standalone base64 tokens (`>= 24` chars) to redact the outer token if decoded bytes match known secret prefixes or `user:pass`.
     3. *Gated entropy fallback*: only trigger if `len >= 24`, Shannon entropy `>= 4.5` (b64) / `>= 3.2` (hex), **and** within `<= 64` chars of a sensitive keyword.
   - **Explicit allowlist & ReDoS guard**: bypass entropy for UUIDs (`8-4-4-4-12`), 40/64-char hex git SHAs, SRI hashes (`sha256-...`), and placeholders (`REDACTED`, `YOUR_API_KEY`); chunk lines `> 64 KB` for non-PEM regexes to prevent ReDoS on minified blobs.
5. **Safe Schema Migration & Rollback**:
   - Track schema versions via `PRAGMA user_version`.
   - Before upgrading an existing v2.2.1 `history.db` to v3 (`cli_id = "antigravity"`, `profile_id = "default"`), automatically create an atomic WAL-safe backup (`history.db.v2.bak`) via `sqlite3.Connection.backup()`, and execute all DDL/DML inside a single transaction with rollback on failure.

### Verification / Exit Criteria
- Happy-path **and** corrupted/truncated fixture tests for all 5 adapters verify valid `NormalizedSession` parsing and graceful fault isolation.
- Redaction tests confirm multiline/truncated PEMs, JSON-escaped tokens, URI passwords, base64-wrapped keys, and JWTs never appear in `sessions_fts` or `--redact` exports, while git SHAs and UUIDs remain searchable.
- Existing v2.2.1 `history.db` upgrades seamlessly with `history.db.v2.bak` created and `PRAGMA user_version` updated.

---

## Step 5: Multi-Account Profiles & Isolated Storage

### Goal
Implement Approach B (Per-Profile Isolated SQLite DBs) with `profiles.toml`, CWD auto-routing, scoped auth environment launchers on resume, parallel cross-profile search with `isolated` policy guards, auto-tagging, and deduplication.

### Flowchart
```mermaid
flowchart TD
    CWD["Active CWD / ACH_PROFILE / -p Flag"] --> Router["Profile Router (profiles.toml + .ach-profile)"]
    Router --> P1["personal/history.db (WAL + FTS5)"]
    Router --> P2["work-acme/history.db (WAL + FTS5)"]
    Router --> P3["client-nda/history.db (isolated = true)"]

    P1 --> Search["Scoped or Parallel Cross-Profile BM25 Merge"]
    P2 --> Search
    P3 -. "Explicit -p client-nda only" .-> Search

    Search --> Resume["Scoped Auth Resume (env overlay: CLAUDE_CONFIG_DIR, AGY_BRAIN_DIR)"]
```

### Exact Files / Modules Affected
- **New**: `ach/profiles.py`, `ach/tags.py`, `ach/dedup.py`
- **Updated**: `ach/db.py`, `ach/sync.py`, `ach/cli.py` (add `-p/--profile`, `--all-profiles`, `--tag`, `--repo`, `ach profile list|add|rm`), `ach/ops.py`

### Detailed Sub-steps
1. **Profile Configuration (`~/.config/ach/profiles.toml`)**:
   - Include `schema_version = 1` at the top level for forward-compatible evolution.
   - Define profiles with `id` (validated against `^[a-z0-9][a-z0-9_-]{0,62}$`), `root_paths` (glob/prefix rules like `~/work/**`), `isolated` (bool), `encrypted` (bool, wired in Step 7), `sync` (disabled/enabled), and `cli_env` mappings (e.g., `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `GEMINI_CLI_HOME`, `AGY_BRAIN_DIR`, `AIDER_ENV_FILE`).
   - **Block dangerous `cli_env` keys** via denylist (`LD_PRELOAD`, `LD_LIBRARY_PATH`, `DYLD_*`, `PATH`, `PYTHONPATH`, `NODE_OPTIONS`, `BASH_ENV`, `ENV`, `IFS`). Never store raw secrets in `profiles.toml` or `history.db`. Refuse to load `profiles.toml` on POSIX if group/world-writable (`mode & 0o022 != 0`).
2. **Per-Profile Isolated DBs, Atomic Permissions & Secure Offboarding**:
   - Store each profile at `~/.local/share/ach/profiles/<profile_id>/history.db` (plus its own `history.lock`, `session_tags`, and dedup state — zero shared global caches).
   - **Atomic POSIX permissions**: create dirs with `0o700`, create files atomically via `os.open(..., 0o600)`, and wrap SQLite open/checkpoint with `os.umask(0o077)` so `-wal` and `-shm` files are born `0600` (no TOCTOU race).
   - **Windows NTFS ACLs**: store under `%LOCALAPPDATA%\ach\profiles\<id>\` and lock down via `icacls <dir> /inheritance:r /grant:r "<user>:(OI)(CI)F"` (`shell=False`).
   - **Secure offboarding (`ach profile rm <id>`)**: validate `<id>`, verify `realpath` is a direct child of `PROFILES_BASE_DIR`, acquire `history.lock`, run `PRAGMA wal_checkpoint(TRUNCATE)`, `shutil.rmtree` without following symlinks, atomically strip from `profiles.toml` and `trusted_dirs.json`, and purge OS keychain key.
3. **Hardened CWD Auto-Routing (Anti-Hijack `.ach-profile`)**:
   - Resolve active profile in order: explicit `-p <id>` -> `ACH_PROFILE` env -> trusted `.ach-profile` file -> `profiles.toml` `root_paths` prefix match -> `default`.
   - **`.ach-profile` security rules**: parse as a single-line profile ID **only** (never allow `cli_env` or TOML overrides). Canonicalize `cwd = os.path.realpath(os.getcwd())`, walk upward only within `$HOME`/`trusted_roots` owned by current UID, reject symlinks or group/world-writable `.ach-profile` files, and **only honor** `.ach-profile` if `cwd` matches that profile's `root_paths` OR is explicitly trusted in `~/.config/ach/trusted_dirs.json` (`ach profile trust`). Never auto-activate an `isolated = true` profile from an untrusted `.ach-profile`.
4. **Scoped Auth Resume with Parent Env Scrubbing**:
   - Before applying `profile.cli_env`, **scrub (unset)** conflicting parent auth/billing/proxy vars per CLI so personal/work credentials never bleed:
     - *Claude Code*: scrub `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL`, `CLAUDE_CODE_USE_BEDROCK`, `CLAUDE_CODE_USE_VERTEX`, `CLAUDE_CODE_OAUTH_TOKEN`, `AWS_*`.
     - *Codex*: scrub `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `OPENAI_ORG_ID`, `OPENAI_PROJECT`, `AZURE_OPENAI_*` (and `os.makedirs(CODEX_HOME, 0o700, exist_ok=True)`).
     - *Gemini CLI / Antigravity*: scrub `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `GOOGLE_APPLICATION_CREDENTIALS`, `GOOGLE_CLOUD_*`, `GOOGLE_GENAI_USE_VERTEXAI`.
     - *Aider*: scrub provider API keys + all `AIDER_*` vars.
   - Warn on stderr if a `.env` file in CWD contains conflicting auth keys for the target CLI. Launch cleanly with `os.execvpe(..., clean_env)` on POSIX or `subprocess.run(..., env=clean_env, shell=False)` on Windows.
5. **Single Policy Gate for Cross-Profile Search & `isolated = true` Guards**:
   - Route **all** callers (CLI, TUI, MCP, `ach context`, `ach sync`) through one central `resolve_query_profiles()` gate in `ach/profiles.py`.
   - `--all-profiles` opens allowed profile DBs read-only in parallel and merges BM25 results with `[profile|cli]` badges, strictly excluding `isolated = true` profiles.
   - Reject mixed queries like `-p personal,client-nda` when any named profile has `isolated = true` (isolated profiles can never be merged into a multi-profile result set).
6. **Auto-Tagging & Deduplication**:
   - Add `session_tags` table inside each profile DB; auto-tag `cli:<name>`, `repo:<name>`, `branch:<name>`.
   - Deduplicate exact re-ingests via `uid`, and flag/collapse mirrored or forked sessions via `content_hash` + `(workspace_path, time_window, first_prompt)`.

### Verification / Exit Criteria
- Tests verify: untrusted `.ach-profile` in a cloned repo is ignored; symlinked `.ach-profile` is rejected; `isolated = true` profile never leaks into `--all-profiles` or mixed `-p` queries; parent `ANTHROPIC_API_KEY` is scrubbed when resuming a work `CLAUDE_CONFIG_DIR` profile; `ach profile rm` completely removes DB/WAL/SHM/trusted_dirs/keychain entries.

---

## Step 6: UX Upgrade — Fuzzy TUI & Cross-CLI Context Handoff

### Goal
Upgrade interactive navigation from fixed numbered menus to an incremental fuzzy-search TUI with split-pane transcript preview, and add cross-CLI context handoff so any session can seed another AI CLI.

### Flowchart
```mermaid
flowchart LR
    TUI["ach / ach-m Interactive TUI"] --> Fuzzy["Incremental Fuzzy Filter (FTS5 + BM25)"]
    Fuzzy --> Split["Split-Pane Preview (Highlighted Match Snippets + Metadata)"]
    Split --> Act1["Enter: Resume in Native CLI (Scoped Auth)"]
    Split --> Act2["c: Copy/Pipe Context Handoff (ach context <id> --stdout)"]
    Split --> Act3["x: Export Redacted Markdown"]
    Split --> Act4["d / m: Batch Delete or Transplant"]
```

### Exact Files / Modules Affected
- **Updated**: `ach/tui.py` (curses/stdlib split-pane fuzzy TUI with fallback to classic 76-col menu on dumb terminals)
- **Updated**: `ach/ops.py`, `ach/cli.py` (add `ach context <id> [--max-tokens N] [--redact] [--stdout]`)
- **Updated**: `skills/ach/SKILL.md` (document `/context` handoff and `--cli`/`-p` filters)

### Detailed Sub-steps
1. **Split-Pane Fuzzy TUI (`ach/tui.py`)**:
   - Left pane: live-filtered session list (`[profile|cli]`, relative time, title).
   - Right pane: scrollable transcript preview with FTS5 snippet highlights, workspace, git repo, and tags.
   - Enforce `resolve_query_profiles()` so toggling "All Profiles" never includes `isolated = true` profiles; switching to an isolated profile replaces (never merges) the active view.
   - Keep zero-dependency `curses` (Unix) / fallback simple mode (Windows/non-TTY) and preserve 76-col headless tables for in-chat zero-token fast path.
2. **Hardened Git-Aware Cross-CLI Context Handoff (`ach context <id>`)**:
   - **Prompt-injection defense**: generate a per-invocation random nonce (`secrets.token_hex(6)`) for the data fence (`<ach_handoff_data_{nonce}>...</ach_handoff_data_{nonce}>`), escape any occurrence of `ach_handoff_data` inside the payload, prepend an explicit untrusted-data framing header outside the fence, strip ANSI escapes and invisible Unicode bidi/zero-width characters, and collapse raw `tool` outputs by default (`[tool: <name> (omitted N chars)]`; opt-in via `--include-tools`).
   - **Deterministic Git drift detection**: run read-only `git` commands in `workspace_path` (`timeout=1.5s`, `GIT_TERMINAL_PROMPT=0`, `GIT_OPTIONAL_LOCKS=0`) for live `branch`, `HEAD` SHA, `git status --short` (capped at 30 lines), and `git diff --stat` (capped at 25 lines). Compare against recorded `git_branch`/`git_head_sha` and emit `[DRIFT WARNING]` if diverged or dirty; degrade gracefully if `git` or `workspace_path` is unavailable.
   - **4-tier deterministic token budgeting (`--max-tokens N`)**: use zero-dep estimator `est_tokens(s) = max(1, (len(s) + 3) // 4)` with 10% safety margin: (1) Fixed Reserve (~15% max: framing header + metadata + live git state), (2) Goal Anchor (~20% of remainder: Turn 1), (3) Recency Window (pack latest turns backwards), (4) Omission marker between Turn 1 and recency window. Truncate oversized turns on newline boundaries and auto-close odd ```` ``` ```` code fences. Redact by default (`--no-redact` to opt out).

### Verification / Exit Criteria
- `ach context <id> --stdout` outputs a redacted, nonce-fenced, git-drift-annotated, token-bounded handoff usable in shell pipelines (`ach context 1 | claude`) with no unclosed code fences.
- Tests verify delimiter breakout attempts, ANSI/bidi stripping, git drift banner emission, and TUI degradation on `TERM=dumb` or non-TTY.

---

## Step 7: Security, Sync & Local MCP Memory Hub (v4)

### Goal
Evolve `ach-cli` v3 into an enterprise-ready, multi-device, cross-agent memory hub with per-profile SQLCipher encryption, opt-in E2E encrypted delta sync, real-time filesystem watching, optional local vector search, and a local MCP server.

### Flowchart
```mermaid
flowchart TD
    Watch["Background FS Watcher (inotify / FSEvents / ReadDirectoryChangesW)"] --> Adap["CLI Adapters + Redactor"]
    Adap --> EncDB["Per-Profile SQLCipher DB (Key in OS Keychain)"]
    EncDB --> Vec["Optional Local Hybrid Search (FTS5 + sqlite-vec)"]
    EncDB --> Sync["Opt-in AEAD Delta Log + HLC Tombstones (Git / S3 / Syncthing)"]
    EncDB --> MCP["Local MCP Server (Single-Profile Bound, Redacted Output)"]
    MCP --> Agents["Any MCP-Capable AI CLI (Antigravity, Claude Code, Codex, Gemini)"]
```

### Exact Files / Modules Affected
- **New**: `ach/crypto.py` (SQLCipher + OS Keychain via optional `sqlcipher3`/`keyring`), `ach/sync_remote.py` (XChaCha20-Poly1305/`age` encrypted delta log + HLC tombstones), `ach/watcher.py` (daemon), `ach/mcp_server.py` (stdio/HTTP MCP server)
- **Updated**: `pyproject.toml` (optional extras: `[crypto]`, `[watch]`, `[vector]`, `[mcp]`)

### Detailed Sub-steps
1. **Hardened Per-Profile Encryption at Rest (`ach/crypto.py`)**:
   - Support optional `sqlcipher3` for profiles with `encrypted = true`. **Fail closed** if `sqlcipher3` is missing (never silently fall back to plaintext `sqlite3`), and verify the DB header does *not* start with `b"SQLite format 3\x00"`.
   - Immediately after `PRAGMA key = "x'<64-hex>'"` (256-bit `secrets.token_bytes(32)` key), run `SELECT count(*) FROM sqlite_master;` (force immediate key validation), `PRAGMA temp_store = MEMORY;` (prevent `/tmp` plaintext spill), `PRAGMA cipher_memory_security = ON;`, and `PRAGMA secure_delete = ON;`. Run `PRAGMA wal_checkpoint(TRUNCATE);` on clean close.
   - Store/retrieve keys via OS Keychain (`keyring`), **explicitly rejecting `PlaintextKeyring`/`FailKeyring`** on headless Linux/WSL (fail closed or prompt via `getpass` + Argon2id). Never pass keys via CLI args or env vars.
   - For encrypted backups, use `sqlcipher_export()` into an explicitly `ATTACH`ed encrypted DB (never plain `Connection.backup()` or `VACUUM INTO`).
2. **Hardened Client-Side Encrypted Delta Sync (`ach/sync_remote.py`)**:
   - Write immutable, append-only per-device files (`<device_id>/<seq_or_ulid>.achdelta.enc`) so two devices never cause Git merge conflicts or Syncthing `.sync-conflict-*` corruption; use opaque filenames and static commit messages (`"ach sync delta"`) to prevent metadata leakage.
   - Encrypt with XChaCha20-Poly1305 / `age` with **AAD bound to `(profile_id, schema_version, device_id, seq_num)`** to prevent cross-profile blob swapping. Embed monotonic `device_seq` + `prev_hash` (SHA-256 chain) inside the encrypted payload + AAD to block replay/truncation/rollback attacks.
   - **Conflict resolution & NDA tombstone dominance**: use Hybrid Logical Clocks (HLC) `(wall_ms, counter, device_id)` for LWW metadata (`title`, `tags`, `group_name`). Maintain a `tombstones(uid PRIMARY KEY, deleted_hlc, device_id, purge)` table and emit encrypted `DELETE` ops; **purge/NDA tombstones strictly dominate** so a deleted NDA session can never be resurrected by a stale offline laptop.
3. **Background Filesystem Watcher & Daemon Lifecycle (`ach/watcher.py`)**:
   - Replace the 30-second lazy poll with an optional lightweight daemon (`ach daemon start|stop|status`) standardized on `watchdog` (Linux `inotify`, macOS `FSEvents`, Windows `ReadDirectoryChangesW`, with automatic polling fallback).
   - Include PID file management, graceful `SIGTERM`/`SIGINT` shutdown, bounded log rotation, and `< 40 MB` RSS budget.
4. **Optional Hybrid Semantic Search**:
   - Keep FTS5 as the `<4ms` zero-dependency default; add optional `[vector]` extra (`sqlite-vec` + local embeddings) for semantic recall alongside BM25.
5. **Hardened Local MCP Server (`ach/mcp_server.py`)**:
   - **Physical single-profile binding**: bind each MCP server process at startup to **one** profile (`ach mcp --profile <id>` or resolved once from `cwd`). Only open that profile's DB and never load other profiles' Keychain keys into the MCP process; reject cross-profile overrides and never list `isolated = true` profiles to an LLM in another workspace.
   - **Transport & output hardening**: default to `stdio` only. If HTTP/SSE is enabled, bind strictly to `127.0.0.1`, validate `Host` and `Origin` headers, and require a per-launch 256-bit Bearer token stored in a `0o600` runtime file. Re-run `redact_text()` at MCP read time, wrap recalled transcripts in nonce-fenced untrusted-data tags, and enforce hard `limit`/`max_chars` caps on every tool.

### Verification / Exit Criteria
- Encrypted profile DB cannot be opened by plain `sqlite3`, rejects `PlaintextKeyring`, and spills zero plaintext to `/tmp`.
- Two-device sync test merges concurrent additions, resolves metadata via HLC LWW, rejects replayed/tampered deltas, and never resurrects a tombstoned NDA session.
- MCP server bound to `personal` physically cannot access `work-nda`, re-redacts outputs, and enforces `limit`/`max_chars` caps.
