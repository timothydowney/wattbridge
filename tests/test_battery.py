import asyncio
from dataclasses import dataclass
from typing import Any

from wattbridge.ble_hub import (
    BATTERY_LEVEL_CHAR_UUID,
    BATTERY_SERVICE_UUID,
    BleHub,
    TargetDeviceConfig,
    parse_battery_level,
)


@dataclass
class _FakeChar:
    uuid: str
    properties: list[str]


@dataclass
class _FakeService:
    uuid: str
    characteristics: list[_FakeChar]


class _FakeBleakClient:
    def __init__(self, services: list[_FakeService], values: dict[str, bytes]) -> None:
        self.services = services
        self._values = values
        self.is_connected = True

    async def read_gatt_char(self, char_specifier: Any) -> bytearray:
        uuid = char_specifier.uuid if hasattr(char_specifier, "uuid") else str(char_specifier)
        return bytearray(self._values[uuid.lower()])


def test_parse_battery_level_bounds() -> None:
    assert parse_battery_level(b"\x00") == 0
    assert parse_battery_level(b"\x5a") == 90
    assert parse_battery_level(b"\x64") == 100
    assert parse_battery_level(b"") is None
    assert parse_battery_level(b"\x65") is None
    assert parse_battery_level(b"\xff") is None


def test_ble_hub_reads_battery_independently_for_multiple_devices() -> None:
    async def _run() -> None:
        hub = BleHub(
            [
                TargetDeviceConfig(role="trainer", address="AA:BB:CC:DD:EE:01", display_name="Power Meter"),
                TargetDeviceConfig(role="hrm", address="AA:BB:CC:DD:EE:02", display_name="Polar H10"),
                TargetDeviceConfig(role="extra1", address="AA:BB:CC:DD:EE:03", display_name="EPIX PRO -"),
            ]
        )

        # Device 1 & 2 both expose 0x180F / 0x2A19; Device 3 exposes only 0x180D (like Epix Pro).
        d1 = hub._devices["trainer:AA:BB:CC:DD:EE:01"]
        d2 = hub._devices["hrm:AA:BB:CC:DD:EE:02"]
        d3 = hub._devices["extra1:AA:BB:CC:DD:EE:03"]

        d1.client = _FakeBleakClient(  # type: ignore[assignment]
            [_FakeService(BATTERY_SERVICE_UUID, [_FakeChar(BATTERY_LEVEL_CHAR_UUID, ["read"])])],
            {BATTERY_LEVEL_CHAR_UUID: bytes([84])},
        )
        d1.status = "connected"

        d2.client = _FakeBleakClient(  # type: ignore[assignment]
            [_FakeService(BATTERY_SERVICE_UUID, [_FakeChar(BATTERY_LEVEL_CHAR_UUID, ["read", "notify"])])],
            {BATTERY_LEVEL_CHAR_UUID: bytes([37])},
        )
        d2.status = "connected"

        d3.client = _FakeBleakClient(  # type: ignore[assignment]
            [
                _FakeService(
                    "0000180d-0000-1000-8000-00805f9b34fb",
                    [_FakeChar("00002a37-0000-1000-8000-00805f9b34fb", ["notify"])],
                )
            ],
            {},
        )
        d3.status = "connected"

        await hub._rebuild_gatt_table()
        assert await hub._read_device_battery(d1) == 84
        assert await hub._read_device_battery(d2) == 37
        assert await hub._read_device_battery(d3) is None

        snap = hub.status_snapshot()
        by_role = {d["role"]: d for d in snap["devices"]}
        assert by_role["trainer"]["battery_level"] == 84
        assert by_role["trainer"]["battery_updated_at"] is not None
        assert by_role["hrm"]["battery_level"] == 37
        assert by_role["hrm"]["battery_updated_at"] is not None
        assert by_role["extra1"]["battery_level"] is None
        assert by_role["extra1"]["battery_updated_at"] is None

        # Passive update via DirCon read_characteristic on 0x2A19 refreshes device 1 (virtual GATT owner).
        d1.client._values[BATTERY_LEVEL_CHAR_UUID] = bytes([81])  # type: ignore[attr-defined]
        raw = await hub.read_characteristic(BATTERY_LEVEL_CHAR_UUID)
        assert raw == bytes([81])
        assert d1.battery_level == 81

    asyncio.run(_run())
