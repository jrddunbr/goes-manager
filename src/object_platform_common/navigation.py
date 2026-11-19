"""Links between the platform's HTTP services on the same host."""

from urllib.parse import urlsplit, urlunsplit

from flask import request


def platform_url(port: int, path: str = "/") -> str:
    origin = urlsplit(request.host_url)
    host = origin.hostname or "localhost"
    if ":" in host:
        host = f"[{host}]"
    return urlunsplit((origin.scheme, f"{host}:{port}", path, "", ""))
