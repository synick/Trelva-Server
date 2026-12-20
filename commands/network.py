"""
UMR Ultra internet-feed switching (Starlink / Wi-Fi / 4G).

The UMR's own web portal ("UMR Local Portal") keeps its Internet Priority as
an ordered list in the router's "networks" shadow, section ``network_source``:

    [{"source": "LTE", "enable": true},
     {"source": "WAN", "enable": true},       # Ethernet WAN (Starlink here)
     {"source": "WIFIWAN", "enable": false}]

First entry = primary; the rest are failover in order. The portal talks
JSON-RPC over ubus on HTTPS:

    POST /ubus/call/session  {"method": "login", "params": {"username": "ui",
                              "password": ..., "timeout": s}}
                             -> result.ubus_rpc_session
    POST /ubus/call/uimqtt   Authorization: Bearer <session>
        ShadowReadLocal   {"shadow": "networks"}
        ShadowWriteLocal  {"timestamp": "<unix s>", "shadow": "networks",
                           "section": "network_source", "update": [...]}

campvan-dash does exactly what dragging a feed to the top of the portal's
Internet page does, nothing else.

Configuration (environment):
  UMR_IP          router address (the van's gateway)
  UMR_PASSWORD    the UMR Local Portal password (user "ui")
  UMR_MOCK_MODE   auto (default: mock when no password) | true | false
  UMR_VERIFY_TLS  false (default; the UMR uses a self-signed certificate)
  UMR_LABEL_WAN   name shown for the Ethernet WAN (default "Starlink")
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# Our feed ids ↔ the UMR's source names.
FEEDS: dict[str, str] = {"starlink": "WAN", "wifi": "WIFIWAN", "lte": "LTE"}
SOURCES: dict[str, str] = {v: k for k, v in FEEDS.items()}
DEFAULT_ORDER: list[dict[str, Any]] = [  # the portal's own default
    {"source": "LTE", "enable": True},
    {"source": "WAN", "enable": False},
    {"source": "WIFIWAN", "enable": False},
]
SHADOW = "networks"
SECTION = "network_source"


def _labels() -> dict[str, str]:
    return {"starlink": os.getenv("UMR_LABEL_WAN", "Starlink"), "wifi": "Wi-Fi", "lte": "4G"}


class UmrError(RuntimeError):
    """The router couldn't be reached or refused the request.

    ``sent`` is True when the request may have reached the router before the
    connection broke (e.g. it restarted its network while answering).
    """

    def __init__(self, msg: str, sent: bool = False):
        super().__init__(msg)
        self.sent = sent


class Conflict(ValueError):
    """The switch can't be done right now (HTTP 409)."""


class FeedOff(Conflict):
    """The feed is turned off (or not set up) on the router."""


class RouterBusy(Conflict):
    """The router is still applying the last switch."""


def _check_on(sources: list[dict[str, Any]], feed: str) -> None:
    """Refuse to make a feed primary while it is off on the router.

    Turning on a feed that isn't set up (e.g. Wi-Fi WAN with no network
    chosen) and putting it first would cut the van's internet until the
    router fails over, so that stays a job for the UMR portal.
    """
    src = FEEDS[feed]
    if not any(s.get("source") == src and s.get("enable") for s in sources):
        raise FeedOff(f"{_labels()[feed]} is turned off on the router. "
                      "Set it up and turn it on in the UMR portal (Internet) first.")


def reorder_primary(sources: list[dict[str, Any]], feed: str) -> list[dict[str, Any]]:
    """Move ``feed`` to the top of the router's list.

    The feed must already be on (FeedOff otherwise). The other entries keep
    their order and their on/off state, so they stay failover exactly as
    before. Sources campvan-dash doesn't know are kept.
    """
    if feed not in FEEDS:
        raise ValueError(f"Unknown feed {feed!r}. Valid: {sorted(FEEDS)}")
    _check_on(sources, feed)
    items = [dict(s) for s in sources]
    top = next(s for s in items if s.get("source") == FEEDS[feed])
    items.remove(top)
    return [top, *items]


def reorder_full(sources: list[dict[str, Any]], priority: list[str]) -> list[dict[str, Any]]:
    """Put the router's list in the order given by feed ids (on/off kept).

    The first feed must already be on (FeedOff otherwise).
    """
    _validate(priority)
    if priority:
        _check_on(sources, priority[0])
    by_src = {s.get("source"): dict(s) for s in sources}
    wanted = [FEEDS[p] for p in dict.fromkeys(priority)]
    out = [by_src.get(src, {"source": src, "enable": False}) for src in wanted]
    out += [dict(s) for s in sources if s.get("source") not in wanted]
    return out


