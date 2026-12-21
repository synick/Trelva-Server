"""End-to-end through FastAPI, with the client replaying the capture."""

import importlib
import time

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    import os
    from conftest import FIXTURE

    os.environ["PICO_REPLAY_FILE"] = str(FIXTURE)
    os.environ["DATA_DIR"] = str(tmp_path_factory.mktemp("data"))
    os.environ["MDNS_ADVERTISE"] = "false"
    import main
    importlib.reload(main)
    with TestClient(main.app) as c:
        deadline = time.time() + 10
        while time.time() < deadline and not c.get("/api/stats").json().get("batteries"):
            time.sleep(0.2)
        yield c


def test_health(client):
    body = client.get("/api/health").json()
    assert body == {"ok": True, "service": "trelva-server", "online": True,
                    "mode": "replay", "version": "dev", "api": 1, "app_min": 1}


def test_stats_has_every_screen(client):
    s = client.get("/api/stats").json()
    assert s["online"]
    assert s["batteries"][0]["name"] == "Main"
    assert s["tanks"][0]["fluid"] == "fresh_water"
    assert s["temperatures"][0]["name"] == "Cabin"
    assert s["barometers"][0]["pressure_mbar"] > 900
    assert {c["name"] for c in s["currents"]} >= {"Fridge", "Solar Input", "Main Power"}
    assert all("power_w" in c for c in s["currents"])
    assert 11 < s["pico"]["supply_v"] < 15
    assert isinstance(s["alarms"], list)


def test_wifi_settings_never_leave_the_backend(client):
    for path in ("/api/stats", "/api/devices", "/api/metrics"):
        text = client.get(path).text
        assert "PicoX" not in text and "picoX" not in text, path
        assert "192.0.2." not in text and "192.168." not in text, path


def test_default_alarm_rules_and_editing(client):
    rules = client.get("/api/alarms").json()["rules"]
    assert any(r["metric"].endswith(".soc_pct") for r in rules)
    rules.append({"id": "cabin-hot", "metric": "temperature.30.temp_c",
                  "condition": "above", "value": 1, "delay_s": 0})
    assert client.put("/api/alarms", json={"rules": rules}).status_code == 200
    bad = client.put("/api/alarms", json={"rules": [{"id": "x", "metric": "m",
                                                     "condition": "sideways", "value": 1}]})
    assert bad.status_code == 400

    deadline = time.time() + 5
    active = []
    while time.time() < deadline and not active:
        active = [a for a in client.get("/api/stats").json()["alarms"] if a["id"] == "cabin-hot"]
        time.sleep(0.3)
    assert active, "cabin-hot should fire: cabin is above 1 °C"
    client.post("/api/alarms/cabin-hot/dismiss")
    time.sleep(1.2)
    assert not [a for a in client.get("/api/stats").json()["alarms"] if a["id"] == "cabin-hot"]


def test_barograph_history_comes_from_the_pico(client):
    deadline = time.time() + 10
    while time.time() < deadline and not client.get("/api/stats").json().get("barograph"):
        time.sleep(0.2)
    assert client.get("/api/stats").json()["barograph"]["samples"] == 450
    body = client.get("/api/history", params={"key": "barometer.5.pressure_mbar",
                                              "hours": 72, "points": 500}).json()
    assert body["source"] == "pico"
    pts = body["points"]
    assert (pts[-1][0] - pts[0][0]) / 3600 > 71
    assert all(950 < v < 1050 for _, v in pts)
    three_h = client.get("/api/history", params={"key": "barometer.5.pressure_mbar", "hours": 3}).json()
    assert 30 <= len(three_h["points"]) <= 37      # the 5-minute samples
    other = client.get("/api/history", params={"key": "battery.28.soc_pct", "hours": 1}).json()
    assert other["source"] == "local"


def test_websocket_pushes_snapshot(client):
    with client.websocket_connect("/ws") as ws:
        assert ws.receive_json()["batteries"]


def test_dashboard_served(client):
    r = client.get("/")
    assert r.status_code == 200 and "<html" in r.text


