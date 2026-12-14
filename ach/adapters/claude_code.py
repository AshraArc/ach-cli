"""Claude Code CLI adapter (`~/.claude/projects/<encoded-cwd>/<uuid>.jsonl` -> `claude --resume <id>`)."""

import glob
import json
import os
from typing import Dict, List, Optional

from ..config import logger
from .base import AdapterCapabilities, BaseAdapter, NormalizedSession, NormalizedTurn


class ClaudeCodeAdapter(BaseAdapter):
    cli_id = "claude-code"
    capabilities = AdapterCapabilities(can_resume=True, can_delete=False, can_transplant=False)

    def watch_roots(self, profile: Optional[Dict] = None) -> List[str]:
        env = (profile or {}).get("cli_env", {})
        base = env.get("CLAUDE_CONFIG_DIR") or os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
        proj_dir = os.path.join(base, "projects")
        return [proj_dir] if os.path.isdir(proj_dir) else []

    def detect_sources(self, profile: Optional[Dict] = None) -> List[str]:
        env = (profile or {}).get("cli_env", {})
        base = env.get("CLAUDE_CONFIG_DIR") or os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
        proj_dir = os.path.join(base, "projects")
        if not os.path.isdir(proj_dir):
            return []
        return sorted(glob.glob(os.path.join(proj_dir, "*", "*.jsonl")))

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
                        logger.warning("ClaudeCodeAdapter: skipping malformed JSONL line %d in %s: %s", line_no, source_ref, exc)
                        continue
                    if not workspace and entry.get("cwd"):
                        workspace = str(entry["cwd"])
                    role = entry.get("type") or (entry.get("message") or {}).get("role")
                    msg = entry.get("message") or {}
                    content = msg.get("content", entry.get("content", ""))
                    if isinstance(content, list):
                        text = " ".join(
                            str(b.get("text", "")) for b in content if isinstance(b, dict) and b.get("type") == "text"
                        ).strip()
                    else:
                        text = str(content or "").strip()
                    if not text:
                        continue
                    if role in ("user", "human"):
                        seq += 1
                        if not first_prompt:
                            first_prompt = text
                        turns.append(NormalizedTurn(seq=seq, role="user", text=text))
                    elif role == "assistant":
                        seq += 1
                        turns.append(NormalizedTurn(seq=seq, role="assistant", text=text))
        except OSError as exc:
            logger.warning("ClaudeCodeAdapter: unreadable file %s: %s", source_ref, exc)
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
        return ["claude", "--resume", session.native_id]
