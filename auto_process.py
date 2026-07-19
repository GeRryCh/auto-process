#!/usr/bin/env python3
"""Thin entry-point shim — the real code lives in src/autoproc/.

Keeps the documented invocation working unchanged:
    ./.venv/bin/python auto_process.py <song-dir> ...
(see CLAUDE.md — call the venv interpreter by absolute path). Puts src/ on the
path so `autoproc` imports without an editable install; the pyproject also exposes
a console entry point (`auto-process`) after `pip install -e .`.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))

from autoproc.cli import main

if __name__ == "__main__":
    main()