def test_setup_flow_in_replay_mode(client):
    s = client.get("/api/setup").json()
    assert s["complete"] is False and s["mode"] == "replay" and s["ip_source"] == "replay"
    assert "batteries" in s["screens"]
    # Replay has no Pico to find or test.
    assert client.post("/api/setup/test", json={"ip": "192.0.2.10"}).status_code == 409
    assert client.post("/api/setup/pico", json={"ip": "192.0.2.10"}).status_code == 409
    # Screen checks are recorded and survive in settings.json.
    assert client.post("/api/setup/check", json={"screen": "batteries", "ok": True}).status_code == 200
    assert client.post("/api/setup/check", json={"screen": "tanks", "ok": False}).status_code == 200
    assert client.post("/api/setup/check", json={"screen": "../etc", "ok": True}).status_code == 400
    checks = client.get("/api/setup").json()["checks"]
    assert checks["batteries"]["ok"] is True and checks["tanks"]["ok"] is False
    assert client.post("/api/setup/reread").json() == {"ok": True}
    assert client.post("/api/setup/complete").status_code == 200
    assert client.get("/api/setup").json()["complete"] is True
    assert client.post("/api/setup/restart").status_code == 200
    s = client.get("/api/setup").json()
    assert s["complete"] is False and s["checks"] == {}


def test_page_has_setup_wizard(client):
    page = client.get("/").text
    assert 'id="setup"' in page and "setupInit()" in page and "Where do I find my Pico's address?" in page


def test_wiring_screen_and_port_data(client):
    page = client.get("/").text
    assert 'id="s-wiring"' in page and "function wiringScreen" in page
    snap = client.get("/api/stats").json()
    fridge = next(c for c in snap["currents"] if c["port"] == 1 and c["module_model"] == "SCQ25T")
    assert fridge["feeds"]["kind"] == "battery" and fridge["module_name"].startswith("SCQ25T")
    assert "module_uid" not in client.get("/api/stats").text


def test_reconnect_in_replay_mode(client):
    body = client.post("/api/pico/reconnect").json()
    assert body["ok"] is True and "Replay" in body["message"]


def test_network_feed_switch_mock(client, monkeypatch):
    from commands import network
    monkeypatch.setattr(network, "MOCK_MODE", True)
    st = client.get("/api/network/status").json()
    assert st["mock"] is True and {f["id"] for f in st["feeds"]} == {"starlink", "wifi", "lte"}
    d = client.post("/api/network/primary", json={"feed": "lte"}).json()
    assert d["primary"] == "lte" and d["priority"][0] == "lte" and d["applying"] is True
    r = client.post("/api/network/primary", json={"feed": "starlink"})
    assert r.status_code == 409 and "still applying" in r.json()["detail"]
    assert client.post("/api/network/primary", json={"feed": "5g"}).status_code == 400
    monkeypatch.setattr(network, "_applying", None)
    d = client.post("/api/network/priority", json={"priority": ["starlink", "wifi", "lte"]}).json()
    assert d["priority"] == ["starlink", "wifi", "lte"]


def test_network_off_feed_is_409(client, monkeypatch):
    from commands import network
    monkeypatch.setattr(network, "MOCK_MODE", True)
    monkeypatch.setattr(network, "_mock_sources", [{"source": "WAN", "enable": True},
                                                    {"source": "WIFIWAN", "enable": False},
                                                    {"source": "LTE", "enable": True}])
    r = client.post("/api/network/primary", json={"feed": "wifi"})
    assert r.status_code == 409 and "turned off" in r.json()["detail"]
def test_reconnect_messages(client, monkeypatch):
    import main

    monkeypatch.setattr(main.pico, "replay_file", None)

    async def no_pico():
        return {"ok": False, "ip": None, "error": "timed out", "exception": TimeoutError()}

    async def no_route():
        return {"ok": False, "ip": "10.0.0.9", "error": "discovery failed: No route to host",
                "exception": OSError(113, "No route to host")}

    monkeypatch.setattr(main.pico, "reconnect", no_pico)
    body = client.post("/api/pico/reconnect").json()
    assert body["ok"] is False and "No Pico heard" in body["message"]

    monkeypatch.setattr(main.pico, "reconnect", no_route)
    body = client.post("/api/pico/reconnect").json()
    assert body["ok"] is False and "10.0.0.9" in body["message"] and "same Wi-Fi" in body["message"]


