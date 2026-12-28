import asyncio
from pathlib import Path
from typing import Any

from aiohttp.test_utils import TestClient, TestServer

from wattbridge.config import BridgeConfig, load_config
from wattbridge.web_server import (
    WattBridgeWebApp,
    compute_pipeline_health,
    matches_role,
    rssi_to_signal,
)


def test_rssi_to_signal_and_role_matching() -> None:
    assert rssi_to_signal(-53) == (4, "Excellent")
    assert rssi_to_signal(-70) == (3, "Good")
    assert rssi_to_signal(-82) == (2, "Fair")
    assert rssi_to_signal(-92) == (1, "Weak")
    assert rssi_to_signal(None) == (0, "Unknown")

    neo_rec = {
        "name": "Tacx Neo 2T 07103",
        "service_uuids": ["00001818-0000-1000-8000-00805f9b34fb", "0000fc82-0000-1000-8000-00805f9b34fb"],
        "manufacturer_data": [],
    }
    click_rec = {
        "name": "Zwift Click",
        "service_uuids": ["0000fc82-0000-1000-8000-00805f9b34fb"],
        "manufacturer_data": [{"company_id": "0x094A", "hex": "0ae1c9"}],
    }
    epix_rec = {
        "name": "EPIX PRO -",
        "service_uuids": ["0000180d-0000-1000-8000-00805f9b34fb"],
        "manufacturer_data": [],
    }

    assert matches_role(neo_rec, "trainer") is True
    assert matches_role(click_rec, "trainer") is False
    assert matches_role(epix_rec, "hrm") is True
    assert matches_role(neo_rec, "hrm") is False


def test_pipeline_health_states() -> None:
    p_idle = compute_pipeline_health({"devices": [], "services": []}, {"running": True, "clients": []})
    assert p_idle["sensors"]["level"] == "idle"
    assert p_idle["bridge"]["level"] == "warn"
    assert p_idle["zwift"]["level"] == "idle"

    p_live = compute_pipeline_health(
        {"devices": [{"status": "connected"}], "services": ["1818"]},
        {
            "running": True,
            "advertise_ip": "192.168.50.124",
            "port": 36866,
            "clients": [{"peer_ip": "192.168.50.137"}],
        },
    )
    assert p_live["sensors"]["level"] == "ok"
    assert p_live["bridge"]["level"] == "ok"
    assert p_live["zwift"]["level"] == "ok"


