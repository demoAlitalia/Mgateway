"""Provider / model deployment category (local vs cloud).

Ported from v3.1.0. Answers "which models never leave this machine" for
cost/latency/compliance views, routing (``local_first`` / ``cloud_first``) and
the ``?category=`` filters.
"""
from __future__ import annotations

import ipaddress
from urllib.parse import urlparse

LOCAL = "local"
CLOUD = "cloud"
UNKNOWN = "unknown"

_PRIVATE_NETS = [
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
]


def is_local_url(api_base: str) -> bool:
    host = (urlparse(api_base).hostname or "").lower()
    if not host:
        return False
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(ip in net for net in _PRIVATE_NETS)


def infer_category(api_base: str) -> str:
    return LOCAL if is_local_url(api_base) else CLOUD


def effective_category(model_row: dict | None, provider_row: dict | None) -> str:
    """model override wins, then provider, then infer from api_base, else unknown."""
    if model_row and model_row.get("category"):
        return model_row["category"]
    if provider_row and provider_row.get("category"):
        return provider_row["category"]
    if provider_row and provider_row.get("api_base"):
        return infer_category(provider_row["api_base"])
    return UNKNOWN
