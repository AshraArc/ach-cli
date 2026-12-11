"""Unit tests for Stage 4 (shell completions) and Stage 5 (fuzzy split-pane TUI)."""

import io
import unittest
from contextlib import redirect_stdout
from unittest import mock

from ach import cli, completions, tui


class TestStage4Completions(unittest.TestCase):
    def test_all_four_shells_contain_subcommands_and_flags(self):
        for shell in ("bash", "zsh", "fish", "pwsh"):
            script = completions.generate_completions(shell)
            self.assertIn("sync", script)
            self.assertIn("doctor", script)
            self.assertIn("completions", script)
            self.assertIn("prune", script)
            self.assertIn("profile", script)
            self.assertIn("older-than", script)
            self.assertIn("dry-run", script)
            self.assertIn("remote", script)

    def test_invalid_shell_raises_value_error(self):
        with self.assertRaises(ValueError):
            completions.generate_completions("csh")

    def test_cli_completions_emits_pure_stdout(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            cli.main(["completions", "bash"])
        out = buf.getvalue()
        self.assertTrue(out.startswith("# bash completion for ach\n"))
        self.assertIn("complete -F _ach_completions ach", out)


class TestStage5FuzzyTUI(unittest.TestCase):
    def test_filter_sessions_fuzzy_ranks_exact_over_subsequence(self):
        sessions = [
            {"id": "1", "title": "Alpha Beta Gamma", "group": "gen", "workspace": "/a", "mtime": 100.0},
            {"id": "2", "title": "OAuth Token Refresh", "group": "auth", "workspace": "/b", "mtime": 200.0},
            {"id": "3", "title": "Other Architecture Update", "group": "arch", "workspace": "/c", "mtime": 300.0},
        ]
        hits = tui.filter_sessions_fuzzy("oauth", sessions)
        self.assertEqual(hits[0]["id"], "2")

        all_hits = tui.filter_sessions_fuzzy("", sessions, limit=2)
        self.assertEqual(len(all_hits), 2)

    def test_compute_pane_layout_collapses_on_narrow_or_short_terminal(self):
        wide = tui.compute_pane_layout(100, 30)
        self.assertTrue(wide["show_preview"])
        self.assertGreater(wide["right_width"], 0)

        narrow = tui.compute_pane_layout(55, 30)
        self.assertFalse(narrow["show_preview"])
        self.assertEqual(narrow["right_width"], 0)

        short = tui.compute_pane_layout(100, 10)
        self.assertFalse(short["show_preview"])
        self.assertEqual(short["right_width"], 0)

    def test_fuzzy_tui_falls_back_on_dumb_term_and_non_tty(self):
        self.assertFalse(tui.should_use_fuzzy_tui(term="dumb", is_tty=True, has_curses=True))
        self.assertFalse(tui.should_use_fuzzy_tui(term="xterm-256color", is_tty=False, has_curses=True))
        self.assertFalse(tui.should_use_fuzzy_tui(term="xterm-256color", is_tty=True, has_curses=False))
        self.assertTrue(tui.should_use_fuzzy_tui(term="xterm-256color", is_tty=True, has_curses=True))

        fallback_called = []
        with mock.patch.object(tui, "should_use_fuzzy_tui", return_value=False):
            tui.run_fuzzy_tui(sessions=[], fallback_fn=lambda: fallback_called.append(True))
        self.assertEqual(fallback_called, [True])

    def test_scroll_window_and_preview_secret_redaction(self):
        # Scrolling down past visible_rows=5 shifts scroll_offset smoothly
        sel, off = tui.compute_scroll_window(selected=6, total=20, visible_rows=5, scroll_offset=0)
        self.assertEqual((sel, off), (6, 2))
        sel, off = tui.compute_scroll_window(selected=1, total=20, visible_rows=5, scroll_offset=2)
        self.assertEqual((sel, off), (1, 1))

        # Preview text must be redacted and wrapped cleanly
        sess = {"content": "Using key sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456 in production " + ("a" * 80)}
        lines = tui.format_preview_lines(sess, width=30, max_lines=5)
        joined = "".join(lines)
        self.assertNotIn("sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456", joined)
        self.assertIn("[REDACTED", joined)
        self.assertTrue(all(len(ln) <= 30 for ln in lines))


if __name__ == "__main__":
    unittest.main()
