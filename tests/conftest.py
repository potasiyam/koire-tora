"""Isolate the import-time app instance from the real board data.

``app.py`` builds ``app = create_app()`` at import time. Without a redirect a
test run would migrate the live ``data/board.db``. Every test itself uses
``tmp_path``; this only keeps that unused module-level instance in a throwaway
directory inside the project.
"""
from __future__ import annotations

import atexit
import os
import shutil
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_isolated_data_dir = tempfile.mkdtemp(prefix=".pytest-data-", dir=ROOT)
atexit.register(shutil.rmtree, _isolated_data_dir, True)
os.environ["MSGBOARD_DATA_DIR"] = _isolated_data_dir
