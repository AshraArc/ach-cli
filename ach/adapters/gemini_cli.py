"""Gemini CLI adapter (`~/.gemini/tmp/<hash>/chats/session-*.json` -> `gemini --resume <id>`)."""

import glob
import json
import os
from typing import Dict, List, Optional

from ..config import logger
from .base import AdapterCapabilities, BaseAdapter, NormalizedSession, NormalizedTurn


class GeminiCliAdapter(BaseAdapter):
    cli_id = "gemini-cli"
    capabilities = AdapterCapabilities(can_resume=True, can_delete=False, can_transplant=False)

    def watch_roots(self, profile: Optional[Dict] = None) -> List[str]:
        env = (profile or {}).get("cli_env", {})
        base = env.get("GEMINI_CLI_HOME") or os.environ.get("GEMINI_CLI_HOME") or os.path.expanduser("~/.gemini")
        tmp_dir = os.path.join(base, "tmp")
        return [tmp_dir] if os.path.isdir(tmp_dir) else []

    def detect_sources(self, profile: Optional[Dict] = None) -> List[str]:
        env = (profile or {}).get("cli_env", {})
        base = env.get("GEMINI_CLI_HOME") or os.environ.get("GEMINI_CLI_HOME") or os.path.expanduser("~/.gemini")
        tmp_dir = os.path.join(base, "tmp")
        if not os.path.isdir(tmp_dir):
            return []
        return sorted(glob.glob(os.path.join(tmp_dir, "*", "chats", "session-*.json")))

    def parse(self, source_ref: str, profile_id: str = "default") -> Optional[NormalizedSession]:
        if not os.path.isfile(source_ref):
            return None
        mtime = os.path.getmtime(source_ref)
        try:
            with open(source_ref, "r", encoding="utf-8", errors="ignore") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("GeminiCliAdapter: skipping unreadable/malformed JSON %s: %s", source_ref, exc)
            return None

        if not isinstance(data, dict):
            return None

        native_id = str(data.get("sessionId") or os.path.splitext(os.path.basename(source_ref))[0])
        messages = data.get("messages") or []
        turns: List[NormalizedTurn] = []
        first_prompt = ""
        seq = 0
        for m in messages:
            if not isinstance(m, dict):
                continue
            role = "user" if m.get("type") in ("user", "human") or m.get("role") == "user" else "assistant"
            text = str(m.get("content", "") or "").strip()
            if not text:
                continue
            seq += 1
            if role == "user" and not first_prompt:
                first_prompt = text
            turns.append(NormalizedTurn(seq=seq, role=role, text=text))

        title = (first_prompt[:45] + ("..." if len(first_prompt) > 45 else "")) if first_prompt else "Untitled Chat"
        session = NormalizedSession(
            uid=NormalizedSession.compute_uid(profile_id, self.cli_id, native_id),
            native_id=native_id,
            profile_id=profile_id,
            cli_id=self.cli_id,
            workspace_path=str(data.get("workspace") or ""),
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
        return ["gemini", "--resume", session.native_id]
