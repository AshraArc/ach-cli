"""Base adapter contract and canonical normalized session models for multi-CLI support."""

import hashlib
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional


@dataclass(frozen=True)
class AdapterCapabilities:
    can_resume: bool = True
    can_delete: bool = False
    can_transplant: bool = False


@dataclass
class NormalizedTurn:
    seq: int
    role: str
    text: str
    tool_name: Optional[str] = None
    ts: Optional[float] = None


@dataclass
class NormalizedSession:
    uid: str
    native_id: str
    profile_id: str
    cli_id: str
    workspace_path: str = ""
    git_repo_id: str = ""
    title: str = "Untitled Chat"
    created_at: float = 0.0
    updated_at: float = 0.0
    turn_count: int = 0
    model_tags: List[str] = field(default_factory=list)
    source_path: str = ""
    source_mtime: float = 0.0
    content_hash: str = ""
    turns: List[NormalizedTurn] = field(default_factory=list)

    @staticmethod
    def compute_uid(profile_id, cli_id, native_id):
        raw = f"{profile_id}:{cli_id}:{native_id}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def full_text(self):
        return " ".join(t.text for t in self.turns if t.text)

    def ensure_hashes(self):
        if not self.uid:
            self.uid = self.compute_uid(self.profile_id, self.cli_id, self.native_id)
        if not self.content_hash:
            self.content_hash = hashlib.sha256(self.full_text().encode("utf-8")).hexdigest()
        return self


class BaseAdapter:
    """Abstract base class for AI CLI history adapters."""

    cli_id: str = "generic"
    capabilities: AdapterCapabilities = AdapterCapabilities()

    def detect_sources(self, profile: Optional[Dict] = None) -> List[str]:
        """Return candidate transcript/database file paths for this CLI."""
        return []

    def watch_roots(self, profile: Optional[Dict] = None) -> List[str]:
        """Return existing root directories to watch for live transcript updates."""
        return []

    def scan_modified(self, cursor: Optional[Dict[str, float]] = None, profile: Optional[Dict] = None) -> List[str]:
        """Return source paths whose mtime is newer than cursor[path]."""
        cursor = cursor or {}
        modified = []
        for path in self.detect_sources(profile=profile):
            try:
                mtime = os.path.getmtime(path)
                if mtime > cursor.get(path, 0.0):
                    modified.append(path)
            except OSError:
                continue
        return modified

    def parse(self, source_ref: str, profile_id: str = "default") -> Optional[NormalizedSession]:
        """Parse a source file into a NormalizedSession. Must not crash on malformed lines."""
        raise NotImplementedError

    def resume_cmd(self, session: NormalizedSession, profile: Optional[Dict] = None) -> List[str]:
        """Return argv list to resume this session in its native CLI."""
        raise NotImplementedError
