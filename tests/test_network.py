"""UMR feed switching: list reordering and the ubus JSON-RPC client, against a fake router."""

import asyncio
import json

import httpx
import pytest

from commands import network as n


def run(coro):
    return asyncio.run(coro)


ROUTER = [{"source": "LTE", "enable": True}, {"source": "WAN", "enable": True},
          {"source": "WIFIWAN", "enable": False}]


# ── reordering ──────────────────────────────────────────────────────────────

def test_primary_moves_to_top_and_keeps_the_rest():
    out = n.reorder_primary(ROUTER, "starlink")
    assert out == [{"source": "WAN", "enable": True}, {"source": "LTE", "enable": True},
                   {"source": "WIFIWAN", "enable": False}]
    assert ROUTER[0]["source"] == "LTE"  # input untouched


def test_primary_refuses_a_feed_that_is_off():
    with pytest.raises(n.FeedOff, match="Wi-Fi is turned off"):
        n.reorder_primary(ROUTER, "wifi")
    with pytest.raises(n.FeedOff):
        n.reorder_primary([{"source": "LTE", "enable": True}], "starlink")  # not listed


def test_primary_keeps_unknown_sources():
    out = n.reorder_primary([{"source": "LTE", "enable": True}, {"source": "X", "enable": True},
                             {"source": "WIFIWAN", "enable": True}], "wifi")
    assert [s["source"] for s in out] == ["WIFIWAN", "LTE", "X"]


def test_full_order_keeps_flags():
    out = n.reorder_full(ROUTER, ["starlink", "wifi", "lte"])
    assert out == [{"source": "WAN", "enable": True}, {"source": "WIFIWAN", "enable": False},
                   {"source": "LTE", "enable": True}]
    with pytest.raises(n.FeedOff):
        n.reorder_full(ROUTER, ["wifi", "lte", "starlink"])


def test_unknown_feed_rejected():
    with pytest.raises(ValueError):
        n.reorder_primary(ROUTER, "5g")
    with pytest.raises(ValueError):
        n.reorder_full(ROUTER, ["lte", "dialup"])


def test_describe():
    d = n.describe(ROUTER, mock=False)
    assert d["primary"] == "lte" and d["priority"] == ["lte", "starlink", "wifi"]
    assert [f["label"] for f in d["feeds"]] == ["4G", "Starlink", "Wi-Fi"]
    assert d["feeds"][2]["enabled"] is False


# ── client against a fake UMR ───────────────────────────────────────────────

