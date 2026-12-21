"""
pico-dash: a web replica of the Simarine Pico display, fed over Wi-Fi.

Endpoints:
  GET  /                          dashboard (single page)
  GET  /api/health                liveness + Pico online flag (the app's scan target)
  GET  /api/stats                 full snapshot: devices, readings, alarms
  GET  /api/devices               device list learned from the Pico
  GET  /api/metrics               every numeric reading, flattened
  GET  /api/history?key=&hours=   averaged history for one metric
  GET  /api/alarms                alarm rules + active and snoozed alarms
  PUT  /api/alarms                replace alarm rules
  POST /api/alarms/{id}/snooze    ?minutes=5|30
  POST /api/alarms/{id}/dismiss
  GET  /api/network/status        UMR internet feeds and their priority
  POST /api/network/primary       make one feed primary (others stay failover)
  POST /api/network/priority      set the whole feed order
  GET  /api/setup                 first-run setup state + Picos heard
  POST /api/setup/test            {ip}: read a Pico's device list, change nothing
  POST /api/setup/pico            {ip}: use this Pico ("" = first one heard)
  POST /api/setup/check           {screen, ok}: a screen matched the Pico (or not)
  POST /api/setup/reread          re-read the device list (after renaming on the Pico)
  POST /api/pico/reconnect        retry the Pico now and say how it went
  POST /api/bms                   a Bluetooth bridge's battery reading (local only)
  GET  /api/diagnostics/dropouts  Pico Wi-Fi dropout log (see backend/dropouts.py)
  GET  /api/cloud                 cloud uplink: paired?, connected?, queued readings
  POST /api/cloud/pair            {code, name}: pair with the cloud (a one-time claim code)
  POST /api/cloud/forget          drop this van's cloud credentials
  POST /api/setup/complete | /restart
  WS   /ws                        pushes the snapshot every WS_PUSH_INTERVAL
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

load_dotenv()

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from backend.alarms import AlarmEngine
from backend.discovery import Advertiser
from backend.dropouts import DropoutMonitor
from backend.bms import BmsStore, slug
from backend.history import History
from backend.localguard import LocalGuard
from backend.metrics import cloud_values, flatten, manifest
from backend.settings import CHECK_SCREENS, Settings, valid_pico_ip
from backend.simarine import PicoClient
from backend.uplink import PairError, Uplink, alarms_state, network_state
from commands import network
from commands.network import Conflict, UmrError, get_wan_status, set_primary, set_wan_priority
from backend.simarine.protocol import ProtocolError

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s")
log = logging.getLogger("pico-dash")

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("DATA_DIR", BASE_DIR / "data"))
WS_PUSH_INTERVAL = float(os.getenv("WS_PUSH_INTERVAL", "1.0"))
APP_VERSION = os.getenv("APP_VERSION", "dev")
# Compatibility with the Trelva app, which compares these with its own and
# warns when they don't fit. Raise API_LEVEL when the server adds or changes
# something the app uses; raise APP_MIN when it stops serving something an
# older app needs (that app then asks to be updated).
API_LEVEL = 1
APP_MIN = 1
PORT = int(os.getenv("PORT", "8080"))
# Announce the server over Bonjour so apps on the network find it on their own.
MDNS_ADVERTISE = os.getenv("MDNS_ADVERTISE", "true").lower() not in ("0", "false", "no")

pico = PicoClient(
    ip=os.getenv("PICO_IP", ""),
    udp_port=int(os.getenv("PICO_UDP_PORT", "43210")),
    tcp_port=int(os.getenv("PICO_TCP_PORT", "5001")),
    replay_file=os.getenv("PICO_REPLAY_FILE") or None,
)
history = History(DATA_DIR / "history.db",
                  interval_s=float(os.getenv("HISTORY_INTERVAL_S", "60")),
                  keep_days=float(os.getenv("HISTORY_DAYS", "30")))
alarms = AlarmEngine(DATA_DIR / "alarms.json")
advertiser = Advertiser(PORT, APP_VERSION)
settings = Settings(DATA_DIR / "settings.json")
ENV_PICO_IP = os.getenv("PICO_IP", "")
bms = BmsStore(rated_ah=float(os.getenv("BMS_RATED_AH")) if os.getenv("BMS_RATED_AH") else None)
# Who may push battery readings: the bridge runs on the same machine.
dropouts = DropoutMonitor(DATA_DIR / "dropouts.jsonl")
# How often to ask the UMR which internet feed is in use (0 = never).
DIAG_WAN_POLL_S = float(os.getenv("DIAG_WAN_POLL_S", "30"))
BMS_PUSH_FROM = {h.strip() for h in os.getenv("BMS_PUSH_FROM", "127.0.0.1,::1").split(",") if h.strip()}


# Optional cloud uplink (remote access): off until paired with a claim code.
CLOUD_URL = os.getenv("CLOUD_URL", "")


def _cloud_metrics() -> dict[str, float]:
    """What goes to the cloud: every reading the app shows, from the latest tick."""
    return cloud_values(_latest) if _latest else {}


def _cloud_manifest() -> list[dict[str, Any]]:
    """The van's devices and their values, for the cloud's sensor manifest."""
    return manifest(_latest) if _latest else []


_cloud_state: dict[str, Any] | None = None
CLOUD_STATE_POLL_S = 60


def _cloud_state_now() -> dict[str, Any] | None:
    from dataclasses import asdict
    state = dict(_cloud_state or {})
    state["controller"] = {"version": APP_VERSION, "api": API_LEVEL, "app_min": APP_MIN}
    state["alarms"] = alarms_state([asdict(r) for r in alarms.rules], _payload().get("alarms", []),
                                   _payload().get("snoozed_alarms", []))
    return state


async def _cloud_state_loop() -> None:
    """While paired, read which internet feed is in use, for the cloud (read only)."""
    global _cloud_state
    while True:
        if uplink.device:
            try:
                _cloud_state = {"network": network_state(await get_wan_status())}
            except Exception as exc:
                _cloud_state = {"network": {"ok": False, "in_use": None, "label": None, "primary": None}}
                log.debug("cloud state: %s", exc)
        await asyncio.sleep(CLOUD_STATE_POLL_S)


def _cloud_alarm(rule_id: str, action: str, minutes: float) -> None:
    """Snooze or dismiss from the app, through the Cloud Hub (same as the local API)."""
    if action == "snooze":
        alarms.snooze(rule_id, minutes)
    else:
        alarms.dismiss(rule_id)


uplink = Uplink(DATA_DIR, _cloud_metrics, cloud_url=CLOUD_URL, manifest=_cloud_manifest,
                state=_cloud_state_now, on_alarm=_cloud_alarm)

_latest: dict[str, Any] = {}
_ws_clients: set[WebSocket] = set()


def _payload() -> dict[str, Any]:
    return _latest or {"online": False}


async def _tick_loop() -> None:
    """Once a second: decode, evaluate alarms, record history."""
    global _latest
    while True:
        try:
            snap = pico.snapshot()
            snap["bms"] = bms.snapshot()
            metrics = flatten(snap)
            if pico.devices:
                alarms.ensure_defaults(snap)
            alarms.evaluate(metrics)
            if snap["online"]:
                history.add(metrics)
            else:   # the battery's own readings don't depend on the Pico
                history.add({k: v for k, v in metrics.items() if k.startswith("bms.")})
            await history.maybe_flush()
            snap["alarms"] = alarms.active(metrics)
            snap["snoozed_alarms"] = alarms.snoozed(metrics)
            if not pico.replay_file:
                now = time.time()
                dropouts.observe(now, snap, metrics)
                dropouts.pico_info(now, pico.discovered_at, _pico_info())
            snap["version"] = APP_VERSION
            snap["api"] = API_LEVEL
            snap["app_min"] = APP_MIN
            _latest = snap
        except Exception:  # keep the loop alive whatever one tick does
            log.exception("tick failed")
        await asyncio.sleep(1.0)


def _pico_info() -> dict[str, Any]:
    """What the device list says about the Pico itself (no serial or addresses)."""
    internal = next((d for d in pico.devices if d.kind == "pico_internal"), None)
    return {"devices": len([d for d in pico.devices if d.kind != "null"]),
            "slots": pico.slots_used,
            "modules": sorted({d.attrs["module_model"] for d in pico.devices if d.attrs.get("module_model")}),
            "pico_internal_props": internal.info_props if internal else None}


async def _wan_poll_loop() -> None:
    """Ask the UMR which feed is in use, for the dropout log."""
    while True:
        try:
            status = await get_wan_status()
        except Exception as exc:  # a poll that fails is itself worth logging
            status = {"ok": False, "error": str(exc)}
        dropouts.wan_status(time.time(), status)
        await asyncio.sleep(DIAG_WAN_POLL_S)


async def _broadcast_loop() -> None:
    while True:
        await asyncio.sleep(WS_PUSH_INTERVAL)
        if not _ws_clients:
            continue
        payload = _payload()
        dead = set()
        for ws in list(_ws_clients):
            try:
                await ws.send_json(payload)
            except Exception:
                dead.add(ws)
        _ws_clients.difference_update(dead)


@asynccontextmanager
async def lifespan(app: FastAPI):
    alarms.load()
    settings.load()
    if settings.pico_ip and not pico.replay_file:
        pico.set_ip(settings.pico_ip)       # chosen in setup: wins over PICO_IP
    await pico.start()
    if MDNS_ADVERTISE:
        await advertiser.start()
    tasks = [asyncio.create_task(_tick_loop()), asyncio.create_task(_broadcast_loop()),
             asyncio.create_task(uplink.run()), asyncio.create_task(_cloud_state_loop())]
    if not pico.replay_file:
        dropouts.started()
        if DIAG_WAN_POLL_S > 0:
            tasks.append(asyncio.create_task(_wan_poll_loop()))
    log.info("pico-dash started (data in %s)", DATA_DIR)
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()
        await advertiser.stop()
        await pico.stop()
        await network.close()


app = FastAPI(title="pico-dash", lifespan=lifespan)
app.add_middleware(LocalGuard)     # no web page on the internet can use the local API


@app.get("/", include_in_schema=False)
async def index():
    # no-cache: a kiosk browser must pick up a new dashboard after an update.
    return FileResponse(BASE_DIR / "frontend" / "templates" / "dashboard.html",
                        headers={"Cache-Control": "no-cache"})


@app.get("/api/health")
async def api_health():
    # "service" lets apps recognise this server when they scan.
    return {"ok": True, "service": "trelva-server", "online": pico.online, "mode": "replay" if pico.replay_file else "live",
            "version": APP_VERSION, "api": API_LEVEL, "app_min": APP_MIN}


@app.get("/api/stats")
async def api_stats():
    return _payload()


@app.get("/api/devices")
async def api_devices():
    return [d.public() for d in pico.devices if d.kind not in ("null", "system")]


@app.get("/api/metrics")
async def api_metrics():
    return flatten({**pico.snapshot(), "bms": bms.snapshot()})


def _bucket(pts: list[tuple[float, float]], hours: float, points: int) -> list[list[float]]:
    """Average points into at most `points` time buckets."""
    size = max(hours * 3600 / points, 1)
    buckets: dict[int, list[float]] = {}
    for t, v in pts:
        buckets.setdefault(int(t // size), []).append(v)
    return [[int(b * size), round(sum(vs) / len(vs), 3)] for b, vs in sorted(buckets.items())]


@app.get("/api/history")
async def api_history(key: str, hours: float = Query(24, gt=0, le=24 * 30),
                      points: int = Query(300, ge=10, le=2000)):
    # Barometric pressure: the Pico keeps 72 h itself, so use that when heard.
    if key.startswith("barometer.") and key.endswith(".pressure_mbar"):
        pico_pts = pico.barograph_points(hours)
        if pico_pts:
            return {"key": key, "hours": hours, "source": "pico",
                    "points": _bucket(pico_pts, hours, points)}
    return {"key": key, "hours": hours, "source": "local",
            "points": await history.query(key, hours, points)}


@app.get("/api/alarms")
async def api_alarms():
    from dataclasses import asdict
    return {"rules": [asdict(r) for r in alarms.rules], "active": _payload().get("alarms", []),
            "snoozed": _payload().get("snoozed_alarms", [])}


class AlarmRules(BaseModel):
    rules: list[Any] = Field(max_length=200)     # each checked by alarms.parse_rule


@app.put("/api/alarms")
async def api_put_alarms(body: AlarmRules):
    try:
        alarms.replace_rules(body.rules)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "count": len(alarms.rules)}


@app.post("/api/alarms/{rule_id}/snooze")
async def api_snooze(rule_id: str, minutes: float = Query(5, gt=0, le=24 * 60)):
    alarms.snooze(rule_id, minutes)
    return {"ok": True}


@app.post("/api/alarms/{rule_id}/dismiss")
async def api_dismiss(rule_id: str):
    alarms.dismiss(rule_id)
    return {"ok": True}


# ── first-run setup ─────────────────────────────────────────────────────────

def _ip_source() -> str:
    if pico.replay_file:
        return "replay"
    if settings.pico_ip:
        return "setup"
    return "env" if ENV_PICO_IP else "auto"


@app.get("/api/setup")
async def api_setup():
    return {
        "complete": settings.setup_complete,
        "completed_at": settings.completed_at,
        "mode": "replay" if pico.replay_file else "live",
        "pico_ip": pico.ip or None,
        "ip_source": _ip_source(),
        "online": pico.online,
        "devices_read": bool(pico.devices),
        "error": pico.last_error or None,
        "heard": pico.heard_picos(),
        "screens": list(CHECK_SCREENS),
        "checks": settings.checks,
    }


class PicoAddress(BaseModel):
    ip: str


def _probe_hint(exc: Exception, heard: bool = False) -> str:
    text = str(exc).lower()
    if heard and ("no route" in text or "unreachable" in text or "not permitted" in text):
        # Its broadcasts arrive, yet connecting to it is refused locally: on a
        # Mac that is the Local Network privacy setting, not the network.
        return ("This computer can hear your Pico but isn't allowed to talk to it. On a Mac, open "
                "System Settings, Privacy & Security, Local Network, and switch on the app that "
                "runs this dashboard (for example Terminal or Docker). Then press Check again.")
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or "timed out" in text:
        return ("Nothing answered. Check the numbers against the TCP IP line on the Pico's Wi-Fi "
                "screen, and that the Pico's Wi-Fi is turned on.")
    if "refused" in text:
        return ("Something answered, but it wasn't a Pico, or the Pico is busy talking to the "
                "Simarine app. Close the app on your phone or tablet and press Check again.")
    if "no route" in text or "unreachable" in text:
        return ("That address can't be reached from here. The device running this dashboard "
                "needs to be on the same Wi-Fi as the Pico.")
    return "The Pico didn't answer properly. Wait a few seconds and press Check again."


@app.post("/api/setup/test")
async def api_setup_test(body: PicoAddress):
    if pico.replay_file:
        raise HTTPException(status_code=409, detail="Replay mode: there is no Pico to test")
    try:
        ip = valid_pico_ip(body.ip)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    try:
        devices = await pico.probe(ip)
    except (OSError, asyncio.TimeoutError, ProtocolError) as exc:
        heard = any(h["ip"] == ip for h in pico.heard_picos())
        return {"ok": False, "ip": ip, "error": str(exc) or type(exc).__name__, "hint": _probe_hint(exc, heard)}
    order = ["battery", "tank", "current", "temperature", "barometer", "voltage", "resistive", "inclinometer"]
    shown = sorted((d for d in devices if d.kind in order), key=lambda d: (order.index(d.kind), d.id))
    return {"ok": True, "ip": ip, "count": len(shown),
            "devices": [{"name": d.name.strip(), "kind": d.kind} for d in shown]}


@app.post("/api/setup/pico")
async def api_setup_pico(body: PicoAddress):
    if pico.replay_file:
        raise HTTPException(status_code=409, detail="Replay mode: there is no Pico address to set")
    try:
        ip = valid_pico_ip(body.ip) if body.ip.strip() else ""
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    settings.pico_ip = ip
    settings.save()
    pico.set_ip(ip or ENV_PICO_IP)
    return {"ok": True, "pico_ip": pico.ip or None, "ip_source": _ip_source()}


class ScreenCheck(BaseModel):
    screen: str
    ok: bool


@app.get("/api/network/status")
async def api_network_status():
    return await get_wan_status()


class PriorityRequest(BaseModel):
    priority: list[str]


class PrimaryRequest(BaseModel):
    feed: str


@app.post("/api/network/primary")
async def api_set_primary(body: PrimaryRequest):
    try:
        return await set_primary(body.feed)
    except Conflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except UmrError as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@app.post("/api/network/priority")
async def api_set_priority(body: PriorityRequest):
    try:
        return await set_wan_priority(body.priority)
    except Conflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except UmrError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
@app.post("/api/setup/check")
async def api_setup_check(body: ScreenCheck):
    try:
        settings.record_check(body.screen, body.ok)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "checks": settings.checks}


@app.post("/api/setup/reread")
async def api_setup_reread():
    if not pico.replay_file:
        pico.set_ip(pico.configured_ip)     # same address: just re-read the devices
    return {"ok": True}


@app.post("/api/pico/reconnect")
async def api_pico_reconnect():
    if pico.replay_file:
        return {"ok": True, "message": "Replay mode: there is no Pico to reconnect to."}
    r = await pico.reconnect()
    if r["ok"]:
        return {"ok": True, "message": f"Connected to the Pico at {r['ip']}: {r['devices']} devices read."}
    if r["ip"] is None:
        return {"ok": False, "message": "No Pico heard on this network. Check that it's switched on "
                                        "and its Wi-Fi is on, and that this device is on the same Wi-Fi."}
    heard = any(h["ip"] == r["ip"] for h in pico.heard_picos())
    exc = r.get("exception") or OSError(r["error"])
    return {"ok": False, "message": f"The Pico at {r['ip']} didn't answer ({r['error']}). "
                                    + _probe_hint(exc, heard) + " It keeps retrying by itself."}


class BmsPush(BaseModel):
    id: str = ""
    name: str = ""
    address: str = ""
    chunks: list[str] = []
    error: str = ""


@app.post("/api/bms")
async def api_bms_push(body: BmsPush, request: Request):
    host = request.client.host if request.client else ""
    if host not in BMS_PUSH_FROM:
        raise HTTPException(status_code=403, detail=f"battery readings are only accepted from {sorted(BMS_PUSH_FROM)}")
    if len(body.chunks) > 400 or any(len(c) > 1024 for c in body.chunks):
        raise HTTPException(status_code=413, detail="too much data")
    try:
        chunks = [bytes.fromhex(c) for c in body.chunks]
    except ValueError:
        raise HTTPException(status_code=400, detail="chunks must be hex")
    bid = slug(body.id or body.name or "battery")
    sample = bms.push(bid, name=body.name[:64], address=body.address[:32], chunks=chunks, error=body.error[:200])
    if sample is None:
        return {"ok": False, "id": bid, "error": bms.batteries[bid].error}
    return {"ok": True, "id": bid, "soc_pct": sample["soc_pct"], "voltage_v": sample["voltage_v"]}


@app.get("/api/diagnostics/dropouts")
async def api_dropouts(limit: int = Query(200, ge=1, le=5000)):
    return {**dropouts.status(), "events": dropouts.recent(limit)}




class CloudPair(BaseModel):
    code: str
    name: str = ""
    cloud_url: str = ""       # the app's hub; refused unless it's the one this Controller uses


@app.get("/api/cloud")
async def api_cloud():
    return uplink.status()


@app.post("/api/cloud/pair")
async def api_cloud_pair(body: CloudPair):
    try:
        device = await uplink.pair(body.code, body.name, body.cloud_url)
    except PairError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "device_id": device["device_id"]}


@app.post("/api/cloud/forget")
async def api_cloud_forget():
    uplink.forget()
    return {"ok": True}


@app.post("/api/setup/complete")
async def api_setup_complete():
    settings.complete()
    return {"ok": True}


@app.post("/api/setup/restart")
async def api_setup_restart():
    settings.restart()
    return {"ok": True}


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    _ws_clients.add(ws)
    try:
        await ws.send_json(_payload())
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        _ws_clients.discard(ws)


if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=PORT,
                log_level="info")
