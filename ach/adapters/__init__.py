"""Adapter registry for multi-CLI history ingestion."""

from typing import Dict, List, Optional

from .aider import AiderAdapter
from .antigravity import AntigravityAdapter
from .base import AdapterCapabilities, BaseAdapter, NormalizedSession, NormalizedTurn
from .claude_code import ClaudeCodeAdapter
from .codex import CodexAdapter
from .gemini_cli import GeminiCliAdapter

ADAPTERS: Dict[str, BaseAdapter] = {
    "antigravity": AntigravityAdapter(),
    "claude-code": ClaudeCodeAdapter(),
    "codex": CodexAdapter(),
    "gemini-cli": GeminiCliAdapter(),
    "aider": AiderAdapter(),
}


def get_adapter(cli_id: str) -> Optional[BaseAdapter]:
    return ADAPTERS.get(cli_id.lower())


def list_adapters() -> List[BaseAdapter]:
    return list(ADAPTERS.values())


__all__ = [
    "ADAPTERS",
    "AdapterCapabilities",
    "BaseAdapter",
    "NormalizedSession",
    "NormalizedTurn",
    "AntigravityAdapter",
    "ClaudeCodeAdapter",
    "CodexAdapter",
    "GeminiCliAdapter",
    "AiderAdapter",
    "get_adapter",
    "list_adapters",
]
