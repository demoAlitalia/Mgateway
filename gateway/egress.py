"""Outbound URL policy for admin-configured endpoints (SSRF guard).

The admin console can point a provider (or the Laya sidecar) at an arbitrary
URL, and ``check`` / ``usage probe`` will happily issue a request there - with
the provider's real credential attached. A compromised or phished admin could
therefore use the gateway to reach internal services or metadata endpoints.

This module applies a conservative syntactic policy:

* only http/https
* cloud metadata addresses are always refused
* loopback / RFC1918 / link-local targets are refused unless
  ``GATEWAY_ALLOW_PRIVATE_UPSTREAMS`` is enabled (the default on a local
  machine where upstreams legitimately live on 127.0.0.1)

Limitation: hostnames are not resolved here, so DNS-rebinding style attacks are
not covered - put the gateway behind an egress proxy if that matters.
"""
from __future__ import annotations

import ipaddress
from urllib.parse import urlparse

from .config import get_settings

METADATA_HOSTS = {
    "169.254.169.254",        # AWS/GCP/Azure IMDS
    "fd00:ec2::254",          # AWS IMDSv2 IPv6
    "metadata.google.internal",
    "metadata",
}

_PRIVATE_NETS = [
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),   # CGNAT
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
]


def _is_private(host: str) -> bool:
    if host in ("localhost", "localhost.localdomain"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(ip in net for net in _PRIVATE_NETS)


def validate_outbound_url(url: str, *, allow_private: bool | None = None) -> str | None:
    """Return an error message when the URL is not allowed, else None."""
    if not url:
        return "url is required"
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return "only http/https URLs are allowed"
    host = (parsed.hostname or "").lower()
    if not host:
        return "url has no host"
    if host in METADATA_HOSTS:
        return f"refusing cloud metadata endpoint: {host}"
    if allow_private is None:
        allow_private = bool(get_settings().allow_private_upstreams)
    if not allow_private and _is_private(host):
        return f"refusing private/loopback host: {host}"
    return None