def _validate(priority: list[str]) -> None:
    unknown = [p for p in priority if p not in FEEDS]
    if unknown:
        raise ValueError(f"Unknown feed(s): {unknown}. Valid: {sorted(FEEDS)}")


# GetDeviceStatus → inet_source.{lan, wifi, lte}, as the portal reads it.
STATUS_KEYS: dict[str, str] = {"starlink": "lan", "wifi": "wifi", "lte": "lte"}


def feed_states(device_status: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Each feed's live state, the way the UMR portal's Internet page shows it.

    state: in_use (portal "Connected"), standby ("Failover Standby"),
    connecting, down ("Unable to Connect"), no_sim, pin, idle (grey dot:
    not connected, e.g. no saved Wi-Fi in range) or unknown (status not read).
    ``online`` = the feed has a working link and would carry traffic now.
    """
    if not isinstance(device_status, dict):
        return {f: {"state": "unknown", "online": None, "text": ""} for f in FEEDS}
    inet = device_status.get("inet_source") or {}
    lte = device_status.get("lte") or {}
    out = {}
    for fid, key in STATUS_KEYS.items():
        raw = inet.get(key)
        if raw == "active":
            st, text = "in_use", "In use"
        elif raw == "connected":
            st, text = "standby", "Standby"
        elif raw in ("searching", "connecting", "sim_activation"):
            st, text = "connecting", "Connecting…"
        elif fid == "lte" and lte.get("pin_blocked"):
            st, text = "pin", "SIM blocked (PUK)"
        elif fid == "lte" and lte.get("pin_lock") and lte.get("pin_verified") is False:
            st, text = "pin", "SIM PIN needed"
        elif fid == "lte" and lte.get("sim_present") is False:
            st, text = "no_sim", "No SIM"
        elif raw == "disconnected":
            st, text = "down", "No connection"
        else:
            st, text = "idle", "Not connected"
        out[fid] = {"state": st, "online": st in ("in_use", "standby"), "text": text}
    return out


def describe(sources: list[dict[str, Any]], mock: bool,
             device_status: dict[str, Any] | None = None) -> dict[str, Any]:
    """The API's view of the router's list, with each feed's live state."""
    labels = _labels()
    states = feed_states(device_status)
    feeds = []
    for rank, s in enumerate(x for x in sources if x.get("source") in SOURCES):
        fid = SOURCES[s["source"]]
        feeds.append({"id": fid, "label": labels[fid], "source": s["source"],
                      "enabled": bool(s.get("enable")), "rank": rank, **states[fid]})
    for fid, src in FEEDS.items():  # any the router didn't list
        if not any(f["id"] == fid for f in feeds):
            feeds.append({"id": fid, "label": labels[fid], "source": src,
                          "enabled": False, "rank": len(feeds), **states[fid]})
    primary = next((f["id"] for f in feeds if f["enabled"]), None)
    in_use = next((f["id"] for f in feeds if f["state"] == "in_use"), None)
    return {"ok": True, "mock": mock, "primary": primary, "in_use": in_use,
            "status_read": device_status is not None,
            "priority": [f["id"] for f in feeds], "feeds": feeds}


class UmrClient:
    """A small client for the UMR Local Portal's ubus JSON-RPC."""

    def __init__(self, host: str, password: str, verify_tls: bool = False,
                 timeout: float = 8.0, transport: httpx.AsyncBaseTransport | None = None):
        self.base = host if host.startswith("http") else f"https://{host}"
        self.password = password
        self._http = httpx.AsyncClient(base_url=self.base, verify=verify_tls,
                                       timeout=timeout, transport=transport)
        self._token: str | None = None
        self._lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _rpc(self, path: str, method: str, params: dict, token: str | None) -> Any:
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        body = {"jsonrpc": "2.0", "method": method, "params": params}
        try:
            r = await self._http.post(path, json=body, headers=headers)
        except httpx.HTTPError as exc:
            sent = not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))
            raise UmrError(f"Can't reach the router at {self.base}: {exc.__class__.__name__}",
                           sent=sent) from exc
        if r.status_code in (401, 403):
            raise _AccessDenied()
        if r.status_code != 200:
            raise UmrError(f"Router answered HTTP {r.status_code}")
        try:
            data = r.json()
        except ValueError as exc:
            raise UmrError("Router sent a reply that isn't JSON") from exc
        err = data.get("error")
        if err:
            msg = str(err.get("message", err)) if isinstance(err, dict) else str(err)
            if "access denied" in msg.lower():
                raise _AccessDenied()
            raise UmrError(f"Router refused {method}: {msg}")
        return data.get("result")

    async def _login(self) -> str:
        if not self.password:
            raise UmrError("UMR_PASSWORD is not set")
        try:
            res = await self._rpc("/ubus/call/session", "login",
                                  {"username": "ui", "password": self.password, "timeout": 3600},
                                  None)
        except _AccessDenied:
            raise UmrError("The router rejected the password (UMR_PASSWORD)") from None
        token = (res or {}).get("ubus_rpc_session") if isinstance(res, dict) else None
        if not token:
            raise UmrError("The router rejected the password (UMR_PASSWORD)")
        return token

    async def call(self, method: str, params: dict | None = None) -> Any:
        """Call a uimqtt method, logging in (again) when needed."""
        for attempt in (1, 2):
            if not self._token:
                self._token = await self._login()
            try:
                return await self._rpc("/ubus/call/uimqtt", method, params or {}, self._token)
            except _AccessDenied:
                self._token = None  # session expired: log in once more
                if attempt == 2:
                    raise UmrError("The router refused the session") from None
        raise AssertionError("unreachable")

    async def read_sources(self) -> list[dict[str, Any]]:
        res = await self.call("ShadowReadLocal", {"shadow": SHADOW})
        # The shadow comes wrapped: {"data": {"network_source": [...], ...}}.
        data = res.get("data") if isinstance(res, dict) else None
        if not isinstance(data, dict):
            raise UmrError("The router's reply has no network settings")
        src = data.get(SECTION)
        # Never saved yet: the portal then shows (and saves) its default order.
        return [dict(s) for s in src] if isinstance(src, list) else [dict(s) for s in DEFAULT_ORDER]

    async def device_status(self) -> dict[str, Any]:
        res = await self.call("GetDeviceStatus")
        if not isinstance(res, dict):
            raise UmrError("The router's status reply is empty")
        return res

    async def write_sources(self, sources: list[dict[str, Any]]) -> None:
        await self.call("ShadowWriteLocal", {"timestamp": str(int(time.time())), "shadow": SHADOW,
                                             "section": SECTION, "update": sources})


