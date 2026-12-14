"""Antigravity CLI adapter (`agy --conversation <id>`)."""

import glob
import json
import os
from typing import Dict, List, Optional

from ..config import clean_text, logger
from .base import AdapterCapabilities, BaseAdapter, NormalizedSession, NormalizedTurn


class AntigravityAdapter(BaseAdapter):
    cli_id = "antigravity"
    capabilities = AdapterCapabilities(can_resume=True, can_delete=True, can_transplant=True)

    def watch_roots(self, profile: Optional[Dict] = None) -> List[str]:
        env = (profile or {}).get("cli_env", {})
        brain_dir = env.get("AGY_BRAIN_DIR") or os.environ.get("AGY_BRAIN_DIR") or os.path.expanduser("~/.gemini/antigravity-cli/brain")
        return [brain_dir] if os.path.isdir(brain_dir) else []

    def detect_sources(self, profile: Optional[Dict] = None) -> List[str]:
        env = (profile or {}).get("cli_env", {})
        brain_dir = env.get("AGY_BRAIN_DIR") or os.environ.get("AGY_BRAIN_DIR") or os.path.expanduser("~/.gemini/antigravity-cli/brain")
        if not os.path.isdir(brain_dir):
            return []
        return sorted(glob.glob(os.path.join(brain_dir, "*", ".system_generated", "logs", "transcript*.jsonl")))

    def parse(self, source_ref: str, profile_id: str = "default") -> Optional[NormalizedSession]:
        if not os.path.isfile(source_ref):
            return None
        parts = os.path.abspath(source_ref).split(os.sep)
        native_id = parts[-4] if len(parts) >= 4 else os.path.splitext(os.path.basename(source_ref))[0]
        mtime = os.path.getmtime(source_ref)
        turns: List[NormalizedTurn] = []
        first_prompt = ""

        try:
            with open(source_ref, "r", encoding="utf-8", errors="ignore") as f:
                seq = 0
                for line_no, line in enumerate(f, 1):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError as exc:
                        logger.warning("AntigravityAdapter: skipping malformed JSONL line %d in %s: %s", line_no, source_ref, exc)
                        continue
                    t = entry.get("type")
                    text = clean_text(entry.get("content", ""))
                    if not text:
                        continue
                    if t == "USER_INPUT":
                        seq += 1
                        if not first_prompt:
                            first_prompt = text
                        turns.append(NormalizedTurn(seq=seq, role="user", text=text))
                    elif t in ("PLANNER_RESPONSE", "SYSTEM_MESSAGE"):
                        seq += 1
                        turns.append(NormalizedTurn(seq=seq, role="assistant", text=text))
        except OSError as exc:
            logger.warning("AntigravityAdapter: unreadable file %s: %s", source_ref, exc)
            return None

        title = (first_prompt[:45] + ("..." if len(first_prompt) > 45 else "")) if first_prompt else "Untitled Chat"
        session = NormalizedSession(
            uid=NormalizedSession.compute_uid(profile_id, self.cli_id, native_id),
            native_id=native_id,
            profile_id=profile_id,
            cli_id=self.cli_id,
            title=title,
            created_at=mtime,
            updated_at=mtime,
            turn_count=len(turns),
            source_path=source_ref,
            source_mtime=mtime,
            turns=turns,
        )
        return session.ensure_hashes()

    def resume_cmd(self, session: NormalizedSession, profile: Optional[Dict] = None) -> List[str]:
        return ["agy", "--conversation", session.native_id]