def test_bms_push(client, monkeypatch):
    import main
    from test_bms import CHUNKS

    body = {"id": "house", "name": "House battery", "chunks": [c.hex() for c in CHUNKS]}
    # only the bridge on this machine may push
    assert client.post("/api/bms", json=body).status_code == 403

    monkeypatch.setattr(main, "BMS_PUSH_FROM", {"testclient"})
    r = client.post("/api/bms", json=body).json()
    assert r == {"ok": True, "id": "house", "soc_pct": 77, "voltage_v": 13.2}
    assert client.post("/api/bms", json={"id": "house", "chunks": ["zz"]}).status_code == 400
    assert client.post("/api/bms", json={"id": "house", "chunks": ["30" * 600]}).status_code == 413

    deadline = time.time() + 3
    while time.time() < deadline and not client.get("/api/stats").json().get("bms"):
        time.sleep(0.2)
    b = client.get("/api/stats").json()["bms"][0]
    assert b["name"] == "House battery" and b["online"] and b["cells_v"] == [3.317, 3.323, 3.32, 3.317]
    metrics = client.get("/api/metrics").json()
    assert metrics["bms.house.soc_pct"]["value"] == 77
    assert metrics["bms.house.cell_delta_mv"]["unit"] == "mV"
    assert metrics["bms.house.problems"]["value"] == 0




def test_cloud_uplink_is_off_until_paired(client):
    import main
    assert client.get("/api/cloud").json()["paired"] is False
    # What it would send: plain numbers from the live snapshot.
    m = main._cloud_metrics()
    assert any(k.startswith("battery") for k in m) and all(isinstance(v, float) for v in m.values())
    # A request can't point the van at another hub (one an attacker runs).
    r = client.post("/api/cloud/pair", json={"code": "ABCD-EFGH", "cloud_url": "https://hub.evil.example"})
    assert r.status_code == 400 and "CLOUD_URL" in r.json()["detail"]
    assert client.get("/api/cloud").json()["paired"] is False
    assert client.post("/api/cloud/forget").json() == {"ok": True}


def test_web_pages_elsewhere_cant_use_the_local_api(client):
    # DNS rebinding: the request arrives addressed to the attacker's own name.
    assert client.get("/api/stats", headers={"Host": "evil.example"}).status_code == 403
    assert client.post("/api/cloud/forget", headers={"Host": "evil.example"}).status_code == 403
    # A cross-site page can't make changes or open the live feed...
    assert client.post("/api/setup/restart", headers={"Origin": "http://evil.example"}).status_code == 403
    assert client.post("/api/cloud/forget", headers={"Origin": "null"}).status_code == 403
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws", headers={"Origin": "http://evil.example"}) as ws:
            ws.receive_json()
    # ...but reading from a local page, the dashboard itself, the app and scripts all work.
    assert client.get("/api/stats", headers={"Origin": "http://evil.example"}).status_code == 200
    for host in ("192.0.2.10:8080", "localhost:18080", "[::1]:8080", "trelva.local", "vanpc"):
        assert client.get("/api/health", headers={"Host": host}).status_code == 200, host
    r = client.post("/api/cloud/forget", headers={"Host": "trelva.local:8080", "Origin": "http://trelva.local:8080"})
    assert r.status_code == 200
    with client.websocket_connect("/ws", headers={"Origin": "http://192.0.2.10:8080"}) as ws:
        assert "batteries" in ws.receive_json()


def test_alarm_rules_are_checked(client):
    good = client.get("/api/alarms").json()["rules"]
    bad_value = [{**good[0], "value": "oops"}]
    r = client.put("/api/alarms", json={"rules": bad_value})
    assert r.status_code == 400 and "value" in r.json()["detail"]
    too_long = [{**good[0], "label": "x" * 5000}]
    assert client.put("/api/alarms", json={"rules": too_long}).status_code == 400
    many = [{**good[0], "id": f"r{i}"} for i in range(201)]
    assert client.put("/api/alarms", json={"rules": many}).status_code in (400, 422)
    assert client.get("/api/alarms").json()["rules"] == good      # nothing changed
    r = client.put("/api/alarms", json={"rules": [{**g, "extra": 1} for g in good]})
    assert r.status_code == 200                                    # extra fields are ignored
