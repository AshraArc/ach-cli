# `ach` (`ach-cli`) Technical Specification

**Version:** `3.1.0`  
**Runtime:** Python `>= 3.8` (zero required third-party dependencies; stdlib + `sqlite3` FTS5 only)  
**Platforms:** Linux, macOS, Windows (UTF-8 stdio reconfiguration + `cp1252`-safe ASCII fallbacks)

---

## 1. Purpose, Design Invariants & Non-Goals

`ach` is a local-first session memory, fuzzy TUI, context handoff, and local MCP server for multi-CLI AI coding workflows (**Antigravity, Claude Code, Codex, Gemini CLI, and Aider**).

### Core Invariants
1. **Zero-dependency core:** Every primary workflow (`ach`, search, TUI, resume, export, context handoff, profiles, skills, stdio MCP, hash-chained remote sync) MUST run with Python stdlib only. Optional extras (`[crypto]`, `[watch]`, `[mcp]`) are strictly opt-in.
2. **Pre-index secret safety:** Sensitive material is redacted *before* entering SQLite FTS5 and re-redacted on read in TUI previews, context handoffs, and MCP responses.
3. **Strict profile isolation:** Profiles marked `isolated = true` MUST NEVER be auto-activated via `.ach-profile` or `root_paths`, MUST NEVER be merged into `--all-profiles` or multi-profile queries (`-p a,b`), and MUST NEVER be exposed across a single-profile MCP server boundary.
4. **Non-destructive defaults:** All interactive prompts and TUI views treat `Esc` and `Ctrl+C` as non-destructive cancel; workspace migrations record original paths and batch logs for `ach mv --revert` and `ach undo`.
5. **Fail-closed security boundaries:** Tampered delta chains, mismatched profile AADs, missing `sqlcipher3` on encrypted profiles, or insecure keyring backends (`PlaintextKeyring`, `FailKeyring`) MUST fail closed—never silently downgrade.

### Non-Goals
- Hosted SaaS or central sync server (sync uses user-owned directories, Git, Syncthing, or object storage).
- Multi-user real-time collaboration.
- LLM-based summarization during indexing (indexing is deterministic, local, and offline).

---

## 2. Performance & Concurrency Contracts

| Operation | Budget | Mechanism |
| :--- | :--- | :--- |
| CLI cold start (`ach --help`, `ach -l`) | `< 50 ms` | Stdlib-only core, lazy optional imports |
| FTS5 search (`10k` sessions) | `< 10 ms` p95 | SQLite WAL + FTS5 `bm25()` + secondary indexes |
| Antigravity brain auto-sync (idle) | Throttled `30s` | `sync_active_sessions_to_db(force=False)` |
| Multi-CLI incremental auto-sync (idle) | `< 30 ms`, throttled `10s` | `sync_adapters_incremental()` mtime short-circuit (`ACH_NO_AUTO_SYNC=1` disables) |
| Background watcher RSS | `< 40 MB` | `TranscriptWatcher` (`watchdog` if installed, stdlib polling fallback) + `PIDFile` |

**Locking (`ach/locking.py`):** Cross-platform advisory `FileLock` serializes concurrent DB writes and sync runs; SQLite connections run in `WAL` mode with busy timeouts.

---

## 3. Storage & SQLite Schema (`SCHEMA_VERSION = 4`)

Managed in `ach/db.py:init_db()`. Schema upgrades are idempotent, versioned via `PRAGMA user_version`, and preceded by a WAL-safe backup via `sqlite3.Connection.backup()`.

### Tables
- **`sessions`** (primary metadata store):
  `conversation_id TEXT PRIMARY KEY`, `timestamp TEXT NOT NULL`, `relative_time TEXT`, `title TEXT`, `group_name TEXT`, `workspace TEXT`, `original_workspace TEXT`, `step_count INTEGER`, `last_modified_time REAL`, `cli_id TEXT DEFAULT 'antigravity'`, `source_path TEXT`.
  - Indexes: `last_modified_time DESC`, `group_name`, `title`, `cli_id`.
  - `original_workspace` is backfilled on migration and preserved across incremental syncs.
- **`sessions_fts`** (`FTS5`, `tokenize = 'unicode61 remove_diacritics 2'`):
  `(conversation_id UNINDEXED, cli_id, title, group_name, workspace, content)` — populated exclusively with redacted text.
- **`deleted_sessions`** (tombstone registry):
  `(conversation_id TEXT PRIMARY KEY, deleted_at REAL NOT NULL)` — prevents re-indexing locally or re-resurrecting deleted sessions during remote sync.
- **`groups`** (notebook workspace defaults):
  `(group_name TEXT PRIMARY KEY, default_workspace TEXT NOT NULL DEFAULT '')`.
