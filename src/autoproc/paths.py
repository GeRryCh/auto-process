"""Repo-root-relative locations for the bundled preset/config directories.

eq-presets/ and configs/ live at the REPO ROOT, not next to this package. This
module is at src/autoproc/paths.py, so the root is three directories up; anchor
everything to it explicitly (the old __file__-relative form assumed the code sat
at the repo root and would resolve wrong from inside the package)."""

import os

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
EQ_PRESET_DIR = os.path.join(ROOT, "eq-presets")
CONFIG_DIR = os.path.join(ROOT, "configs")
CONFIG_AUTONAME = "autoproc.json"   # a config JSON by this name in song_dir is auto-loaded
