"""Tests for Meross local LAN protocol, zone lighting controller, and Web API."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from typing import Any

from aiohttp.test_utils import TestClient, TestServer

from wattbridge.ble_hub import BleHub
from wattbridge.config import BridgeConfig, MerossLightConfig, load_config, save_config
from wattbridge.dircon_server import DirConServer
from wattbridge.meross import (
    CAPACITY_RGB_LUMINANCE,
    CAPACITY_TEMP_LUMINANCE,
    MerossLightState,
    build_local_message,
    hex_to_rgb_int,
    parse_system_all_state,
)
from wattbridge.web_server import WattBridgeWebApp
from wattbridge.zone_lights import (
    ZoneLightController,
    classify_hr_zone,
    classify_power_zone,
)


class FakeMerossClient:
    """In-memory mock of MerossLocalLight for deterministic testing."""

    def __init__(self, initial_state: MerossLightState) -> None:
        self.state = initial_state
        self.calls: list[tuple[str, Any]] = []

    async def get_state(self) -> MerossLightState:
        self.calls.append(("get_state", None))
        return self.state

    async def set_toggle(self, on: bool) -> None:
        self.calls.append(("set_toggle", on))

    async def set_rgb(self, rgb: int, luminance: int = 80, *, turn_on: bool = True) -> None:
        self.calls.append(("set_rgb", (rgb, luminance, turn_on)))

    async def set_warm_white(self, luminance: int = 20, temperature: int = 15, *, turn_on: bool = True) -> None:
        self.calls.append(("set_warm_white", (luminance, temperature, turn_on)))

    async def restore_state(self, snapshot: MerossLightState) -> None:
        self.calls.append(("restore_state", snapshot.to_dict()))


def test_build_local_message_signature() -> None:
    msg = build_local_message(
        namespace="Appliance.System.All",
        method="GET",
        payload={},
        key="secretkey123",
        host="192.168.50.117",
        timestamp=1700000000,
        message_id="abcdef0123456789abcdef0123456789",
    )
    expected_sign = hashlib.md5(b"abcdef0123456789abcdef0123456789secretkey1231700000000").hexdigest()
    assert msg["header"]["sign"] == expected_sign
    assert msg["header"]["from"] == "http://192.168.50.117/config"
    assert msg["header"]["namespace"] == "Appliance.System.All"


def test_parse_system_all_state() -> None:
    raw = {
        "payload": {
            "all": {
                "system": {
                    "hardware": {"type": "msl320cpr", "uuid": "abc123"},
                    "firmware": {"version": "4.2.1"},
                },
                "digest": {
                    "togglex": [{"channel": 0, "onoff": 1}],
                    "light": {
                        "capacity": CAPACITY_RGB_LUMINANCE,
                        "rgb": hex_to_rgb_int("#2563EB"),
                        "luminance": 65,
                        "temperature": 50,
                    },
                },
            }
        }
    }
    snap = parse_system_all_state(raw)
    assert snap.onoff == 1
    assert snap.rgb_hex() == "#2563EB"
    assert snap.luminance == 65
    assert snap.model == "msl320cpr"
    assert "On" in snap.summary()
    assert "#2563EB" in snap.summary()


def test_zone_classification_power_and_hr() -> None:
    assert classify_power_zone(100, 200).zone == 1
    assert classify_power_zone(140, 200).zone == 2
    assert classify_power_zone(170, 200).zone == 3
    assert classify_power_zone(200, 200).zone == 4
    assert classify_power_zone(225, 200).zone == 5
    assert classify_power_zone(260, 200).zone == 6

    assert classify_hr_zone(100, 200).zone == 1
    assert classify_hr_zone(130, 200).zone == 2
    assert classify_hr_zone(150, 200).zone == 3
    assert classify_hr_zone(170, 200).zone == 4
    assert classify_hr_zone(185, 200).zone == 5


def test_zone_controller_capture_idle_and_revert() -> None:
    async def _run() -> None:
        initial = MerossLightState(
            onoff=1,
            rgb=hex_to_rgb_int("#AA55FF"),
            luminance=45,
            capacity=CAPACITY_RGB_LUMINANCE,
            model="msl320cpr",
        )
        fake = FakeMerossClient(initial)
        persisted: list[dict[str, Any] | None] = []

        cfg = MerossLightConfig(
            enabled=True,
            host="192.168.50.117",
            key="testkey",
            mode="power",
            ftp=200,
            brightness=85,
            idle_brightness=20,
            idle_timeout_s=30,
        )
        ctrl = ZoneLightController(
            cfg,
            on_saved_state_changed=lambda s: persisted.append(s),
            client_factory=lambda _h, _k: fake,  # type: ignore[arg-type]
        )

        # First active pedaling tick captures pre-ride state and sets Z3 Green (170W / 200 FTP = 85%).
        await ctrl.tick({"power_watts": 170, "heart_rate_bpm": None}, now=100.0)
        assert ctrl.phase == "active"
        assert ctrl.current_zone is not None and ctrl.current_zone.zone == 3
        assert len(persisted) == 1
        assert persisted[0] is not None and persisted[0]["rgb"] == hex_to_rgb_int("#AA55FF")
        assert fake.calls[0][0] == "get_state"
        assert fake.calls[1][0] == "set_rgb"

        # Switching to HR mode updates based on BPM.
        cfg.mode = "hr"
        cfg.max_hr = 200
        ctrl.update_config(cfg)
        await ctrl.tick({"power_watts": 0, "heart_rate_bpm": 184}, now=105.0)
        assert ctrl.phase == "active"
        assert ctrl.current_zone is not None and ctrl.current_zone.zone == 5

        # Stop riding past idle_timeout_s -> dims to warm-white ambient.
        await ctrl.tick({"power_watts": None, "heart_rate_bpm": None}, now=140.0)
        assert ctrl.phase == "idle_ambient"
        assert fake.calls[-1] == ("set_warm_white", (20, 15, True))

        # Revert restores the captured pre-ride state.
        restored = await ctrl.revert()
        assert restored.rgb_hex() == "#AA55FF"
        assert ctrl.phase == "reverted"
        assert fake.calls[-1][0] == "restore_state"
        assert fake.calls[-1][1]["luminance"] == 45

    asyncio.run(_run())


def test_config_persists_and_redacts_meross_key(tmp_path: Path) -> None:
    cfg = BridgeConfig(
        meross_light=MerossLightConfig(
            enabled=True,
            host="192.168.50.117",
            key="super-secret-meross-key",
            mode="hr",
            ftp=240,
            max_hr=190,
            saved_state=MerossLightState(
                onoff=1,
                temperature=25,
                luminance=40,
                capacity=CAPACITY_TEMP_LUMINANCE,
            ).to_dict(),
        )
    )
    path = tmp_path / "wattbridge.json"
    save_config(cfg, path)
    loaded = load_config(path)
    assert loaded.meross_light.key == "super-secret-meross-key"
    assert loaded.meross_light.mode == "hr"
    assert loaded.meross_light.saved_state is not None

    redacted = loaded.to_dict(redact_secrets=True)
    assert redacted["meross_light"]["key"] == ""
    assert redacted["meross_light"]["has_key"] is True


def test_web_api_lights_endpoints_and_redaction(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg_path = tmp_path / "wattbridge.json"
        cfg = BridgeConfig()
        hub = BleHub([])
        dircon = DirConServer(hub, advertise_ip="127.0.0.1")
        web_bridge = WattBridgeWebApp(
            config_path=cfg_path,
            config=cfg,
            hub=hub,
            dircon=dircon,
            enable_http_mdns=False,
        )
        fake = FakeMerossClient(MerossLightState(onoff=0, model="msl320cpr"))
        web_bridge.lights._client_factory = lambda _h, _k: fake  # type: ignore[assignment]

        app = web_bridge.create_web_app()
        async with TestClient(TestServer(app)) as client:
            resp = await client.put(
                "/api/lights",
                json={
                    "enabled": True,
                    "host": "192.168.50.117",
                    "key": "my-local-key",
                    "mode": "power",
                    "ftp": 235,
                },
            )
            assert resp.status == 200
            data = await resp.json()
            assert data["lights"]["configured"] is True
            assert data["lights"]["has_key"] is True
            assert data["config"]["meross_light"]["key"] == ""

            # Probe captures baseline state (Off), then revert succeeds.
            probe_resp = await client.post("/api/lights/probe")
            assert probe_resp.status == 200
            probe_data = await probe_resp.json()
            assert probe_data["status"]["lights"]["has_saved_state"] is True
            assert probe_data["status"]["lights"]["saved_state_summary"] == "Off"

            revert_resp = await client.post("/api/lights/revert")
            assert revert_resp.status == 200
            revert_data = await revert_resp.json()
            assert revert_data["lights"]["phase"] == "reverted"

    asyncio.run(_run())