- **`workspace_moves`** (undo/revert audit log):
  `(move_id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT, conversation_id TEXT, prev_workspace TEXT, new_workspace TEXT, prev_group TEXT, new_group TEXT, moved_at REAL)`.
  - Indexes: `batch_id`, `(conversation_id, moved_at DESC)`.

---

## 4. Multi-CLI Adapter Contract (`ach/adapters/`)

All adapters subclass `BaseAdapter` (`ach/adapters/base.py`) and produce `NormalizedSession` / `NormalizedTurn` records with deterministic UIDs (`compute_uid(profile_id, cli_id, native_id)`). Malformed transcript lines or unreadable files MUST be logged and skipped rather than aborting sync.

| `cli_id` | Source Discovery Path | Env Override | Capabilities (`resume / delete / transplant`) | Native Resume Command |
| :--- | :--- | :--- | :---: | :--- |
| `antigravity` | `~/.gemini/antigravity-cli/brain/*/.system_generated/logs/transcript*.jsonl` | `AGY_BRAIN_DIR` | `True / True / True` | `agy --conversation <id>` |
| `claude-code` | `~/.claude/projects/*/*.jsonl` | `CLAUDE_CONFIG_DIR` | `True / False / False` | `claude --resume <id>` |
| `codex` | `~/.codex/sessions/*/*/*/rollout-*.jsonl` | `CODEX_HOME` | `True / False / False` | `codex resume <id>` |
| `gemini-cli` | `~/.gemini/tmp/*/chats/session-*.json` | `GEMINI_CLI_HOME` | `True / False / False` | `gemini --resume <id>` |
| `aider` | `<root_path>/.aider.chat.history.md` | Profile `root_paths` | `True / False / False` | `aider --restore-chat-history` |

Every adapter implements `detect_sources(profile)`, `watch_roots(profile)`, `parse(source_ref, profile_id)`, and `resume_cmd(session, profile)`.

---

## 5. Multi-Account Profile Isolation (`ach/profiles.py`)

Profiles are configured in `profiles.toml` and stored in isolated directories (`<base>/profiles/<profile_id>/history.db`) enforced to `0o700` (dir) / `0o600` (DB) permissions under a private `umask`.

- **Anti-hijack `.ach-profile` resolution:** Project-local `.ach-profile` files are honored only within trusted directories, reject group/world-writable files, and NEVER auto-activate an `isolated = true` profile.
- **Query policy (`resolve_query_profiles`):**
  - `--all-profiles` silently excludes `isolated = true` profiles.
  - Explicit multi-profile queries (`-p a,b`) raise a policy violation if any listed profile has `isolated = true`.
- **Scoped auth env (`build_scoped_env`):** Validates and injects per-profile `cli_env` overrides only for the spawned child CLI process.

---

## 6. Security Pipeline: Redaction, Context Handoff & MCP

### 6.1 3-Stage Secret Redactor (`ach/redactor.py`)
`redact_secrets(text)` processes text in bounded chunks through three stages with false-positive allowlisting:
1. **Stage 1:** PEM private key blocks and known token prefixes (API keys, GitHub/Slack/cloud tokens, JWTs).
2. **Stage 2:** Contextual secret assignments (`password=`, `token=`, `api_key=`, Bearer headers, high-entropy base64 blobs).
3. **Stage 3:** Gated Shannon-entropy detection for unlabeled high-entropy secrets.

