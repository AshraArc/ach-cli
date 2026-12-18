#!/usr/bin/env python3
"""Seed an isolated demo environment for recording the ach-cli demo GIF.

Never touches real user data. Prints shell `export` lines for `eval`.
"""
import argparse
import json
import os
import shutil
import subprocess
import time


def _write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def _remove_readonly(func, path, _exc_info):
    try:
        os.chmod(path, 0o700)
        func(path)
    except OSError:
        pass


def seed_demo(target_dir):
    root = os.path.abspath(os.path.expanduser(target_dir))
    if os.path.exists(root):
        shutil.rmtree(root, onerror=_remove_readonly)
    os.makedirs(root, exist_ok=True)

    data_dir = os.path.join(root, "data")
    env_dir = os.path.join(root, "env")
    agy_brain = os.path.join(env_dir, "agy")
    claude_dir = os.path.join(env_dir, "claude")
    codex_dir = os.path.join(env_dir, "codex")
    gemini_dir = os.path.join(env_dir, "gemini")
    repo_dir = os.path.join(root, "repos", "payments-api")
    search_repo = os.path.join(root, "repos", "search-engine")

    os.makedirs(data_dir, exist_ok=True)
    os.makedirs(repo_dir, exist_ok=True)
    os.makedirs(search_repo, exist_ok=True)

    # 1. Initialize a real tiny git repo with 1 committed file + 1 modified uncommitted file
    _write(
        os.path.join(repo_dir, "webhooks.py"),
        "def verify_signature(payload, sig):\n    return True\n",
    )
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.email", "demo@ach-cli.local"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Ach Demo"], cwd=repo_dir, check=True)
    subprocess.run(["git", "add", "webhooks.py"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "Initial webhook handler"], cwd=repo_dir, check=True)
    # Introduce uncommitted drift
    _write(
        os.path.join(repo_dir, "webhooks.py"),
        "def verify_signature(payload, sig, tolerance=300):\n    return bool(sig)\n",
    )

    now = time.time()

    # 2. Claude Code session (most recent, includes fake Stripe/OpenAI-style key for live redaction)
    cc_file = os.path.join(claude_dir, "projects", "payments-api", "cc-stripe-001.jsonl")
    cc_lines = [
        json.dumps(
            {
                "type": "user",
                "cwd": repo_dir,
                "message": {
                    "role": "user",
                    "content": "Fix Stripe webhook signature timeout in webhooks.py. Local test env uses STRIPE_API_KEY=sk-proj-DemoFakeKey1234567890abcdef1234",
                },
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "cwd": repo_dir,
                "message": {
                    "role": "assistant",
                    "content": "Increased tolerance window to 300s and validated clock skew handling in verify_signature().",
                },
            }
        ),
    ]
    _write(cc_file, "\n".join(cc_lines) + "\n")
    os.utime(cc_file, (now, now))

    # 3. Codex session
    codex_file = os.path.join(codex_dir, "sessions", "2026", "12", "14", "rollout-pg-pool-002.jsonl")
    codex_lines = [
        json.dumps({"cwd": repo_dir, "payload": {"role": "user", "content": "Refactor Postgres connection pool retry"}}),
        json.dumps({"cwd": repo_dir, "payload": {"role": "assistant", "content": "Added exponential backoff with jitter for transient pool exhaustion."}}),
    ]
    _write(codex_file, "\n".join(codex_lines) + "\n")
    os.utime(codex_file, (now - 1800, now - 1800))

    # 4. Gemini CLI session
    gemini_file = os.path.join(gemini_dir, "tmp", "payments-api", "chats", "session-otel-003.json")
    gemini_payload = {
        "sessionId": "gem-otel-003",
        "messages": [
            {"type": "user", "content": "Add OpenTelemetry tracing to worker queue"},
            {"type": "gemini", "content": "Instrumented Celery tasks with OTLP span propagation."},
        ],
    }
    _write(gemini_file, json.dumps(gemini_payload, indent=2))
    os.utime(gemini_file, (now - 3600, now - 3600))

    # 5. Antigravity session
    agy_file = os.path.join(agy_brain, "agy-fts5-004", ".system_generated", "logs", "transcript.jsonl")
    agy_lines = [
        json.dumps({"type": "USER_INPUT", "content": "Migrate session index to SQLite FTS5 WAL"}),
        json.dumps({"type": "PLANNER_RESPONSE", "content": "Enabled WAL journal mode and unicode61 FTS5 tokenizer."}),
    ]
    _write(agy_file, "\n".join(agy_lines) + "\n")
    os.utime(agy_file, (now - 7200, now - 7200))
    _write(os.path.join(data_dir, "workspaces.json"), json.dumps({"agy-fts5-004": search_repo}, indent=2))

    # 6. Aider session
    aider_file = os.path.join(repo_dir, ".aider.chat.history.md")
    _write(
        aider_file,
        "# aider chat started at 2026-12-14 18:00:00\n\n#### Tighten CSP headers on checkout route\n\nUpdated Content-Security-Policy to disallow unsafe-inline scripts.\n",
    )
    os.utime(aider_file, (now - 10800, now - 10800))

    # Print shell export lines
    print(f'export ACH_DATA_DIR="{data_dir}"')
    print(f'export AGY_BRAIN_DIR="{agy_brain}"')
    print(f'export CLAUDE_CONFIG_DIR="{claude_dir}"')
    print(f'export CODEX_HOME="{codex_dir}"')
    print(f'export GEMINI_CLI_HOME="{gemini_dir}"')
    print(f'export ACH_DEMO_REPO="{repo_dir}"')


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Seed isolated ach-cli demo data")
    parser.add_argument("target_dir", nargs="?", default="/tmp/ach-demo")
    args = parser.parse_args()
    seed_demo(args.target_dir)
