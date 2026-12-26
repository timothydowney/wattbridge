import sys

from wattbridge.ble_hub import BleHub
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