### 6.2 Cross-CLI Context Handoff (`ach/context.py`)
`ach context <id> [--max-tokens N] [--max-chars N] [--no-git] [--include-tools] [--copy]`
- **Hydration:** Parses structured turns from `source_path` via the session's adapter, falling back to `sessions_fts.content`.
- **Prompt-injection defense:** Wraps transcript content in a per-invocation random-nonce XML fence (`<ach_handoff_data_{nonce}>...</ach_handoff_data_{nonce}>`), replaces any occurrences of `ach_handoff_data` inside the payload with `[redacted-delimiter]`, strips ANSI escape sequences and invisible Unicode bidi/zero-width characters, prepends untrusted-data framing outside the fence, and omits raw `tool` outputs unless `--include-tools` is passed.
- **Git drift detection:** Enabled by default (`--no-git` opts out). Executes read-only `git` commands in the session workspace with `timeout=1.5s`, `GIT_TERMINAL_PROMPT=0`, and `GIT_OPTIONAL_LOCKS=0`, degrading gracefully if `git` or the workspace is unavailable.
- **Deterministic token budgeting:** Uses `est_tokens(s) = max(1, (len(s) + 3) // 4)`, reserving header/metadata/git state first, anchoring Turn 1, packing the most recent turns backward, truncating oversized turns on newline boundaries, and auto-closing odd ```` ``` ```` code fences.
- **Clipboard:** `--copy` / `-c` pipes output to `pbcopy`, `clip`, `wl-copy`, `xclip`, or `xsel`.

### 6.3 Local MCP Server (`ach/mcp_server.py`)
- **Physical single-profile binding:** `ach mcp --profile <id>` binds the server process to a single profile's SQLite DB at startup; cross-profile access is not possible within the process.
- **Transport:** Stdio JSON-RPC 2.0 by default (`ach mcp config <cli>` prints snippets for `claude-code`, `codex`, `antigravity`, and `gemini-cli`). Includes `validate_http_bind()` + `write_runtime_token()` (`0o600`) helpers for strictly `127.0.0.1` loopback HTTP binding.
- **Tools & Hard Caps:**
  - `search_sessions(query, limit=10)` — hard cap `limit <= 25`, returns `cli_id` + read-time re-redacted titles/snippets.
  - `recall_session(conversation_id, max_chars=8000)` — hard cap `256 <= max_chars <= 16000`, returns nonce-fenced, read-time re-redacted handoff + `cli_id`.

---

## 7. Remote Sync, Group Workspaces, TUI & Skills

### 7.1 Integrity-Verified Delta Sync (`ach/sync_remote.py`)
- `ach sync --remote --remote-dir <path>` writes append-only per-device files (`<device_id>/<seq>.achdelta.json`) containing monotonically increasing `device_seq`, SHA-256 `prev_hash` chain links, and `envelope_hash` bound to AAD `(profile_id, schema_version, device_id, seq_num)`.
- Pull runs `verify_delta_chain()` fail-closed (rejects tampering, gaps, rollbacks, or cross-profile swaps), then merges via Hybrid Logical Clocks `(wall_ms, counter, device_id)` LWW with strict tombstone dominance. Optional `age` encryption helpers (`encrypt_delta_age` / `decrypt_delta_age`) are provided when `age` is installed.

### 7.2 Group Workspaces, Revert & Undo (`ach/ops.py`)
- Group assignment (`--group-ids`, `--group-window`, or TUI edit) with `--dir <path>` persists `groups.default_workspace` and auto-migrates compatible (`can_transplant=True`) sessions while leaving non-transplantable CLIs in their native workspaces (`--no-migrate` opts out).
- `ach mv --revert <id|-g group>` restores recorded `original_workspace` paths (skipping missing directories with warnings).
- `ach undo` reverses the most recent `workspace_moves` batch (both workspace and group).

### 7.3 Interactive TUI & Diagnostics (`ach/tui.py`, `ach/lifecycle.py`)
- Split-pane `curses` fuzzy TUI with `Tool` column, `cli:<name>` filtering, and lazy-loaded redacted preview pane; degrades automatically to the classic menu on `TERM=dumb` or non-TTY environments, and preserves 76-col headless tables for zero-token in-chat commands (`/history`, `/sessions`, `/find`, `/recall`).
- `ach doctor --json` outputs environment, schema version, WAL/FTS5, adapter, and skill diagnostics with zero transcripts or secrets.

### 7.4 Cross-CLI `SKILL.md` Discovery (`ach/skills.py`)
- Canonical `SKILL.md` is bundled in `ach/skills.py` and mirrored in `skills/ach/SKILL.md`.
- `ach skill <install|status|uninstall>` (wired into `ach init`, `get.sh`, and `get.ps1`) installs into detected CLI skill directories (`~/.claude`, `~/.codex`, `~/.gemini`, `~/.gemini/antigravity-cli`, `~/.agents`, or `--project`).

---

## 8. Shipped vs. v4 Roadmap

| Capability | Status in `v3.1.0` | Planned Next (`v4.x`) |
| :--- | :--- | :--- |
| Multi-CLI adapters, Schema v4, FTS5, Redactor, Profiles, Context Handoff, Group Undo, Skills | **Shipped** | Additional adapters as CLI formats stabilize |
| Local stdio MCP Server (`ach mcp`) | **Shipped** | Optional authenticated loopback HTTP/SSE mode |
| Hash-chained Delta Sync (`ach sync --remote`) | **Shipped** (JSON + optional `age` helpers) | Built-in AEAD transport & automated Git/S3 backends |
| SQLCipher + Keyring (`ach/crypto.py`) | **Implemented module** (`[crypto]` extra, fail-closed) | Wire `encrypted = true` auto-open into `ach/db.py` |
| Background Watcher (`ach/watcher.py`) | **Shipped** (`ach watch start/stop/status`) | OS service integration (`systemd` / `launchd`) |
| Hybrid Vector Search (`sqlite-vec`) | Not started | Optional `[vector]` extra alongside FTS5 BM25 |