# ── module-level service used by main.py ────────────────────────────────────

def _mock_setting() -> bool:
    v = os.getenv("UMR_MOCK_MODE", "auto").strip().lower()
    if v in ("true", "1", "yes"):
        return True
    if v in ("false", "0", "no"):
        return False
    return not os.getenv("UMR_PASSWORD")


MOCK_MODE: bool = _mock_setting()
_client: UmrClient | None = None
_write_lock = asyncio.Lock()
_mock_sources: list[dict[str, Any]] = [
    {"source": "WAN", "enable": True},
    {"source": "LTE", "enable": True},
    {"source": "WIFIWAN", "enable": True},
]


def _get_client() -> UmrClient:
    global _client
    if _client is None:
        _client = UmrClient(os.getenv("UMR_IP", "192.168.1.1"), os.getenv("UMR_PASSWORD", ""),
                            verify_tls=os.getenv("UMR_VERIFY_TLS", "false").lower() == "true")
    return _client


async def close() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


def _mock_status(sources: list[dict[str, Any]]) -> dict[str, Any]:
    """Like the van today: Starlink and 4G have a link, no Wi-Fi in range."""
    link = {"WAN": "lan", "LTE": "lte"}
    inet, used = {"wifi": "disconnected"}, False
    for s in sources:
        key = link.get(s.get("source"))
        if key and s.get("enable"):
            inet[key] = "connected" if used else "active"
            used = True
    return {"inet_source": inet, "lte": {"sim_present": True}}


async def _read(c: UmrClient) -> dict[str, Any]:
    sources = await c.read_sources()
    try:
        status = await c.device_status()
    except UmrError as exc:  # the order still matters more than the dots
        logger.warning("UMR device status: %s", exc)
        status = None
    return describe(sources, mock=False, device_status=status)


# Applying a new order restarts the UMR's network: Wi-Fi clients (and often
# this dashboard) lose it for up to a minute. Like the portal, wait a moment, then
# keep checking until the router answers again.
APPLY_MIN_S = 5.0        # don't ask before this (the portal waits 5 s too)
APPLY_QUIET_S = 75.0     # router answered throughout: call it done after this
APPLY_TIMEOUT_S = 180.0  # still unreachable after this: report an error
_applying: dict[str, Any] | None = None  # {"since", "expect", "dropped"}


def _applying_view(expect: list[dict[str, Any]], mock: bool) -> dict[str, Any]:
    out = describe(expect, mock=mock)
    out.update(applying=True, reachable=False,
               applying_for=round(time.monotonic() - _applying["since"], 1) if _applying else 0)
    return out


