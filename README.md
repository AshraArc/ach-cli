# Ach!

**Archive Chat History** — Zero-dependency, secret-safe session memory, fuzzy TUI, context handoff, and single-profile MCP server for **Claude Code, Codex, Gemini CLI, Antigravity, and Aider**.

[![Release](https://img.shields.io/badge/version-3.1.0-blue.svg)](https://github.com/AshraArc/ach-cli/releases)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Engine](https://img.shields.io/badge/search-SQLite%20FTS5-orange.svg)](#architecture)
[![Deps](https://img.shields.io/badge/required%20deps-0-brightgreen.svg)](#installation)

<!-- TODO: Add VHS/asciinema demo GIF here -->

`Ach!` (`ach`) indexes and searches AI coding sessions across **Claude Code, Codex, Gemini CLI, Antigravity, and Aider** in a single local SQLite WAL + FTS5 database—with pre-index secret redaction, a split-pane fuzzy TUI, git-drift-aware context handoff (`ach context`), multi-account profile isolation, a single-profile local MCP server (`ach mcp`), and zero required external dependencies.

---

## Highlights

- **Sub-4ms FTS5 Search**: Full-text search across titles, transcripts, and notebooks using SQLite WAL mode (`sessions_fts`).
- **Split-Pane Fuzzy TUI**: Launch `ach` with no arguments for live fuzzy search + redacted transcript preview (auto-collapses on narrow terminals; set `ACH_TUI=classic` for the classic menu).
- **Multi-CLI Ingestion**: Built-in adapters for `antigravity`, `claude-code`, `codex`, `gemini-cli`, and `aider` (`ach sync --cli <name|all>`).
- **Multi-Profile Isolation**: Separate databases per account/workspace via `profiles.toml`, `--profile <id>`, or `--all-profiles`.
- **Pre-Index Secret Redaction**: 3-stage redactor (PEM blocks, token prefixes, gated Shannon entropy) strips secrets before anything hits FTS5 or MCP output.
- **Zero-Token In-Chat Fast Path**: `/history`, `/sessions`, `/find`, and `/recall` stream pre-formatted tables with zero LLM generation overhead.
- **Full Lifecycle & Ops**: `init`, `doctor`, `backup`, `reindex`, `prune`, `stats`, `watch`, `mcp`, `completions`, `mv` (workspace transplant), `rm`, and `-x` (Markdown export).
- **Optional Encryption & Sync**: Opt-in SQLCipher encryption (`[crypto]`) and HLC tombstone delta export (`ach sync --remote`).

---

## Installation

### macOS / Linux / BSD (POSIX `sh`)

```sh
curl -fsSL https://raw.githubusercontent.com/AshraArc/ach-cli/main/get.sh | sh
```

### Windows (PowerShell)

```powershell
irm https://raw.githubusercontent.com/AshraArc/ach-cli/main/get.ps1 | iex
```

### Universal Python (`uv` / `pipx`)

```sh
uv tool install git+https://github.com/AshraArc/ach-cli.git
# or
pipx install git+https://github.com/AshraArc/ach-cli.git
```

Optional extras (core CLI requires **zero** third-party packages):

```sh
pip install "ach-cli[crypto]"   # sqlcipher3 + keyring
pip install "ach-cli[watch]"    # watchdog live transcript indexer
pip install "ach-cli[mcp]"      # local MCP server extras
```

### Antigravity In-Chat Plugin

```bash
agy plugin install https://github.com/AshraArc/ach-cli
```

---

## Architecture

```mermaid
flowchart TD
    CLIs["Antigravity · Claude Code · Codex · Gemini CLI · Aider"] --> Adapters["ach/adapters/*"]
    Adapters --> Redactor["3-Stage Secret Redactor (ach/redactor.py)"]
    Redactor --> Lock{"Cross-Platform FileLock (ach/locking.py)"}
    Lock --> DB["Per-Profile SQLite WAL + FTS5 (ach/db.py)"]
    DB --> TUI["Split-Pane Fuzzy TUI (ach/tui.py)"]
    DB --> CLI["Headless CLI & Lifecycle (ach/cli.py, ach/lifecycle.py)"]
    DB --> MCP["Local Single-Profile MCP Server (ach/mcp_server.py)"]
```

---

## CLI Reference

| Command / Flag | Description | Example |
| :--- | :--- | :--- |
| `ach` | Launch split-pane fuzzy TUI (`ACH_TUI=classic` for classic menu) | `ach` |
| `ach -l`, `--list` | List 15 most recent sessions | `ach -l` |
| `ach -a`, `--all` | List complete uncapped history | `ach -a` |
| `ach --days <N>` / `-H <N>` | Filter sessions by last `N` days or hours | `ach --days 7` |
| `ach -s <query>` | Full-text FTS5 search across titles and transcripts | `ach -s "sqlite wal"` |
| `ach -x <id\|all>` | Export session(s) to Markdown (`.agents/exported_chats/`) | `ach -x 1` |
| `ach mv <id> [dir]` | Transplant session (or `-g <group>`) to another workspace | `ach mv 2 ~/projects/api` |
| `ach rm <ids>` / `-d` | Delete session(s) by list or range | `ach rm 1-3` |
| `ach sync [--cli <name>] [--remote]` | Ingest CLI transcripts or export HLC sync delta | `ach sync --cli all` |
| `ach init [--force]` | Initialize config, DB, and detect installed CLIs | `ach init` |
| `ach doctor [--json]` | Run health, schema, lock, and permission checks | `ach doctor --json` |
| `ach backup [--out <path>]` | Create a consistent SQLite backup | `ach backup` |
| `ach reindex` | Rebuild the FTS5 index from stored sessions | `ach reindex` |
| `ach prune --older-than <Nd\|Nw>` | Prune old sessions (`--dry-run`, `--yes`) | `ach prune --older-than 90d --dry-run` |
| `ach stats [--json]` | Show session counts, DB size, and CLI breakdown | `ach stats` |
| `ach watch [start\|stop\|status]` | Manage background transcript watcher daemon | `ach watch start` |
| `ach mcp [--profile <id>]` | Run local single-profile JSON-RPC MCP server | `ach mcp --profile work` |
| `ach completions <shell>` | Print shell completions (`bash`, `zsh`, `fish`, `pwsh`) | `ach completions zsh` |
| `ach --set-title <id> "<title>"` | Set clean session title | `ach --set-title 1 "Fix FTS5"` |
| `ach --update` / `--uninstall` | Self-update or remove Ach! | `ach --update` |

### Shell Completions

```bash
# Bash
eval "$(ach completions bash)"
# Zsh
eval "$(ach completions zsh)"
# Fish
ach completions fish | source
# PowerShell
ach completions pwsh | Out-String | Invoke-Expression
```

---

## Directory Structure

```text
ach-cli/
├── ach/
│   ├── adapters/           # antigravity, claude_code, codex, gemini_cli, aider
│   ├── cli.py              # CLI parser & subcommand dispatch
│   ├── completions.py      # bash / zsh / fish / pwsh completion generator
│   ├── config.py           # Workspace, path, and config resolution
│   ├── context.py          # Token-budgeted context exporter
│   ├── crypto.py           # Optional SQLCipher + OS keyring encryption
│   ├── db.py               # SQLite WAL + FTS5 engine
│   ├── lifecycle.py        # init, doctor, backup, reindex, prune, stats, sync
│   ├── locking.py          # Cross-platform advisory FileLock
│   ├── mcp_server.py       # Localhost-only JSON-RPC 2.0 MCP server
│   ├── ops.py              # Purge, transplant, export, resume
│   ├── profiles.py         # Multi-account profile isolation (profiles.toml)
│   ├── redactor.py         # 3-stage pre-index secret redactor
│   ├── sync.py             # Antigravity transcript & summary sync
│   ├── sync_remote.py      # HLC tombstone delta sync
│   ├── tui.py              # Split-pane fuzzy TUI + classic menu fallback
│   └── watcher.py          # Background transcript watcher daemon
├── docs/                   # GitHub Pages landing page (index.html, SEO)
├── skills/ach/SKILL.md     # Antigravity in-chat skill definition
├── tests/                  # 65 unit & regression tests
├── ach.py                  # Thin script shim
├── get.sh / get.ps1        # One-line installers
├── pyproject.toml          # Zero-dep package manifest + optional extras
└── SPEC.md                 # Canonical v3 architecture specification
```

---

## License

[MIT](LICENSE) © [AshraArc](https://github.com/AshraArc)
