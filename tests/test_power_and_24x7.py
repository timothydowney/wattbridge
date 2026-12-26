import asyncio
import sys
from typing import Any

from wattbridge.ble_hub import HEART_RATE_MEASUREMENT_CHAR_UUID, BleHub, TargetDeviceConfig
from wattbridge.power import prevent_system_sleep


def test_prevent_system_sleep_disabled() -> None:
    with prevent_system_sleep(enabled=False) as active:
        assert active is False


def test_prevent_system_sleep_platform_behavior() -> None:
    with prevent_system_sleep(enabled=True) as active:
        if sys.platform == "win32":
            assert active is True
        else:
            assert active is False


def test_ble_hub_adv_cache_pruning() -> None:
    hub = BleHub([])
    hub._adv_cache["aa:bb:cc:dd:ee:01"] = (object(), -70, "Stale Phone", 100.0)  # type: ignore[assignment]
    hub._adv_cache["aa:bb:cc:dd:ee:02"] = (object(), -55, "Fresh Watch", 120.0)  # type: ignore[assignment]

    # TTL is 12s -> at now=125.0, cutoff is 113.0 (100.0 evicted, 120.0 retained)
    hub._prune_adv_cache(now=125.0)
    assert "aa:bb:cc:dd:ee:01" not in hub._adv_cache
    assert "aa:bb:cc:dd:ee:02" in hub._adv_cache


def test_heart_rate_keep_alive_subscription_stays_active_without_dircon_clients() -> None:
    started: list[str] = []
    stopped: list[str] = []

    class _FakeClient:
        is_connected = True

        async def start_notify(self, char_uuid: str, _cb: Any) -> None:
            started.append(char_uuid)

        async def stop_notify(self, char_uuid: str) -> None:
            stopped.append(char_uuid)

    async def _run() -> None:
        hub = BleHub([TargetDeviceConfig(role="hrm", address="38:F9:F5:3E:78:88", display_name="EPIX PRO -")])
        dev = hub._devices["hrm:38:F9:F5:3E:78:88"]
        dev.client = _FakeClient()  # type: ignore[assignment]

        # Even with 0 downstream subscribers, _sync_ble_notify keeps 0x2A37 enabled.
        await hub._sync_ble_notify(dev.device_id, HEART_RATE_MEASUREMENT_CHAR_UUID)
        assert started == [HEART_RATE_MEASUREMENT_CHAR_UUID]
        assert stopped == []
        assert HEART_RATE_MEASUREMENT_CHAR_UUID in dev.active_ble_notifies

        # Calling again when downstream disconnects must NOT stop_notify on 0x2A37.
        await hub._sync_ble_notify(dev.device_id, HEART_RATE_MEASUREMENT_CHAR_UUID)
        assert started == [HEART_RATE_MEASUREMENT_CHAR_UUID]
        assert stopped == []

    asyncio.run(_run())
