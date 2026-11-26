"""Laya - a local System-1 structured decision service.

The service is a drop-in sidecar for the YanMen gateway: it exposes
``/v1/guard`` and ``/v1/judge`` on port 9100 by default and is deliberately
stateless (no database, no conversation history).
"""
from __future__ import annotations

__version__ = "0.1.0"

__all__ = ["__version__"]
