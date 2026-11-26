"""Unified gateway package (v2 - CCR-inspired rebuild)."""
from .config import get_settings
from .db import init_db, get_db

__all__ = ["get_settings", "init_db", "get_db"]
