"""Headless test setup: src/ on the path, pygame without a screen, no real data folder."""

import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ["DODI_DATA_DIR"] = str(Path(tempfile.gettempdir()) / "dodi-orb-tests-unused")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
