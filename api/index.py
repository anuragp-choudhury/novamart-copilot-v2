"""Vercel Serverless ASGI entrypoint for NovaMart Analytics Co-Pilot v2."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.server import app  # noqa: E402,F401
