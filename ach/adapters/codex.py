"""OpenAI Codex CLI adapter (`~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` -> `codex resume <id>`)."""

import glob
import json
import os
from typing import Dict, List, Optional

from ..config import logger
from .base import AdapterCapabilities, BaseAdapter, NormalizedSession, NormalizedTurn


class CodexAdapter(BaseAdapter):
    cli_id = "codex"
    capabilities = AdapterCapabilities(can_resume=True, can_delete=False, can_transplant=False)

    def watch_roots(self, profile: Optional[Dict] = None) -> List[str]:
        env = (profile or {}).get("cli_env", {})
        base = env.get("CODEX_HOME") or os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
        sessions_dir = os.path.join(base, "sessions")
        return [sessions_dir] if os.path.isdir(sessions_dir) else []

    def detect_sources(self, profile: Optional[Dict] = None) -> List[str]:
        env = (profile or {}).get("cli_env", {})
        base = env.get("CODEX_HOME") or os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
        sessions_dir = os.path.join(base, "sessions")
        if not os.path.isdir(sessions_dir):
            return []
        return sorted(glob.glob(os.path.join(sessions_dir, "*", "*", "*", "rollout-*.jsonl")))

    def parse(self, source_ref: str, profile_id: str = "default") -> Optional[NormalizedSession]:
        if not os.path.isfile(source_ref):
            return None
        native_id = os.path.splitext(os.path.basename(source_ref))[0]
        mtime = os.path.getmtime(source_ref)
        turns: List[NormalizedTurn] = []
        first_prompt = ""
        workspace = ""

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
                        logger.warning("CodexAdapter: skipping malformed JSONL line %d in %s: %s", line_no, source_ref, exc)
                        continue
                    if entry.get("id") and seq == 0:
                        native_id = str(entry["id"])
                    payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else entry
                    if not workspace and (entry.get("cwd") or payload.get("cwd")):
                        workspace = str(entry.get("cwd") or payload.get("cwd"))
                    role = payload.get("role") or entry.get("role")
                    content = payload.get("content", "")
                    if not role and entry.get("type") == "event_msg":
                        ev_type = payload.get("type")
                        if ev_type == "user_message":
                            role = "user"
                            content = payload.get("message", "")
                        elif ev_type == "agent_message":
                            role = "assistant"
                            content = payload.get("message", "")
                    if isinstance(content, list):
                        text = " ".join(
                            str(b.get("text", "")) for b in content if isinstance(b, dict)
                        ).strip()
                    else:
                        text = str(content or "").strip()
                    if not text or role not in ("user", "assistant"):
                        continue
                    seq += 1
                    if role == "user" and not first_prompt:
                        first_prompt = text
                    turns.append(NormalizedTurn(seq=seq, role=role, text=text))
        except OSError as exc:
            logger.warning("CodexAdapter: unreadable file %s: %s", source_ref, exc)
            return None

        title = (first_prompt[:45] + ("..." if len(first_prompt) > 45 else "")) if first_prompt else "Untitled Chat"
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
        return ["codex", "resume", session.native_id]
