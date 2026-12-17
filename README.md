# Ach!

**Search, resume, and safely hand off AI coding sessions across Claude Code, Codex, Gemini CLI, Antigravity, and Aider.**

[![Release](https://img.shields.io/badge/version-3.1.0-blue.svg)](https://github.com/AshraArc/ach-cli/releases)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Engine](https://img.shields.io/badge/search-SQLite%20FTS5-orange.svg)](#architecture--security)
[![Deps](https://img.shields.io/badge/required%20deps-0-brightgreen.svg)](#installation)

<!-- ![Ach! Demo](docs/demo.gif) -->

---

## Why Ach?

1. **Find & resume across every agent** — Launch `ach` for a split-pane fuzzy TUI across all your AI CLIs; pressing `Enter` drops you straight into the right CLI and the right repository.
2. **Switch agents without losing context** — Hit a rate limit or want a second opinion? Run `ach context 1 --copy` to copy a token-budgeted, git-drift-aware, secret-redacted handoff block into any other agent.
3. **Safe by default for real codebases** — Pre-index secret redaction strips keys/tokens before anything hits SQLite FTS5 or MCP output, with isolated multi-account profiles, a single-profile local MCP server, and zero required external dependencies.

---

## Installation

### PyPI (Recommended)

```sh
uv tool install ach-cli
# or
pipx install ach-cli
```

Then teach all your installed AI CLIs (Claude Code, Codex, Gemini CLI, Antigravity) about `ach` in one command:
```sh
ach init   # or: ach skill install
```

### Zero-Package-Manager Installers

**macOS / Linux / BSD (POSIX `sh`):**
```sh
curl -fsSL https://raw.githubusercontent.com/AshraArc/ach-cli/main/get.sh | sh
```

**Windows (PowerShell):**
```powershell
irm https://raw.githubusercontent.com/AshraArc/ach-cli/main/get.ps1 | iex
```

---

## Quick Start

```sh
ach                           # Auto-syncs on first run & opens split-pane fuzzy TUI
ach -s "stripe webhook"       # Full-text search across all indexed CLIs
ach --cli claude-code -l      # List recent Claude Code sessions
ach context 1 --copy          # Copy redacted, git-drift-aware handoff to clipboard
ach mcp config claude-code    # Print copy-paste MCP server config snippet
ach sync --cli all            # Manually re-sync all 5 adapters
ach doctor --json             # Environment, SQLite WAL/FTS5, and adapter diagnostics
```

---

## How Ach! Compares

| Capability | **Ach!** | Native `--resume` | Plain Transcript Searchers |
| :--- | :---: | :---: | :---: |
| Unified search across 5 AI CLIs | Yes | Single CLI only | Partial |
| Adapter-aware resume in right repo | Yes | Single CLI only | No |
| Token-budgeted, git-drift context handoff (`--copy`) | Yes | No | No |
| Pre-index secret redaction (3-stage) | Yes | No | No |
| Single-profile local MCP server (`ach mcp`) | Yes | No | No |
| Zero required third-party dependencies | Yes | N/A | Rarely |

---

## Antigravity First-Class Features

- **Workspace Transplant (`ach mv`)**: Move a conversation (or an entire notebook group via `ach mv -g <group> <dir>`) to a new repository directory while preserving history.
- **Zero-Token In-Chat Fast Path**: `/history`, `/sessions`, `/find`, and `/recall` stream pre-formatted tables inside Antigravity with zero LLM generation overhead.

---

## Architecture & Security

- **SQLite WAL + FTS5 (`sessions_fts`)**: Sub-4ms full-text search with BM25 ranking, `PRAGMA user_version` schema migrations, and pre-migration WAL-safe backups.
- **3-Stage Pre-Index Redactor**: Strips PEM private keys, known token prefixes, and high-entropy secret assignments before indexing or MCP/context output.
- **Profile Isolation**: Separate SQLite databases per account/workspace via `profiles.toml`, `--profile <id>`, or `--all-profiles`.
- **Integrity-Verified Remote Delta Sync**: `ach sync --remote --remote-dir <path>` pushes hash-chained JSON envelopes per device and verifies chains fail-closed on pull while respecting tombstones.
- **Optional Extras**: `pip install "ach-cli[crypto]"` (SQLCipher + keyring), `ach-cli[watch]` (`watchdog`), `ach-cli[mcp]`.

---

## Support

- **Troubleshooting:** Run `ach doctor --json` first to inspect your SQLite/FTS5, adapter, and skill status (no transcripts or secrets are included).
- **Bugs & Ideas:** Open an issue on [GitHub Issues](https://github.com/AshraArc/ach-cli/issues) and include your `ach doctor --json` output.
- **Sponsor:** If `ach` saves you time, you can support ongoing development via [GitHub Sponsors](https://github.com/sponsors/AshraArc).

---

## License

MIT — see [LICENSE](LICENSE).
