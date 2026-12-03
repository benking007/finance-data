"""Host and HTTPS checks for the public website and data API."""

import ipaddress
import re
from urllib.parse import urlsplit


_AUTHORITY = re.compile(r"(?:[A-Za-z0-9.-]+|\[[A-Fa-f0-9:.]+\])(?::[0-9]{1,5})?")
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}


def _normalize_authority(authority, scheme):
    if not _AUTHORITY.fullmatch(authority):
        raise ValueError("主机名无效")
    parsed = urlsplit(f"{scheme}://{authority}")
    host, port = parsed.hostname, parsed.port
    if not host or port == 0:
        raise ValueError("主机名无效")
    if ":" in host:
        host = f"[{host}]"
    return host if port in (None, 443 if scheme == "https" else 80) else f"{host}:{port}"


def public_authority(origin, preview=False):
    try:
        value = urlsplit(origin)
        if (not value.hostname or value.username is not None or value.path not in ("", "/")
                or value.query or value.fragment):
            raise ValueError
        if value.scheme != "https" and not (preview and value.scheme == "http" and value.hostname in _LOOPBACK):
            raise ValueError
        return _normalize_authority(value.netloc, value.scheme)
    except (ValueError, TypeError):
        raise ValueError("请配置 HTTPS 源地址，HTTP 只用于显式启用的环回预览") from None


def matches_public_origin(request, origin, authority):
    scheme = urlsplit(origin).scheme
    hosts = request.headers.getlist("host")
    if request.scope["scheme"] != scheme or len(hosts) != 1:
        return False
    try:
        if _normalize_authority(hosts[0], scheme) != authority:
            return False
        return scheme == "https" or bool(request.client and ipaddress.ip_address(request.client.host).is_loopback)
    except ValueError:
        return False