class FakeUmr:
    def __init__(self, password="pw"):
        self.password = password
        self.sources = [dict(s) for s in ROUTER]
        self.sessions = set()
        self.calls = []
        self.status = {"inet_source": {"lan": "active", "lte": "connected", "wifi": "disconnected"},
                       "lte": {"sim_present": True}}

    def handler(self, req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        self.calls.append((req.url.path, body["method"], body["params"]))
        if req.url.path == "/ubus/call/session":
            if body["params"] == {"username": "ui", "password": self.password, "timeout": 3600}:
                tok = f"tok{len(self.sessions)}"
                self.sessions.add(tok)
                return httpx.Response(200, json={"result": {"ubus_rpc_session": tok}})
            return httpx.Response(200, json={"error": {"code": -32002, "message": "Access denied"}})
        tok = req.headers.get("Authorization", "").removeprefix("Bearer ")
        if tok not in self.sessions:
            return httpx.Response(200, json={"error": {"code": -32002, "message": "Access denied"}})
        if body["method"] == "ShadowReadLocal":
            assert body["params"] == {"shadow": "networks"}
            data = {"ipv6": {}} if self.sources is None else {"network_source": self.sources, "ipv6": {}}
            return httpx.Response(200, json={"result": {"data": data}})
        if body["method"] == "GetDeviceStatus":
            if self.status is None:
                return httpx.Response(200, json={"error": {"message": "busy"}})
            return httpx.Response(200, json={"result": self.status})
        if body["method"] == "ShadowWriteLocal":
            p = body["params"]
            assert p["shadow"] == "networks" and p["section"] == "network_source"
            assert p["timestamp"].isdigit()
            self.sources = p["update"]
            return httpx.Response(200, json={"result": {}})
        return httpx.Response(200, json={"error": {"message": "no such method"}})


def client(fake, password="pw"):
    return n.UmrClient("umr.test", password, transport=httpx.MockTransport(fake.handler))


def test_login_read_and_write():
    fake = FakeUmr()
    c = client(fake)
    assert run(c.read_sources())[0]["source"] == "LTE"
    run(c.write_sources(n.reorder_primary(fake.sources, "starlink")))
    assert [s["source"] for s in fake.sources] == ["WAN", "LTE", "WIFIWAN"]
    assert [m for _, m, _ in fake.calls].count("login") == 1  # session reused


def test_expired_session_logs_in_again():
    fake = FakeUmr()
    c = client(fake)
    run(c.read_sources())
    fake.sessions.clear()  # router restarted
    run(c.read_sources())
    assert [m for _, m, _ in fake.calls].count("login") == 2


def test_wrong_password():
    with pytest.raises(n.UmrError, match="password"):
        run(client(FakeUmr(), password="nope").read_sources())


def test_unreachable_router():
    def down(req):
        raise httpx.ConnectError("refused")
    c = n.UmrClient("umr.test", "pw", transport=httpx.MockTransport(down))
    with pytest.raises(n.UmrError, match="Can't reach"):
        run(c.read_sources())


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def live(monkeypatch, fake):
    clock = Clock()
    monkeypatch.setattr(n, "MOCK_MODE", False)
    monkeypatch.setattr(n, "_client", client(fake))
    monkeypatch.setattr(n.time, "monotonic", clock)
    return clock


def test_set_primary_live_mode(monkeypatch):
    fake = FakeUmr()
    clock = live(monkeypatch, fake)
    d = run(n.set_primary("starlink"))
    assert d["applying"] is True and d["primary"] == "starlink"
    assert d["priority"] == ["starlink", "lte", "wifi"]
    assert [s["source"] for s in fake.sources] == ["WAN", "LTE", "WIFIWAN"]
    clock.t += n.APPLY_QUIET_S + 1  # router answered all along: done after APPLY_QUIET_S
    st = run(n.get_wan_status())
    assert st["primary"] == "starlink" and st["ok"] and st.get("applied") and "applying" not in st


def test_switch_rides_out_the_router_restart(monkeypatch):
    fake = FakeUmr()
    clock = live(monkeypatch, fake)
    run(n.set_primary("starlink"))
    reads = len(fake.calls)
    st = run(n.get_wan_status())  # within 5 s: don't even ask the router
    assert st["applying"] and len(fake.calls) == reads
    real = fake.handler
    fake.handler = lambda req: (_ for _ in ()).throw(httpx.ReadError("gone"))
    n._client = n.UmrClient("umr.test", "pw", transport=httpx.MockTransport(lambda r: fake.handler(r)))
    clock.t += 10
    st = run(n.get_wan_status())  # router restarting: still "applying", not an error
    assert st["ok"] and st["applying"] and st["reachable"] is False and st["primary"] == "starlink"
    with pytest.raises(n.RouterBusy):
        run(n.set_primary("lte"))
    fake.handler = real
    clock.t += 25  # back after ~30 s
    st = run(n.get_wan_status())
    assert st["ok"] and st.get("applied") and st["primary"] == "starlink" and "applying" not in st


def test_router_that_never_comes_back_is_an_error(monkeypatch):
    fake = FakeUmr()
    clock = live(monkeypatch, fake)
    run(n.set_primary("starlink"))
    n._client = n.UmrClient("umr.test", "pw",
                            transport=httpx.MockTransport(lambda r: (_ for _ in ()).throw(httpx.ConnectError("x"))))
    clock.t += 30
    assert run(n.get_wan_status())["applying"]
    clock.t += n.APPLY_TIMEOUT_S
    st = run(n.get_wan_status())
    assert st["ok"] is False and "hasn't come back" in st["error"]
    assert n._applying is None


def test_connection_dropped_while_saving_counts_as_applying(monkeypatch):
    fake = FakeUmr()
    live(monkeypatch, fake)

    def drop_on_write(req):
        if json.loads(req.content)["method"] == "ShadowWriteLocal":
            fake.sources = json.loads(req.content)["params"]["update"]
            raise httpx.ReadError("router restarted")
        return fake.handler(req)
    n._client = n.UmrClient("umr.test", "pw", transport=httpx.MockTransport(drop_on_write))
    d = run(n.set_primary("starlink"))
    assert d["applying"] and d["primary"] == "starlink"


def test_router_unreachable_before_saving_is_an_error(monkeypatch):
    live(monkeypatch, FakeUmr())
    n._client = n.UmrClient("umr.test", "pw",
                            transport=httpx.MockTransport(lambda r: (_ for _ in ()).throw(httpx.ConnectError("x"))))
    with pytest.raises(n.UmrError):
        run(n.set_primary("starlink"))
    assert n._applying is None


def test_set_primary_off_feed_never_writes(monkeypatch):
    fake = FakeUmr()
    monkeypatch.setattr(n, "MOCK_MODE", False)
    monkeypatch.setattr(n, "_client", client(fake))
    with pytest.raises(n.FeedOff):
        run(n.set_primary("wifi"))
    assert "ShadowWriteLocal" not in [m for _, m, _ in fake.calls]
    assert fake.sources == ROUTER


def test_status_reports_router_errors(monkeypatch):
    monkeypatch.setattr(n, "MOCK_MODE", False)
    monkeypatch.setattr(n, "_client", client(FakeUmr(), password="nope"))
    st = run(n.get_wan_status())
    assert st["ok"] is False and "password" in st["error"] and st["primary"] is None


def test_mock_mode_follows_password(monkeypatch):
    monkeypatch.delenv("UMR_MOCK_MODE", raising=False)
    monkeypatch.delenv("UMR_PASSWORD", raising=False)
    assert n._mock_setting() is True
    monkeypatch.setenv("UMR_PASSWORD", "x")
    assert n._mock_setting() is False
    monkeypatch.setenv("UMR_MOCK_MODE", "true")
    assert n._mock_setting() is True


# ── live state per feed ─────────────────────────────────────────────────────

def test_feed_states_like_the_portal():
    st = n.feed_states({"inet_source": {"lan": "active", "lte": "connected", "wifi": "disconnected"},
                        "lte": {"sim_present": True}})
    assert st["starlink"] == {"state": "in_use", "online": True, "text": "In use"}
    assert st["lte"]["state"] == "standby" and st["lte"]["online"] is True
    assert st["wifi"]["state"] == "down" and st["wifi"]["online"] is False
    st = n.feed_states({"inet_source": {"lte": "searching"}, "lte": {}})
    assert st["lte"]["state"] == "connecting" and st["wifi"]["state"] == "idle"
    st = n.feed_states({"inet_source": {}, "lte": {"sim_present": False}})
    assert st["lte"]["state"] == "no_sim"
    st = n.feed_states({"inet_source": {}, "lte": {"pin_lock": True, "pin_verified": False}})
    assert st["lte"]["text"] == "SIM PIN needed"
    assert n.feed_states(None)["wifi"]["online"] is None


def test_status_includes_live_state(monkeypatch):
    fake = FakeUmr()
    monkeypatch.setattr(n, "MOCK_MODE", False)
    monkeypatch.setattr(n, "_client", client(fake))
    st = run(n.get_wan_status())
    assert st["status_read"] is True and st["in_use"] == "starlink"
    feeds = {f["id"]: f for f in st["feeds"]}
    assert feeds["wifi"]["online"] is False and feeds["lte"]["state"] == "standby"


def test_status_still_gives_order_if_device_status_fails(monkeypatch):
    fake = FakeUmr()
    fake.status = None
    monkeypatch.setattr(n, "MOCK_MODE", False)
    monkeypatch.setattr(n, "_client", client(fake))
    st = run(n.get_wan_status())
    assert st["ok"] is True and st["status_read"] is False and st["primary"] == "lte"
    assert all(f["state"] == "unknown" for f in st["feeds"])


def test_router_without_a_saved_list_uses_the_portal_default():
    fake = FakeUmr()
    fake.sources = None
    assert run(client(fake).read_sources()) == n.DEFAULT_ORDER


def test_unwrapped_reply_is_an_error():
    def odd(req):
        body = json.loads(req.content)
        if body["method"] == "login":
            return httpx.Response(200, json={"result": {"ubus_rpc_session": "t"}})
        return httpx.Response(200, json={"result": {"network_source": []}})  # no "data"
    c = n.UmrClient("umr.test", "pw", transport=httpx.MockTransport(odd))
    with pytest.raises(n.UmrError, match="no network settings"):
        run(c.read_sources())


def test_server_watches_the_router_itself_after_a_switch(monkeypatch):
    """Nobody asks during the drop (screens are offline): the server must notice by itself."""
    fake = FakeUmr()
    monkeypatch.setattr(n, "MOCK_MODE", False)
    monkeypatch.setattr(n, "WATCH_EVERY_S", 0.01)
    monkeypatch.setattr(n, "APPLY_MIN_S", 0.0)
    up = {"v": True}

    def flaky(req):
        if not up["v"] and json.loads(req.content)["method"] != "ShadowWriteLocal":
            raise httpx.ConnectError("router restarting")
        return fake.handler(req)
    monkeypatch.setattr(n, "_client", n.UmrClient("umr.test", "pw", transport=httpx.MockTransport(flaky)))

    async def scenario():
        await n.set_primary("starlink")
        up["v"] = False
        await asyncio.sleep(0.05)   # router away: watcher sees the drop
        assert n._applying and n._applying["dropped"]
        up["v"] = True
        await asyncio.sleep(0.05)   # router back: watcher closes the switch
        return n._applying
    assert run(scenario()) is None
