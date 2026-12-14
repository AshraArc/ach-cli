"""Aider CLI adapter (`<workspace>/.aider.chat.history.md` -> `aider --restore-chat-history`)."""

import hashlib
import os
import re
from typing import Dict, List, Optional

from ..config import logger
from .base import AdapterCapabilities, BaseAdapter, NormalizedSession, NormalizedTurn

_AIDER_TURN_RE = re.compile(r"^####\s+(.*)$", re.MULTILINE)


class AiderAdapter(BaseAdapter):
    cli_id = "aider"
    capabilities = AdapterCapabilities(can_resume=True, can_delete=False, can_transplant=False)

    def watch_roots(self, profile: Optional[Dict] = None) -> List[str]:
        roots = (profile or {}).get("root_paths") or []
        found = []
        for r in roots:
            p = os.path.expanduser(r.rstrip("*").rstrip("/"))
            if os.path.isdir(p):
                found.append(p)
        return sorted(set(found))

    def detect_sources(self, profile: Optional[Dict] = None) -> List[str]:
        roots = (profile or {}).get("root_paths") or [os.getcwd()]
        found = []
        for r in roots:
            cand = os.path.join(os.path.expanduser(r.rstrip("*").rstrip("/")), ".aider.chat.history.md")
            if os.path.isfile(cand):
                found.append(cand)
        return sorted(set(found))

    def parse(self, source_ref: str, profile_id: str = "default") -> Optional[NormalizedSession]:
        if not os.path.isfile(source_ref):
            return None
        mtime = os.path.getmtime(source_ref)
        workspace = os.path.dirname(os.path.abspath(source_ref))
        native_id = hashlib.sha1(workspace.encode("utf-8")).hexdigest()[:16]

        try:
            with open(source_ref, "r", encoding="utf-8", errors="ignore") as f:
                raw = f.read()
        except OSError as exc:
            logger.warning("AiderAdapter: unreadable file %s: %s", source_ref, exc)
            return None

        turns: List[NormalizedTurn] = []
        first_prompt = ""
        seq = 0
        matches = list(_AIDER_TURN_RE.finditer(raw))
        for idx, m in enumerate(matches):
            user_text = m.group(1).strip()
            if user_text:
                seq += 1
                if not first_prompt:
                    first_prompt = user_text
                turns.append(NormalizedTurn(seq=seq, role="user", text=user_text))
            body_start = m.end()
            body_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw)
            assistant_text = raw[body_start:body_end].strip()
            if assistant_text:
                seq += 1
                turns.append(NormalizedTurn(seq=seq, role="assistant", text=assistant_text))

        title = (first_prompt[:45] + ("..." if len(first_prompt) > 45 else "")) if first_prompt else f"Aider ({os.path.basename(workspace)})"
        session = NormalizedSession(
            uid=NormalizedSession.compute_uid(profile_id, self.cli_id, native_id),
            native_id=native_id,
            profile_id=profile_id,
            cli_id=self.cli_id,
            workspace_path=workspace,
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
        return ["aider", "--restore-chat-history"]
