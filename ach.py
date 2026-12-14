#!/usr/bin/env python3
"""Thin executable shim for ach-cli.

Delegates to ach.cli:main so that direct script execution (e.g. via get.sh /
get.ps1 shims or `python ach.py`) uses the modular `ach` package.
"""
import os
import sys


def _configure_stdio() -> None:
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


if __name__ == "__main__":
    _configure_stdio()
    _root = os.path.dirname(os.path.abspath(__file__))
    if _root not in sys.path:
        sys.path.insert(0, _root)
    from ach.cli import main

    raise SystemExit(main())
