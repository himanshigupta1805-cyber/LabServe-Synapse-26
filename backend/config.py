"""Application settings and paths."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parents[1]
load_dotenv(ROOT_DIR / ".env")

DATA_DIR = Path(os.getenv("LABSERVE_DATA_DIR", ROOT_DIR / "data")).expanduser().resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
DATABASE_PATH = DATA_DIR / "lab_state.sqlite3"
CHECKPOINT_PATH = DATA_DIR / "checkpoints.sqlite"
API_HOST = os.getenv("LABSERVE_API_HOST", "127.0.0.1")
API_PORT = int(os.getenv("LABSERVE_API_PORT", "8000"))
API_SHARED_KEY = os.getenv("LABSERVE_API_KEY", "")
MODEL_NAME = os.getenv("GEMINI_MODEL", "gemini-3.8-flash")
GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY", "")
MAX_REPLANS = int(os.getenv("LABSERVE_MAX_REPLANS", "4"))