_watcher: asyncio.Task | None = None
WATCH_EVERY_S = 2.0


def _start_applying(expect: list[dict[str, Any]]) -> None:
    """Mark a switch in progress and watch the router until it's back.

    The screens that asked for the switch are usually offline during the
    restart, so the server checks the router itself rather than waiting to
    be asked; that's how it sees the router drop out and come back.
    """
    global _applying, _watcher
    _applying = {"since": time.monotonic(), "expect": expect, "dropped": False}
    if _watcher is None or _watcher.done():
        _watcher = asyncio.get_running_loop().create_task(_watch_apply())


async def _watch_apply() -> None:
    while _applying is not None:
        await asyncio.sleep(WATCH_EVERY_S)
        try:
            await get_wan_status()  # updates _applying (drop seen, back, or timed out)
        except Exception:  # never let the watcher die with the state stuck
            logger.exception("watching the UMR after a switch")


async def _read_with_apply_state(read) -> dict[str, Any]:
    """Read the router, allowing for the restart that follows a switch."""
    global _applying
    st = _applying
    mock = MOCK_MODE
    if st:
        age = time.monotonic() - st["since"]
        if age < APPLY_MIN_S:
            return _applying_view(st["expect"], mock)
    try:
        out = await read()
    except UmrError as exc:
        if st and time.monotonic() - st["since"] < APPLY_TIMEOUT_S:
            st["dropped"] = True
            return _applying_view(st["expect"], mock)
        if st:
            _applying = None
            exc = UmrError("The router hasn't come back since the switch "
                           f"({int(APPLY_TIMEOUT_S)} s). Check it in the UMR portal.")
        logger.warning("UMR status: %s", exc)
        out = describe([], mock=mock)
        out.update(ok=False, error=str(exc), primary=None)
        return out
    if st:
        if st["dropped"] or time.monotonic() - st["since"] >= APPLY_QUIET_S:
            _applying = None
            out["applied"] = True
        else:
            out.update(applying=True, reachable=True,
                       applying_for=round(time.monotonic() - st["since"], 1))
    return out


# Mock: pretend the router drops off for a while after a switch.
MOCK_DROP_S = (2.0, float(os.getenv("UMR_MOCK_DROP_S", "8")))


async def _mock_read() -> dict[str, Any]:
    if _applying:
        age = time.monotonic() - _applying["since"]
        if MOCK_DROP_S[0] <= age < MOCK_DROP_S[1]:
            raise UmrError("Can't reach the router (mock restart)")
    return describe(_mock_sources, mock=True, device_status=_mock_status(_mock_sources))


async def get_wan_status() -> dict[str, Any]:
    if MOCK_MODE:
        return await _read_with_apply_state(_mock_read)
    return await _read_with_apply_state(lambda: _read(_get_client()))


async def _apply(change) -> dict[str, Any]:
    global _mock_sources
    async with _write_lock:
        if _applying:
            raise RouterBusy("The router is still applying the last switch. Try again in a moment.")
        if MOCK_MODE:
            _mock_sources = change(_mock_sources)
            logger.info("[MOCK] UMR internet priority → %s", _mock_sources)
            _start_applying(_mock_sources)
            return _applying_view(_mock_sources, mock=True)
        c = _get_client()
        new = change(await c.read_sources())
        try:
            await c.write_sources(new)
        except UmrError as exc:
            if not exc.sent:
                raise
            # The router went away mid-reply: it's most likely restarting
            # with the new order. Treat it like a normal switch.
            logger.warning("UMR dropped the connection while saving: %s", exc)
        logger.info("UMR internet priority → %s (router restarts its network)",
                    [s["source"] for s in new])
        _start_applying(new)
        return _applying_view(new, mock=False)


async def set_primary(feed: str) -> dict[str, Any]:
    """Make ``feed`` the primary internet feed; the others stay as failover.

    Returns at once with ``applying: True``: the router restarts its network
    (~30 s) to apply the new order; get_wan_status follows it until it's back.
    Raises ValueError for an unknown feed, FeedOff if the feed is off on the
    router, RouterBusy during the last switch, UmrError if the router fails.
    """
    if feed not in FEEDS:
        raise ValueError(f"Unknown feed {feed!r}. Valid: {sorted(FEEDS)}")
    return await _apply(lambda s: reorder_primary(s, feed))


async def set_wan_priority(priority: list[str]) -> dict[str, Any]:
    """Set the whole order by feed ids, e.g. ["lte", "starlink", "wifi"]."""
    _validate(priority)  # before touching the router
    return await _apply(lambda s: reorder_full(s, priority))


class _AccessDenied(Exception):
    pass
