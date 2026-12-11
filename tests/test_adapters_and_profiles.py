import pathlib
"""Tests for Hardened Step 4 (Multi-CLI Adapters + 3-Stage Redactor) and Step 5 (Hardened Profiles)."""

import base64
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import ach
from ach.adapters import get_adapter, list_adapters
from ach.profiles import (
    build_scoped_env,
    compute_auto_tags,
    deduplicate_sessions,
    get_profile_db_path,
    load_profiles_toml,
    resolve_active_profile,
    resolve_query_profiles,
    search_profiles,
    validate_cli_env,
    validate_profile_id,
)
from ach.redactor import redact_secrets


class TestAdaptersRedactorAndProfiles(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="ach_s45_hardened_")

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_adapter_registry(self):
        names = {a.cli_id for a in list_adapters()}
        self.assertEqual(names, {"antigravity", "claude-code", "codex", "gemini-cli", "aider"})
        self.assertTrue(get_adapter("antigravity").capabilities.can_transplant)
        self.assertFalse(get_adapter("claude-code").capabilities.can_transplant)

    def test_all_five_adapters_and_malformed_jsonl_resilience(self):
        agy_file = os.path.join(self.test_dir, "cid-agy-1", ".system_generated", "logs", "transcript.jsonl")
        os.makedirs(os.path.dirname(agy_file), exist_ok=True)
        with open(agy_file, "w", encoding="utf-8") as f:
            f.write("{not valid json\n")
            f.write(json.dumps({"type": "USER_INPUT", "content": "Fix WAL checkpoint"}) + "\n")
            f.write(json.dumps({"type": "PLANNER_RESPONSE", "content": "Done."}) + "\n")
        s_agy = get_adapter("antigravity").parse(agy_file, profile_id="work")
        self.assertEqual(s_agy.native_id, "cid-agy-1")
        self.assertEqual(s_agy.turn_count, 2)

        cc_file = os.path.join(self.test_dir, "cc-uuid-1.jsonl")
        with open(cc_file, "w", encoding="utf-8") as f:
            f.write("CORRUPT LINE\n")
            f.write(json.dumps({"type": "user", "cwd": "/tmp/repo", "message": {"role": "user", "content": "Refactor auth"}}) + "\n")
            f.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Refactored."}]}}) + "\n")
        s_cc = get_adapter("claude-code").parse(cc_file, profile_id="work")
        self.assertEqual(s_cc.native_id, "cc-uuid-1")

        cdx_file = os.path.join(self.test_dir, "rollout-2026.jsonl")
        with open(cdx_file, "w", encoding="utf-8") as f:
            f.write(json.dumps({"id": "cdx-42", "cwd": "/tmp/api", "role": "user", "content": "Add rate limit"}) + "\n")
        s_cdx = get_adapter("codex").parse(cdx_file)
        self.assertEqual(s_cdx.native_id, "cdx-42")

        gem_file = os.path.join(self.test_dir, "session-99.json")
        with open(gem_file, "w", encoding="utf-8") as f:
            json.dump({"sessionId": "gem-99", "messages": [{"type": "user", "content": "Explain FTS5"}]}, f)
        s_gem = get_adapter("gemini-cli").parse(gem_file)
        self.assertEqual(s_gem.native_id, "gem-99")

        aider_file = os.path.join(self.test_dir, ".aider.chat.history.md")
        with open(aider_file, "w", encoding="utf-8") as f:
            f.write("#### Add unit tests\nAdded tests for parser.\n")
        s_aid = get_adapter("aider").parse(aider_file)
        self.assertEqual(s_aid.turn_count, 2)

    def test_hardened_redactor_3_stages_and_idempotency(self):
        git_sha = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
        uuid_val = "119d0646-7639-4a15-aca2-3ac255f65e08"
        sri_hash = "sha256-47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU="
        b64_basic = base64.b64encode(b"admin:supersecretpass123").decode("ascii")
        pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA1234567890abcdef\n-----END RSA PRIVATE KEY-----"
        sample = (
            f"commit {git_sha} session {uuid_val} integrity={sri_hash}\n"
            f"{pem}\n"
            "db=postgres://alice:TopSecretPass99@db.internal:5432/prod\n"
            "Authorization: Bearer supersecrettokenvalue1234567890\n"
            "openai sk-proj-abcdefghijklmnopqrstuvwxyz123456 "
            "slack xoxb-123456789012-abcdef123456\n"
            f"encoded={b64_basic}\n"
        )
        once = redact_secrets(sample)
        twice = redact_secrets(once)
        self.assertEqual(once, twice)  # Idempotent
        self.assertIn(git_sha, once)
        self.assertIn(uuid_val, once)
        self.assertIn(sri_hash, once)
        self.assertIn("[REDACTED:PRIVATE_KEY]", once)
        self.assertIn("postgres://[REDACTED:URI_CRED]@db.internal", once)
        self.assertIn("[REDACTED:AUTH_HEADER]", once)
        self.assertIn("[REDACTED:OPENAI_KEY]", once)
        self.assertIn("[REDACTED:SLACK_TOKEN]", once)
        self.assertIn("[REDACTED:B64_SECRET]", once)
        self.assertNotIn("TopSecretPass99", once)
        self.assertNotIn("MIIEpAIBAAKCAQEA", once)

    def test_hardened_profiles_validation_anti_hijack_and_policy_gate(self):
        # Profile ID validation
        self.assertEqual(validate_profile_id("work-acme_1"), "work-acme_1")
        with self.assertRaises(ValueError):
            validate_profile_id("../escape")

        # Dangerous cli_env blocking
        with self.assertRaises(ValueError):
            validate_cli_env({"LD_PRELOAD": "/tmp/evil.so"})
        with self.assertRaises(ValueError):
            validate_cli_env({"DYLD_INSERT_LIBRARIES": "/tmp/evil.dylib"})

        work_dir = os.path.join(self.test_dir, "work", "api")
        untrusted_dir = os.path.join(self.test_dir, "untrusted")
        os.makedirs(work_dir, exist_ok=True)
        os.makedirs(untrusted_dir, exist_ok=True)

        toml_path = os.path.join(self.test_dir, "profiles.toml")
        with open(toml_path, "w", encoding="utf-8") as f:
            f.write(
                f'[profiles.personal]\n'
                f'root_paths = ["{pathlib.Path(self.test_dir, "personal").as_posix()}/**"]\n'
                f'isolated = false\n\n'
                f'[profiles.work]\n'
                f'root_paths = ["{pathlib.Path(self.test_dir, "work").as_posix()}/**"]\n'
                f'isolated = false\n'
                f'[profiles.work.cli_env]\n'
                f'CLAUDE_CONFIG_DIR = "~/.claude-work"\n\n'
                f'[profiles.client-nda]\n'
                f'root_paths = ["{pathlib.Path(self.test_dir, "nda").as_posix()}/**"]\n'
                f'isolated = true\n'
            )

        if os.name == "posix":
            os.chmod(toml_path, 0o666)
            with self.assertRaises(PermissionError):
                load_profiles_toml(toml_path)
            os.chmod(toml_path, 0o600)

            sym_path = os.path.join(self.test_dir, "profiles_link.toml")
            os.symlink(toml_path, sym_path)
            with self.assertRaises(PermissionError):
                load_profiles_toml(sym_path)

        profiles = load_profiles_toml(toml_path)
        self.assertEqual(resolve_active_profile(cwd=work_dir, profiles=profiles), "work")

        # Anti-hijack: untrusted repo dropping `.ach-profile` with `work` or `client-nda` must be ignored
        with open(os.path.join(untrusted_dir, ".ach-profile"), "w", encoding="utf-8") as f:
            f.write("work\n")
        if os.name == "posix":
            os.chmod(os.path.join(untrusted_dir, ".ach-profile"), 0o600)
        self.assertEqual(resolve_active_profile(cwd=untrusted_dir, profiles=profiles), "default")

        # Parent env scrubbing
        scoped_env = build_scoped_env(
            profiles["work"],
            base_env={"PATH": "/usr/bin", "OPENAI_API_KEY": "leaked", "ANTHROPIC_API_KEY": "leaked2"},
        )
        self.assertNotIn("OPENAI_API_KEY", scoped_env)
        self.assertNotIn("ANTHROPIC_API_KEY", scoped_env)
        self.assertEqual(scoped_env["PATH"], "/usr/bin")
        self.assertTrue(scoped_env["CLAUDE_CONFIG_DIR"].endswith(".claude-work"))

        # Single policy gate rejects mixed isolated queries (`-p personal,client-nda`)
        with self.assertRaises(ValueError):
            resolve_query_profiles(profiles, requested_profiles=["personal", "client-nda"], base_dir=self.test_dir)

        # Populate isolated DBs and test parallel search
        now = time.time()
        for pid, content in [
            ("personal", "Personal OAuth notes"),
            ("work", "Work OAuth middleware fix"),
            ("client-nda", "Secret NDA OAuth audit"),
        ]:
            db_path = get_profile_db_path(pid, base_dir=self.test_dir)
            ach.write_session(
                {"id": f"{pid}-1", "mtime": now, "msgs": 2, "group": "Sec", "title": f"{pid} OAuth", "content": content},
                db_path=db_path,
            )

        all_hits = search_profiles("OAuth", profiles, all_profiles=True, base_dir=self.test_dir)
        self.assertEqual({h["profile_id"] for h in all_hits}, {"personal", "work"})

        nda_hits = search_profiles("OAuth", profiles, requested_profiles=["client-nda"], base_dir=self.test_dir)
        self.assertEqual({h["profile_id"] for h in nda_hits}, {"client-nda"})

        tags = compute_auto_tags("claude-code", workspace_path="/tmp/my-repo", branch="main")
        self.assertEqual(tags, ["cli:claude-code", "repo:my-repo", "branch:main"])
        deduped = deduplicate_sessions([{"uid": "u1", "content_hash": "h1"}, {"uid": "u1", "content_hash": "h1"}])
        self.assertEqual(len(deduped), 1)


if __name__ == "__main__":
    unittest.main()