def test_web_api_scan_pair_persist_and_ws(tmp_path: Path) -> None:
    cfg_path = tmp_path / "wattbridge.json"

    async def fake_scan(_timeout: float) -> list[dict[str, Any]]:
        return [
            {
                "address": "C9:65:0D:ED:29:DE",
                "name": "Tacx Neo 2T 07103",
                "rssi": -80,
                "service_uuids": [
                    "00001818-0000-1000-8000-00805f9b34fb",
                    "0000fc82-0000-1000-8000-00805f9b34fb",
                ],
                "service_labels": ["Cycling Power Service (0x1818)", "Zwift Service / Virtual Shifting (0xFC82)"],
                "manufacturer_data": [],
                "interesting": True,
            },
            {
                "address": "38:F9:F5:3E:78:88",
                "name": "EPIX PRO -",
                "rssi": -53,
                "service_uuids": ["0000180d-0000-1000-8000-00805f9b34fb"],
                "service_labels": ["Heart Rate Service (0x180D)"],
                "manufacturer_data": [],
                "interesting": True,
            },
            {
                "address": "C0:4A:0E:F6:E1:C9",
                "name": "Zwift Click",
                "rssi": -45,
                "service_uuids": ["0000fc82-0000-1000-8000-00805f9b34fb"],
                "service_labels": ["Zwift Service / Virtual Shifting (0xFC82)"],
                "manufacturer_data": [{"company_id": "0x094A", "hex": "0ae1c9"}],
                "interesting": True,
            },
        ]

    async def _run() -> None:
        bridge = WattBridgeWebApp(
            config_path=cfg_path,
            config=BridgeConfig(advertise_ip="127.0.0.1"),
            scanner_fn=fake_scan,
            enable_http_mdns=False,
        )
        app = bridge.create_web_app()
        async with TestClient(TestServer(app)) as client:
            # 1. Index HTML & static assets serve cleanly (with no-cache so upgrades never serve stale JS)
            r = await client.get("/")
            assert r.status == 200
            assert r.headers.get("Cache-Control") == "no-cache"
            assert "WattBridge" in await r.text()

            r_css = await client.get("/static/style.css")
            assert r_css.status == 200
            assert r_css.headers.get("Cache-Control") == "no-cache"

            # 2. Scan filtered for trainer excludes Zwift Click & Epix
            r_scan = await client.post("/api/scan", json={"role": "trainer", "timeout": 2.0})
            assert r_scan.status == 200
            scan_data = await r_scan.json()
            assert [d["address"] for d in scan_data["devices"]] == ["C9:65:0D:ED:29:DE"]
            assert scan_data["devices"][0]["signal_bars"] == 2

            # 3. Pair trainer + HRM and verify config persists to disk
            r_pair = await client.put(
                "/api/devices/trainer",
                json={"address": "C9:65:0D:ED:29:DE", "name": "Tacx Neo 2T 07103", "last_rssi": -80},
            )
            assert r_pair.status == 200
            st = await r_pair.json()
            assert st["dircon"]["device_name"] == "WattBridge 29DE"
            assert st["hub"]["devices"][0]["rssi"] == -80

            r_hrm = await client.put(
                "/api/devices/hrm",
                json={"address": "38:F9:F5:3E:78:88", "name": "EPIX PRO -", "last_rssi": -53},
            )
            assert r_hrm.status == 200
            persisted = load_config(cfg_path)
            assert persisted.trainer is not None and persisted.trainer.address == "C9:65:0D:ED:29:DE"
            assert persisted.hrm is not None and persisted.hrm.address == "38:F9:F5:3E:78:88"

            # 3b. Cross-role isolation: scanning HRM must NOT include already-paired trainer (and vice versa)
            r_hrm_scan = await client.post("/api/scan", json={"role": "hrm", "timeout": 2.0})
            hrm_scan_data = await r_hrm_scan.json()
            assert [d["address"] for d in hrm_scan_data["devices"]] == ["38:F9:F5:3E:78:88"]
            assert hrm_scan_data["devices"][0]["already_paired"] is True

            r_tr_scan = await client.post("/api/scan", json={"role": "trainer", "timeout": 2.0})
            tr_scan_data = await r_tr_scan.json()
            assert [d["address"] for d in tr_scan_data["devices"]] == ["C9:65:0D:ED:29:DE"]
            assert tr_scan_data["devices"][0]["already_paired"] is True

            # 4. Update custom broadcast name & mdns_host
            r_set = await client.put(
                "/api/settings",
                json={"device_name": "WattBridge 07103", "mdns_host": "paincave.local"},
            )
            assert r_set.status == 200
            st2 = await r_set.json()
            assert st2["dircon"]["device_name"] == "WattBridge 07103"
            assert st2["urls"]["mdns"] == "http://paincave.local:8080"

            # 5. WebSocket delivers immediate initial status + logs frames
            async with client.ws_connect("/ws") as ws:
                msg1 = await ws.receive_json(timeout=2.0)
                msg2 = await ws.receive_json(timeout=2.0)
                assert msg1["type"] == "status"
                assert msg1["data"]["dircon"]["device_name"] == "WattBridge 07103"
                assert msg2["type"] == "logs"

            # 6. Diagnostics & unpair endpoints
            r_diag = await client.get("/api/diagnostics")
            assert r_diag.status == 200
            diag = await r_diag.json()
            assert "status" in diag and "logs" in diag

            r_del = await client.delete("/api/devices/hrm")
            assert r_del.status == 200
            assert load_config(cfg_path).hrm is None

    asyncio.run(_run())


def test_server_lifecycle_restart_and_stop(tmp_path: Path) -> None:
    async def _run() -> None:
        # 1. Manual run (not systemd): both restart and stop are allowed.
        actions_manual: list[str] = []
        bridge_manual = WattBridgeWebApp(
            config_path=tmp_path / "manual.json",
            config=BridgeConfig(advertise_ip="127.0.0.1"),
            enable_http_mdns=False,
            systemd_managed=False,
            on_lifecycle_action=actions_manual.append,
        )
        async with TestClient(TestServer(bridge_manual.create_web_app())) as client:
            st = await (await client.get("/api/status")).json()
            assert st["lifecycle"] == {
                "systemd_managed": False,
                "can_restart": True,
                "can_stop": True,
            }

            r_restart = await client.post("/api/server/restart")
            assert r_restart.status == 200
            r_stop = await client.post("/api/server/stop")
            assert r_stop.status == 200
            await asyncio.sleep(0.35)
            assert actions_manual == ["restart", "stop"]

        # 2. Systemd-managed run (Raspberry Pi): restart allowed, stop rejected with 400.
        actions_pi: list[str] = []
        bridge_pi = WattBridgeWebApp(
            config_path=tmp_path / "pi.json",
            config=BridgeConfig(advertise_ip="127.0.0.1"),
            enable_http_mdns=False,
            systemd_managed=True,
            on_lifecycle_action=actions_pi.append,
        )
        async with TestClient(TestServer(bridge_pi.create_web_app())) as client:
            st = await (await client.get("/api/status")).json()
            assert st["lifecycle"] == {
                "systemd_managed": True,
                "can_restart": True,
                "can_stop": False,
            }

            r_stop = await client.post("/api/server/stop")
            assert r_stop.status == 400

            r_restart = await client.post("/api/server/restart")
            assert r_restart.status == 200
            await asyncio.sleep(0.35)
            assert actions_pi == ["restart"]

    asyncio.run(_run())
