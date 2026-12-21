"""Keep web pages on the internet away from the Controller's local API.

The API has no login: it's for the van's own network. Two things stop a web
page the owner happens to open on that network from using it:

- Host check (DNS rebinding). A page on evil.example can make its own name
  point at the van's address, and its script then talks to the van as if it
  were evil.example. The Host header still says evil.example, so we answer
  only requests addressed to a local name: an IP address, a one-word name
  (localhost, a PC's name), or a .local / .lan / .home.arpa / .localhost name.
  TRUSTED_HOSTS adds others (comma-separated; ".example" for a whole domain).

- Origin check (cross-site requests). Browsers say which page sent a request.
  Changes (anything but GET/HEAD/OPTIONS) and the live WebSocket are refused
  when they come from a page that isn't on a local name. The app, devices
  and scripts send no Origin and aren't affected.
"""

from __future__ import annotations

import ipaddress
import json
import os
from urllib.parse import urlsplit

LOCAL_SUFFIXES = (".local", ".lan", ".home.arpa", ".localhost")
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _trusted_from_env() -> tuple[str, ...]:
    return tuple(h.strip().lower() for h in os.getenv("TRUSTED_HOSTS", "").split(",") if h.strip())


def host_name(value: str) -> str:
    """The name in a Host header or URL authority, without port or brackets."""
    value = value.strip().lower()
    if value.startswith("["):                       # [::1]:8080
        return value[1:value.find("]")] if "]" in value else value[1:]
    if value.count(":") == 1:                       # name:port (a bare IPv6 address has several)
        value = value.split(":", 1)[0]
    return value.rstrip(".")


def is_local_name(name: str, trusted: tuple[str, ...] = ()) -> bool:
    if not name:
        return False
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    if "." not in name or name.endswith(LOCAL_SUFFIXES):
        return True
    return any(name == t or (t.startswith(".") and name.endswith(t)) for t in trusted)


class LocalGuard:
    """ASGI middleware: refuse foreign Host names, and changes or the WebSocket
    from foreign web pages."""

    def __init__(self, app, trusted: tuple[str, ...] | None = None):
        self.app = app
        self.trusted = _trusted_from_env() if trusted is None else trusted

    async def __call__(self, scope, receive, send):
        kind = scope["type"]
        if kind not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", ())}
        host = headers.get("host")
        if host is not None and not is_local_name(host_name(host), self.trusted):
            return await self._refuse(kind, send, "this Controller answers only on its local address")
        origin = headers.get("origin")
        changes = kind == "websocket" or scope.get("method", "GET").upper() not in SAFE_METHODS
        if changes and origin is not None:
            parts = urlsplit(origin)
            if origin == "null" or not is_local_name(host_name(parts.netloc), self.trusted):
                return await self._refuse(kind, send, "requests from other web sites are refused")
        return await self.app(scope, receive, send)

    @staticmethod
    async def _refuse(kind, send, why: str):
        if kind == "websocket":                     # closing before accepting answers 403
            return await send({"type": "websocket.close", "code": 1008})
        body = json.dumps({"detail": why}).encode()
        await send({"type": "http.response.start", "status": 403,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})
