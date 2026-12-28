"""Tests for optional Raspberry Pi 4-LED GPIO status panel."""

from __future__ import annotations

import asyncio
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from wattbridge.ble_hub import BleHub
from wattbridge.config import BridgeConfig, GpioLedConfig, load_config, save_config
from wattbridge.dircon_server import DirConServer
from wattbridge.gpio_leds import GpioLedController, compute_led_modes
from wattbridge.web_server import WattBridgeWebApp


class FakeLed:
    def __init__(self, pin: int) -> None:
        self.pin = pin
        self.is_lit = False
        self.closed = False
        self.events: list[str] = []

    def on(self) -> None:
        self.is_lit = True
        self.events.append("on")

    def off(self) -> None:
        self.is_lit = False
        self.events.append("off")

    def close(self) -> None:
        self.closed = True


def test_compute_led_modes() -> None:
    hub_snap = {
        "devices": [
            {"role": "trainer", "status": "connected"},
            {"role": "hrm", "status": "searching"},
        ]
    }
    dircon_waiting = {"running": True, "clients": []}
    modes = compute_led_modes(hub_snap, dircon_waiting)
    assert modes == {"server": "on", "trainer": "on", "hrm": "blink", "zwift": "blink"}

    dircon_paired = {"running": True, "clients": [{"peer_ip": "192.168.50.137"}]}
    modes2 = compute_led_modes({"devices": []}, dircon_paired)
    assert modes2 == {"server": "on", "trainer": "off", "hrm": "off", "zwift": "on"}


def test_gpio_controller_blink_test_and_clean_shutdown() -> None:
    async def _run() -> None:
        created: dict[int, FakeLed] = {}

        def _factory(pin: int) -> FakeLed:
            led = FakeLed(pin)
            created[pin] = led
            return led

        cfg = GpioLedConfig(enabled=True, server_pin=17, trainer_pin=27, hrm_pin=22, zwift_pin=23)
        ctrl = GpioLedController(cfg, led_factory=_factory)
        assert ctrl.available is True
        assert set(created.keys()) == {17, 27, 22, 23}

        hub_snap = {"devices": [{"role": "trainer", "status": "connected"}, {"role": "hrm", "status": "searching"}]}
        dircon_snap = {"running": True, "clients": []}

        # Two consecutive ticks toggle blinking LEDs while keeping solid LEDs lit.
        ctrl.tick(hub_snap, dircon_snap)
        assert created[17].is_lit is True
        assert created[27].is_lit is True
        first_hrm = created[22].is_lit
        ctrl.tick(hub_snap, dircon_snap)
        assert created[22].is_lit is (not first_hrm)

        # Blink test touches all 4 LEDs and leaves no error.
        await ctrl.blink_test()
        assert all("on" in led.events for led in created.values())

        # Clean shutdown turns all 4 LEDs off and closes them.
        ctrl.close()
        assert all((not led.is_lit and led.closed) for led in created.values())

    asyncio.run(_run())


def test_gpio_config_roundtrip_and_duplicate_pin_guard(tmp_path: Path) -> None:
    cfg = BridgeConfig(gpio_leds=GpioLedConfig(enabled=True, server_pin=5, trainer_pin=6, hrm_pin=13, zwift_pin=19))
    path = tmp_path / "wattbridge.json"
    save_config(cfg, path)
    loaded = load_config(path)
    assert loaded.gpio_leds.enabled is True
    assert loaded.gpio_leds.server_pin == 5
    assert loaded.gpio_leds.zwift_pin == 19

    # Duplicate pin detection
    bad_ctrl = GpioLedController(
        GpioLedConfig(enabled=True, server_pin=17, trainer_pin=17, hrm_pin=22, zwift_pin=23),
        led_factory=FakeLed,
    )
    assert bad_ctrl.available is False
    assert bad_ctrl.last_error is not None and "unique" in bad_ctrl.last_error.lower()


def test_web_api_gpio_endpoints(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg_path = tmp_path / "wattbridge.json"
        hub = BleHub([])
        dircon = DirConServer(hub, advertise_ip="127.0.0.1")
        bridge = WattBridgeWebApp(
            config_path=cfg_path,
            config=BridgeConfig(advertise_ip="127.0.0.1"),
            hub=hub,
            dircon=dircon,
            enable_http_mdns=False,
        )
        bridge.gpio_leds._led_factory = FakeLed

        async with TestClient(TestServer(bridge.create_web_app())) as client:
            r = await client.put(
                "/api/gpio",
                json={"enabled": True, "server_pin": 17, "trainer_pin": 27, "hrm_pin": 22, "zwift_pin": 23},
            )
            assert r.status == 200
            data = await r.json()
            assert data["gpio_leds"]["enabled"] is True
            assert data["gpio_leds"]["available"] is True

            r_test = await client.post("/api/gpio/test")
            assert r_test.status == 200

    asyncio.run(_run())
