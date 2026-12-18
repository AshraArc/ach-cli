# `ach` (`ach-cli`) Technical Specification

> **Version:** `3.1.0` · **Runtime:** Python `>= 3.8` (stdlib + SQLite FTS5 only) · **Platforms:** Linux, macOS, Windows

---

## Contents

1. [Overview & Core Principles](#1-overview--core-principles)
2. [System Architecture](#2-system-architecture)
3. [Performance & Concurrency](#3-performance--concurrency)
4. [Storage & SQLite Schema (v4)](#4-storage--sqlite-schema-v4)
5. [Multi-CLI Adapter Contract](#5-multi-cli-adapter-contract)
6. [Profile Isolation & Anti-Hijack Policy](#6-profile-isolation--anti-hijack-policy)
7. [Security Pipeline: Redaction, Context Handoff & MCP](#7-security-pipeline-redaction-context-handoff--mcp)
8. [Remote Sync, Group Workspaces, TUI & Skills](#8-remote-sync-group-workspaces-tui--skills)
9. [Shipped vs. v4 Roadmap](#9-shipped-vs-v4-roadmap)

---

## 1. Overview & Core Principles

`ach` is a local-first session memory, fuzzy TUI, context handoff tool, and local MCP server for developers working across **Antigravity, Claude Code, Codex, Gemini CLI, and Aider**.

### Core Invariants

- **Zero required dependencies** — Every core command (search, TUI, resume, export, context handoff, profiles, skills, stdio MCP, and remote delta sync) runs on Python's standard library alone. Optional extras (`[crypto]`, `[watch]`, `[mcp]`) are strictly opt-in.
- **Pre-index secret safety** — Secrets are redacted *before* transcripts enter SQLite FTS5, and re-redacted on read in TUI previews, context handoffs, and MCP responses.
- **Strict profile isolation** — Profiles with `isolated = true` can never be auto-activated from a directory, mixed into multi-profile searches, or crossed by an MCP server process.
- **Non-destructive by default** — Pressing `Esc` or `Ctrl+C` in any TUI screen or prompt cancels safely without mutating state. Workspace moves record original paths and batch logs for one-command revert and undo.
- **Fail-closed security boundaries** — Tampered sync chains, mismatched profile AADs, missing `sqlcipher3` on encrypted profiles, or insecure keyring backends (`PlaintextKeyring`, `FailKeyring`) fail immediately instead of silently downgrading.

### Non-Goals

- **No hosted SaaS or central server** — Sync uses user-owned directories, Git, Syncthing, or S3/R2.
- **No multi-user collaboration** — Built specifically for local-first developer workflows.
- **No LLM calls during indexing** — Indexing is offline, deterministic, fast, and free.

---

## 2. System Architecture

Every session moves through a single pipeline: native CLI logs are normalized by an adapter, scrubbed by the 3-stage redactor, and stored in an isolated per-profile SQLite database that feeds all consumers.

```mermaid
flowchart LR
    subgraph CLIs["Supported AI CLIs"]
        C1["Antigravity"]
        C2["Claude Code"]
        C3["Codex"]
        C4["Gemini CLI"]
        C5["Aider"]
    end

    CLIs --> Adap["CLI Adapters<br/>parse / watch_roots"]
    Adap --> Red["3-Stage Secret Redactor"]
    Red --> DB[("Per-Profile SQLite WAL + FTS5<br/>Schema v4 + Tombstones + Move Log")]

    DB --> TUI["Fuzzy TUI & CLI<br/>Adapter-Aware Resume"]
    DB --> CTX["Context Handoff<br/>Git-Drift + Nonce Fence"]
    DB --> MCP["Local Stdio MCP Server<br/>Single-Profile Bound"]
    DB --> SYNC["Hash-Chained Delta Sync<br/>HLC LWW + Tombstones"]
```

---

## 3. Performance & Concurrency

| Operation | Budget | How It Stays Fast |
| :--- | :--- | :--- |
| **CLI cold start** (`ach --help`, `ach -l`) | `< 50 ms` | Stdlib-only core with lazy imports for optional extras |
| **FTS5 search** (`10k` sessions) | `< 10 ms` p95 | SQLite WAL + FTS5 `bm25()` + indexed metadata columns |
| **Antigravity brain sync** (idle) | `30 s` throttle | Skips rescan unless `force=True` (`sync_active_sessions_to_db`) |
| **Multi-CLI auto-sync** (idle) | `< 30 ms` (`10 s` throttle) | Checks file mtimes before parsing (`ACH_NO_AUTO_SYNC=1` disables) |
| **Background watcher** | `< 40 MB` RSS | `watchdog` if installed, stdlib polling fallback (`PIDFile` managed) |

**Concurrency (`ach/locking.py`):** A cross-platform advisory `FileLock` serializes concurrent writes and sync runs, paired with SQLite `WAL` mode and busy timeouts.

---

## 4. Storage & SQLite Schema (v4)

Database initialization and migrations live in `ach/db.py:init_db()`. Upgrades are idempotent, versioned via `PRAGMA user_version = 4`, and preceded by a WAL-safe backup using `sqlite3.Connection.backup()`.

### Core Tables

```sql
-- Primary session metadata (indexed on last_modified_time, group_name, title, cli_id)
CREATE TABLE sessions (
    conversation_id    TEXT PRIMARY KEY,
    timestamp          TEXT NOT NULL,
    relative_time      TEXT,
    title              TEXT NOT NULL DEFAULT '',
    group_name         TEXT NOT NULL DEFAULT '',
    workspace          TEXT NOT NULL DEFAULT '',
    original_workspace TEXT NOT NULL DEFAULT '',
    step_count         INTEGER NOT NULL DEFAULT 0,
    last_modified_time REAL NOT NULL DEFAULT 0.0,
    cli_id             TEXT NOT NULL DEFAULT 'antigravity',
    source_path        TEXT NOT NULL DEFAULT ''
);

-- Full-text index (pre-index redacted via redact_secrets)
CREATE VIRTUAL TABLE sessions_fts USING fts5(
    conversation_id UNINDEXED,
    cli_id,
    title,
    group_name,
    workspace,
    content,
    tokenize = 'unicode61 remove_diacritics 2'
);
```

### Supporting Tables

```sql
-- Tombstones: deleted sessions are never re-indexed or resurrected by remote sync
CREATE TABLE deleted_sessions (
    conversation_id TEXT PRIMARY KEY,
    deleted_at      REAL NOT NULL
);

-- Notebook groups: default workspace assigned to each group
CREATE TABLE groups (
    group_name        TEXT PRIMARY KEY,
    default_workspace TEXT NOT NULL DEFAULT ''
);

-- Move audit log: powers `ach mv --revert` and `ach undo`
CREATE TABLE workspace_moves (
    move_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id        TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    prev_workspace  TEXT NOT NULL,
    new_workspace   TEXT NOT NULL,
    prev_group      TEXT NOT NULL DEFAULT '',
    new_group       TEXT NOT NULL DEFAULT '',
    moved_at        REAL NOT NULL
);
```

**Migration guarantees:**
- Upgrading from Schema `< 4` backfills `original_workspace` from `workspace` and rebuilds `sessions_fts` with the `cli_id` column.
- Incremental syncs preserve existing `original_workspace` and `source_path` values rather than wiping them.

---

## 5. Multi-CLI Adapter Contract

All adapters live in `ach/adapters/` and subclass `BaseAdapter` (`ach/adapters/base.py`). Each adapter parses native transcripts into `NormalizedSession` / `NormalizedTurn` objects with deterministic UIDs (`compute_uid(profile_id, cli_id, native_id)`).

| `cli_id` | On-Disk Transcript Path | Env Override | Resume / Delete / Transplant | Native Resume Command |
| :--- | :--- | :--- | :---: | :--- |
| `antigravity` | `~/.gemini/antigravity-cli/brain/*/.system_generated/logs/transcript*.jsonl` | `AGY_BRAIN_DIR` | Yes / Yes / Yes | `agy --conversation <id>` |
| `claude-code` | `~/.claude/projects/*/*.jsonl` | `CLAUDE_CONFIG_DIR` | Yes / No / No | `claude --resume <id>` |
| `codex` | `~/.codex/sessions/*/*/*/rollout-*.jsonl` | `CODEX_HOME` | Yes / No / No | `codex resume <id>` |
| `gemini-cli` | `~/.gemini/tmp/*/chats/session-*.json` | `GEMINI_CLI_HOME` | Yes / No / No | `gemini --resume <id>` |
| `aider` | `<workspace>/.aider.chat.history.md` | Profile `root_paths` | Yes / No / No | `aider --restore-chat-history` |

**Required interface methods:**
- `detect_sources(profile)` — Returns discovered transcript file paths.
- `watch_roots(profile)` — Returns existing directories for `ach watch start`.
- `parse(source_ref, profile_id)` — Parses a transcript into structured turns. Malformed lines or unreadable files are logged and skipped rather than aborting sync.
- `resume_cmd(session, profile)` — Returns the native argv to reopen the session in its workspace.

---

## 6. Profile Isolation & Anti-Hijack Policy

Multi-account profiles are defined in `profiles.toml` (`ach/profiles.py`). Each profile owns a separate database at `<base>/profiles/<profile_id>/history.db` with private permissions (`0o700` directory, `0o600` database file).

```mermaid
flowchart TD
    Req["CLI or MCP Invocation"] --> Check{"Explicit -p flag?"}
    Check -- "Single profile" --> Open["Open profile/history.db"]
    Check -- "Multiple (-p a,b)" --> IsoCheck{"Any isolated = true?"}
    IsoCheck -- "Yes" --> Deny["Fail Closed:<br/>Policy Violation"]
    IsoCheck -- "No" --> Multi["Query Allowed Profiles"]
    Check -- "No" --> Auto["Resolve Order:<br/>ACH_PROFILE -> Trusted .ach-profile<br/>-> root_paths -> default"]
    Auto --> AutoIso{"Resolved profile<br/>isolated = true?"}
    AutoIso -- "Yes" --> Block["Refuse Auto-Activation"]
    AutoIso -- "No" --> Open
```

**Enforcement rules:**
- **Anti-hijack `.ach-profile`:** Only honored inside trusted directories, rejects group/world-writable files, and never auto-activates an `isolated = true` profile.
- **Query isolation (`resolve_query_profiles`):** `--all-profiles` excludes `isolated = true` profiles automatically; `-p a,b` raises an error if any listed profile is isolated.
- **Scoped child environment (`build_scoped_env`):** Per-profile `cli_env` variables are validated and injected only into spawned CLI subprocesses.

---

## 7. Security Pipeline: Redaction, Context Handoff & MCP

### 7.1 3-Stage Pre-Index Redactor (`ach/redactor.py`)

`redact_secrets(text)` processes text in bounded chunks with false-positive allowlisting:

1. **Stage 1 (Known formats):** PEM private key blocks and known token prefixes (`sk-`, `ghp_`, `xoxb-`, cloud keys, JWTs).
2. **Stage 2 (Contextual assignments):** Key/value patterns (`password=`, `token=`, `api_key=`, Bearer headers, high-entropy base64 assignments).
3. **Stage 3 (Gated entropy):** High-Shannon-entropy tokens that pass secret-context gating.

---

### 7.2 Cross-CLI Context Handoff (`ach/context.py`)

Command: `ach context <id> [--max-tokens N] [--max-chars N] [--no-git] [--include-tools] [--copy]`

```mermaid
flowchart LR
    ID["ach context ID"] --> Hyd["Hydrate Turns<br/>source_path or FTS5"]
    ID --> Git["Read-Only Git Drift<br/>1.5s timeout, non-interactive"]
    Hyd --> Clean["Redact Secrets<br/>Strip ANSI & Bidi<br/>Omit Tool Output"]
    Clean --> Budget["4-Tier Token Budget<br/>Header -> Turn 1 -> Recency"]
    Git --> Budget
    Budget --> Fence["Random-Nonce XML Fence<br/>+ Auto-Close Code Fences"]
    Fence --> Out["stdout or Clipboard<br/>--copy"]
```

**Key guarantees:**
- **Prompt-injection defense:** Wraps transcript content in `<ach_handoff_data_{nonce}>...</ach_handoff_data_{nonce}>`, replaces any occurrence of `ach_handoff_data` inside the payload with `[redacted-delimiter]`, strips ANSI escapes and invisible Unicode bidi/zero-width characters, and collapses raw `tool` outputs unless `--include-tools` is passed.
- **Git drift detection:** Runs by default (`--no-git` opts out) with `timeout=1.5s`, `GIT_TERMINAL_PROMPT=0`, and `GIT_OPTIONAL_LOCKS=0`. Degrades gracefully if `git` or the directory is missing.
- **Deterministic token budgeting:** Uses `est_tokens(s) = max(1, (len(s) + 3) // 4)`. Reserves space for header + git state first, anchors Turn 1, packs recent turns backward, truncates oversized turns on newline boundaries, and auto-closes odd ```` ``` ```` code fences.
- **Clipboard (`--copy` / `-c`):** Pipes directly to `pbcopy`, `clip`, `wl-copy`, `xclip`, or `xsel`.

---

### 7.3 Local MCP Server (`ach/mcp_server.py`)

- **Physical single-profile binding:** `ach mcp --profile <id>` opens only that profile's DB for the lifetime of the process.
- **Transport:** Stdio JSON-RPC 2.0 by default. `ach mcp config <cli>` outputs ready-to-paste configs for `claude-code`, `codex`, `antigravity`, and `gemini-cli`. Includes `validate_http_bind()` and `write_runtime_token()` (`0o600`) for strictly `127.0.0.1` loopback HTTP binding.
- **Exposed tools & hard caps:**
  - `search_sessions(query, limit=10)` — Capped at `limit <= 25`; returns true `cli_id` and read-time re-redacted titles/snippets.
  - `recall_session(conversation_id, max_chars=8000)` — Capped at `256 <= max_chars <= 16000`; returns nonce-fenced, read-time re-redacted handoff + `cli_id`.

---

## 8. Remote Sync, Group Workspaces, TUI & Skills

### 8.1 Integrity-Verified Delta Sync (`ach/sync_remote.py`)

- **Push:** Writes append-only per-device files (`<device_id>/<seq>.achdelta.json`) with monotonic `device_seq`, SHA-256 `prev_hash` chaining, and `envelope_hash` bound to AAD `(profile_id, schema_version, device_id, seq_num)`.
- **Pull:** Runs `verify_delta_chain()` fail-closed (rejects tampering, missing sequences, rollbacks, or cross-profile swaps), then merges via Hybrid Logical Clocks `(wall_ms, counter, device_id)` LWW where tombstones strictly dominate stale edits.
- **Optional encryption:** Includes `age` encryption helpers (`encrypt_delta_age` / `decrypt_delta_age`) when `age` is installed.

### 8.2 Group Workspaces, Revert & Undo (`ach/ops.py`)

- **Notebook workspaces:** Creating or assigning a group with `--dir <path>` saves `groups.default_workspace` and auto-migrates compatible (`can_transplant=True`) sessions while leaving other CLIs in their native workspaces (`--no-migrate` opts out).
- **Revert:** `ach mv --revert <id|num>` and `ach mv --revert -g <group>` return sessions to `original_workspace` (skipping missing paths with warnings).
- **Undo:** `ach undo` restores both the previous workspace and previous group for the latest `workspace_moves` batch.

### 8.3 Terminal UI & Diagnostics (`ach/tui.py`, `ach/lifecycle.py`)

- **Split-pane fuzzy TUI:** Uses `curses` with a `Tool` column, `cli:<name>` filtering, and lazy-loaded redacted transcript previews. Automatically falls back to the classic menu on `TERM=dumb` or non-TTY shells, and keeps 76-col tables for zero-token in-chat commands (`/history`, `/sessions`, `/find`, `/recall`).
- **Safe diagnostics:** `ach doctor --json` reports environment, schema version, WAL/FTS5, adapter, and skill status with zero transcripts or secrets.

### 8.4 Cross-CLI `SKILL.md` Discovery (`ach/skills.py`)

- Canonical `SKILL.md` is bundled in `ach/skills.py` and mirrored in `skills/ach/SKILL.md`.
- `ach skill <install|status|uninstall>` (also run by `ach init`, `get.sh`, and `get.ps1`) registers the skill across detected CLI directories (`~/.claude`, `~/.codex`, `~/.gemini`, `~/.gemini/antigravity-cli`, `~/.agents`, or `--project`).

---

## 9. Shipped vs. v4 Roadmap

| Area | Shipped in `v3.1.0` | Planned Next (`v4.x`) |
| :--- | :--- | :--- |
| **Core Multi-CLI Engine** | 5 adapters, Schema v4, FTS5, redactor, profiles, handoff, undo, skills | Additional adapters as new CLI formats stabilize |
| **Local MCP Server** | Single-profile stdio JSON-RPC 2.0 + `ach mcp config` | Optional authenticated loopback HTTP/SSE server |
| **Remote Delta Sync** | Hash-chained JSON envelopes + HLC LWW + `age` helpers | Built-in AEAD transport & automated Git/S3 sync targets |
| **Encryption at Rest** | Fail-closed `ach/crypto.py` module (`[crypto]` extra: SQLCipher + keyring) | Auto-open `encrypted = true` profiles directly in `ach/db.py` |
| **Background Watcher** | `ach watch start/stop/status` (`watchdog` + polling fallback) | OS service helpers (`systemd` / `launchd`) |
| **Semantic Search** | FTS5 BM25 (zero-dep default) | Optional `[vector]` hybrid search (`sqlite-vec`) |
