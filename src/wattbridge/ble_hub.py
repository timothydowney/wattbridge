"""Async BLE Central hub that connects to multiple cycling peripherals and
presents a unified virtual GATT table, live telemetry, and runtime diagnostics
for the DirCon server and Web UI.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice

from wattbridge.dircon_protocol import ble_properties_to_dircon
from wattbridge.scanner import describe_service, normalize_uuid, short_uuid
from wattbridge.telemetry import TelemetryTracker

logger = logging.getLogger(__name__)

# Services to exclude from the proxied virtual GATT table by default.
EXCLUDED_SERVICES: set[str] = {
    "00001800-0000-1000-8000-00805f9b34fb",  # Generic Access
    "00001801-0000-1000-8000-00805f9b34fb",  # Generic Attribute
    "0000fe59-0000-1000-8000-00805f9b34fb",  # Nordic Secure DFU
}

# Core fitness/Zwift/Tacx services proxied by default.
DEFAULT_ALLOWED_SERVICES: set[str] = {
    "0000180a-0000-1000-8000-00805f9b34fb",  # Device Information
    "0000180d-0000-1000-8000-00805f9b34fb",  # Heart Rate Service
    "0000180f-0000-1000-8000-00805f9b34fb",  # Battery Service
    "00001816-0000-1000-8000-00805f9b34fb",  # Cycling Speed & Cadence
    "00001818-0000-1000-8000-00805f9b34fb",  # Cycling Power Service
    "00001826-0000-1000-8000-00805f9b34fb",  # Fitness Machine Service (FTMS)
    "0000fc82-0000-1000-8000-00805f9b34fb",  # Zwift Virtual Shifting (0xFC82)
    "00000001-19ca-4651-86e5-fa29dcdd09d1",  # Zwift Legacy Service
    "6e40fec1-b5a3-f393-e0a9-e50e24dcca9e",  # Tacx FE-C over BLE
    "fe031000-17d0-470a-8798-4ad3e1c1f35b",  # Garmin/Tacx Alpine Steering & Control
    "fe03a000-17d0-470a-8798-4ad3e1c1f35b",  # Garmin/Tacx Proprietary Trainer/Accessory
    "347b0001-7635-408b-8918-8ff3949ce592",  # Elite Sterzo Steering
}

BATTERY_SERVICE_UUID = "0000180f-0000-1000-8000-00805f9b34fb"
BATTERY_LEVEL_CHAR_UUID = "00002a19-0000-1000-8000-00805f9b34fb"
HEART_RATE_MEASUREMENT_CHAR_UUID = "00002a37-0000-1000-8000-00805f9b34fb"
CSC_MEASUREMENT_CHAR_UUID = "00002a5b-0000-1000-8000-00805f9b34fb"
CYCLING_POWER_MEASUREMENT_CHAR_UUID = "00002a63-0000-1000-8000-00805f9b34fb"
FTMS_INDOOR_BIKE_CHAR_UUID = "00002ad2-0000-1000-8000-00805f9b34fb"

# Read-only telemetry characteristics to subscribe to immediately upon BLE connect,
# even before a DirCon client (Zwift) connects:
# - Keeps Garmin watches (e.g. Epix Pro) from dropping idle BLE HR links after ~60s.
# - Populates live Watts, RPM, and BPM in the WattBridge Web UI right away.
# Control/handshake characteristics (e.g. 0xFC82, Tacx FE-C) remain strictly driven by Zwift.
KEEP_ALIVE_NOTIFY_CHARS: set[str] = {
    HEART_RATE_MEASUREMENT_CHAR_UUID,
    CSC_MEASUREMENT_CHAR_UUID,
    CYCLING_POWER_MEASUREMENT_CHAR_UUID,
    FTMS_INDOOR_BIKE_CHAR_UUID,
}

NotificationCallback = Callable[[str, bytes], Awaitable[None] | None]


def parse_battery_level(data: bytes | bytearray) -> int | None:
    """Parse standard Bluetooth SIG Battery Level (0x2A19) uint8 percentage (0-100)."""
    if not data:
        return None
    level = int(data[0])
    if 0 <= level <= 100:
        return level
    return None


@dataclass(frozen=True)
class TargetDeviceConfig:
    """Configuration for a single upstream BLE device to bridge."""

    role: str  # e.g. "trainer", "hrm", "extra1"
    address: str | None = None
    name_contains: str | None = None
    display_name: str = ""
    last_rssi: int | None = None
    required: bool = False


@dataclass
class VirtualCharacteristic:
    uuid: str
    service_uuid: str
    device_id: str
    properties: list[str]
    dircon_properties: int


@dataclass
class VirtualService:
    uuid: str
    device_id: str
    characteristics: list[VirtualCharacteristic] = field(default_factory=list)


@dataclass
class UpstreamDeviceState:
    device_id: str
    config: TargetDeviceConfig
    resolved_address: str | None = None
    resolved_name: str = ""
    rssi: int | None = None
    rssi_updated_at: str | None = None
    battery_level: int | None = None
    battery_updated_at: str | None = None
    status: str = "disconnected"  # disconnected | searching | connecting | connected
    last_error: str | None = None
    connected_at: str | None = None
    connected_monotonic: float | None = None
    reconnect_count: int = 0
    has_connected_once: bool = False
    services: list[str] = field(default_factory=list)
    notifications_forwarded: int = 0
    last_notification_monotonic: float | None = None
    recent_notify_times: deque[float] = field(default_factory=lambda: deque(maxlen=256))
    client: BleakClient | None = None
    active_ble_notifies: set[str] = field(default_factory=set)
    reconnect_event: asyncio.Event | None = None


class BleHub:
    """Manages connections to upstream BLE peripherals and exposes a merged GATT view."""

    def __init__(
        self,
        targets: list[TargetDeviceConfig],
        *,
        include_all_services: bool = False,
        reconnect_interval_s: float = 5.0,
        max_idle_backoff_s: float = 15.0,
        connect_timeout_s: float = 15.0,
        battery_poll_interval_s: float = 300.0,
        on_gatt_changed: Callable[[], Awaitable[None] | None] | None = None,
    ) -> None:
        self.targets = list(targets)
        self.include_all_services = include_all_services
        self.reconnect_interval_s = reconnect_interval_s
        self.max_idle_backoff_s = max(reconnect_interval_s, max_idle_backoff_s)
        self.connect_timeout_s = connect_timeout_s
        self.battery_poll_interval_s = battery_poll_interval_s
        self._on_gatt_changed = on_gatt_changed
        self.telemetry = TelemetryTracker()

        self._devices: dict[str, UpstreamDeviceState] = {}
        self._device_tasks: dict[str, asyncio.Task[None]] = {}
        for cfg in targets:
            dev = self._make_device_state(cfg)
            self._devices[dev.device_id] = dev

        # Merged GATT routing tables (ordered by target priority).
        self._services: dict[str, VirtualService] = {}
        self._char_to_device: dict[str, VirtualCharacteristic] = {}

        # Downstream notification subscribers: char_uuid -> set of callbacks.
        self._subscribers: dict[str, set[NotificationCallback]] = {}
        self._running = False
        self._gatt_lock = asyncio.Lock()
        # Serializes BLE scan + connect operations to prevent WinRT/BlueZ radio collisions.
        self.ble_op_lock = asyncio.Lock()
        # Fresh advertisement cache: lower_mac -> (BLEDevice, rssi, name, monotonic_ts)
        self._adv_cache: dict[str, tuple[BLEDevice, int | None, str, float]] = {}
        self._adv_cache_ttl_s = 12.0

    @staticmethod
    def _make_device_id(cfg: TargetDeviceConfig) -> str:
        addr_part = (cfg.address or cfg.name_contains or "any").upper()
        return f"{cfg.role}:{addr_part}"

    def _make_device_state(self, cfg: TargetDeviceConfig) -> UpstreamDeviceState:
        return UpstreamDeviceState(
            device_id=self._make_device_id(cfg),
            config=cfg,
            resolved_address=cfg.address,
            resolved_name=cfg.display_name or "",
            rssi=cfg.last_rssi,
            rssi_updated_at=datetime.now(timezone.utc).isoformat() if cfg.last_rssi is not None else None,
        )

    async def start(self, wait_for_required_s: float = 20.0) -> None:
        """Start background connection loops for all configured target devices."""
        self._running = True
        for dev in self._devices.values():
            self._spawn_device_task(dev)

        required_devs = [d for d in self._devices.values() if d.config.required]
        if required_devs and wait_for_required_s > 0:
            deadline = asyncio.get_running_loop().time() + wait_for_required_s
            while asyncio.get_running_loop().time() < deadline:
                if all(d.status == "connected" for d in required_devs):
                    break
                await asyncio.sleep(0.25)

    def _spawn_device_task(self, dev: UpstreamDeviceState) -> None:
        if dev.device_id in self._device_tasks and not self._device_tasks[dev.device_id].done():
            return
        task = asyncio.create_task(self._device_loop(dev), name=f"ble-{dev.device_id}")
        self._device_tasks[dev.device_id] = task

    async def stop(self) -> None:
        """Disconnect all upstream BLE devices and stop reconnect tasks."""
        self._running = False
        tasks = list(self._device_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._device_tasks.clear()

        for dev in self._devices.values():
            if dev.client and dev.client.is_connected:
                try:
                    await dev.client.disconnect()
                except Exception:
                    logger.debug("Ignoring disconnect error for %s", dev.device_id, exc_info=True)
            dev.client = None
            dev.status = "disconnected"
            dev.connected_monotonic = None
            dev.active_ble_notifies.clear()

    async def set_targets(self, new_targets: list[TargetDeviceConfig]) -> None:
        """Hot-update upstream BLE target devices without stopping unchanged connections."""
        self.targets = list(new_targets)
        desired_ids = [self._make_device_id(cfg) for cfg in new_targets]
        desired_set = set(desired_ids)

        # Remove devices no longer in target list.
        to_remove = [dev_id for dev_id in list(self._devices.keys()) if dev_id not in desired_set]
        for dev_id in to_remove:
            task = self._device_tasks.pop(dev_id, None)
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            dev = self._devices.pop(dev_id, None)
            if dev is not None and dev.client is not None and dev.client.is_connected:
                try:
                    await dev.client.disconnect()
                except Exception:
                    pass

        # Rebuild ordered device dict preserving active connections for unchanged targets.
        reordered: dict[str, UpstreamDeviceState] = {}
        added: list[UpstreamDeviceState] = []
        for cfg in new_targets:
            dev_id = self._make_device_id(cfg)
            existing = self._devices.get(dev_id)
            if existing is not None:
                existing.config = cfg
                if cfg.display_name and not existing.resolved_name:
                    existing.resolved_name = cfg.display_name
                if cfg.last_rssi is not None:
                    existing.rssi = cfg.last_rssi
                    existing.rssi_updated_at = datetime.now(timezone.utc).isoformat()
                reordered[dev_id] = existing
            else:
                dev = self._make_device_state(cfg)
                reordered[dev_id] = dev
                added.append(dev)
        self._devices = reordered

        if self._running:
            for dev in added:
                self._spawn_device_task(dev)

        await self._rebuild_gatt_table()

    async def reconnect_role(self, role: str) -> bool:
        """Force an immediate disconnect/reconnect cycle for matching role device(s)."""
        matched = [d for d in self._devices.values() if d.config.role == role]
        if not matched:
            return False
        for dev in matched:
            if dev.reconnect_event is not None:
                dev.reconnect_event.set()
            if dev.client is not None and dev.client.is_connected:
                try:
                    await dev.client.disconnect()
                except Exception:
                    logger.debug("Ignoring forced disconnect error for %s", dev.device_id, exc_info=True)
        return True

    def update_rssi(self, address: str, rssi: int | None, name: str | None = None) -> None:
        """Update cached RSSI (and optional name) for any configured device matching MAC."""
        if rssi is None:
            return
        addr_l = address.lower()
        now_iso = datetime.now(timezone.utc).isoformat()
        for dev in self._devices.values():
            if dev.resolved_address and dev.resolved_address.lower() == addr_l:
                dev.rssi = rssi
                dev.rssi_updated_at = now_iso
                if name and not dev.resolved_name:
                    dev.resolved_name = name

    def get_service_uuids(self) -> list[str]:
        return list(self._services.keys())

    def get_service(self, service_uuid: str) -> VirtualService | None:
        return self._services.get(normalize_uuid(service_uuid))

    def get_characteristic(self, char_uuid: str) -> VirtualCharacteristic | None:
        return self._char_to_device.get(normalize_uuid(char_uuid))

    def status_snapshot(self, *, now: float | None = None) -> dict[str, Any]:
        """Return a JSON-serializable status snapshot for CLI diagnostics & Web UI."""
        ts = time.monotonic() if now is None else now
        subscribed_chars = sorted(cu for cu, subs in self._subscribers.items() if subs)
        subscribed_service_set = {
            self._char_to_device[cu].service_uuid
            for cu in subscribed_chars
            if cu in self._char_to_device
        }

        devices_out: list[dict[str, Any]] = []
        for d in self._devices.values():
            # Compute recent notification rate over the last 5 seconds.
            cutoff = ts - 5.0
            recent_count = sum(1 for t in d.recent_notify_times if t >= cutoff)
            rate_hz = round(recent_count / 5.0, 1)
            uptime_s = (
                round(max(0.0, ts - d.connected_monotonic), 1)
                if d.status == "connected" and d.connected_monotonic is not None
                else None
            )
            last_data_age_s = (
                round(max(0.0, ts - d.last_notification_monotonic), 2)
                if d.last_notification_monotonic is not None
                else None
            )
            devices_out.append(
                {
                    "id": d.device_id,
                    "role": d.config.role,
                    "address": d.resolved_address,
                    "name": d.resolved_name or d.config.display_name,
                    "status": d.status,
                    "rssi": d.rssi,
                    "rssi_updated_at": d.rssi_updated_at,
                    "battery_level": d.battery_level,
                    "battery_updated_at": d.battery_updated_at,
                    "connected_at": d.connected_at,
                    "uptime_s": uptime_s,
                    "reconnect_count": d.reconnect_count,
                    "last_error": d.last_error,
                    "services": [
                        {
                            "uuid": su,
                            "short_uuid": short_uuid(su),
                            "label": describe_service(su),
                            "subscribed": su in subscribed_service_set,
                        }
                        for su in d.services
                    ],
                    "notifications_forwarded": d.notifications_forwarded,
                    "notifications_per_sec": rate_hz,
                    "last_data_age_s": last_data_age_s,
                }
            )

        return {
            "services": list(self._services.keys()),
            "subscribed_characteristics": subscribed_chars,
            "telemetry": self.telemetry.snapshot(now=ts),
            "devices": devices_out,
        }

    async def read_characteristic(self, char_uuid: str) -> bytes:
        cu = normalize_uuid(char_uuid)
        vchar = self._char_to_device.get(cu)
        if vchar is None:
            raise KeyError(f"Characteristic not found: {cu}")
        dev = self._devices[vchar.device_id]
        if dev.client is None or not dev.client.is_connected:
            raise ConnectionError(f"Upstream device {dev.device_id} not connected")
        raw = await dev.client.read_gatt_char(cu)
        payload = bytes(raw)
        if cu == BATTERY_LEVEL_CHAR_UUID:
            self._update_device_battery(dev, payload)
        return payload

    async def write_characteristic(self, char_uuid: str, data: bytes) -> None:
        cu = normalize_uuid(char_uuid)
        vchar = self._char_to_device.get(cu)
        if vchar is None:
            raise KeyError(f"Characteristic not found: {cu}")
        dev = self._devices[vchar.device_id]
        if dev.client is None or not dev.client.is_connected:
            raise ConnectionError(f"Upstream device {dev.device_id} not connected")

        # Crucial for devices like Tacx Neo 2T 0xFC82 where char 00000003 ONLY supports
        # write-without-response (WinRT errors if response=True is forced).
        use_response = "write" in vchar.properties
        await dev.client.write_gatt_char(cu, data, response=use_response)
        self.telemetry.ingest_write(cu)

    async def set_notification_subscription(
        self,
        char_uuid: str,
        callback: NotificationCallback,
        enabled: bool,
    ) -> None:
        cu = normalize_uuid(char_uuid)
        vchar = self._char_to_device.get(cu)
        if vchar is None:
            raise KeyError(f"Characteristic not found: {cu}")
        if not (vchar.dircon_properties & 0x04):
            raise PermissionError(f"Characteristic {cu} does not support notify/indicate")

        subs = self._subscribers.setdefault(cu, set())
        if enabled:
            subs.add(callback)
        else:
            subs.discard(callback)

        await self._sync_ble_notify(vchar.device_id, cu)

    async def remove_subscriber(self, callback: NotificationCallback) -> None:
        """Remove a disconnected downstream client callback from all subscriptions."""
        affected: list[tuple[str, str]] = []
        for cu, subs in list(self._subscribers.items()):
            if callback in subs:
                subs.discard(callback)
                vchar = self._char_to_device.get(cu)
                if vchar is not None:
                    affected.append((vchar.device_id, cu))
        for dev_id, cu in affected:
            await self._sync_ble_notify(dev_id, cu)

    async def _sync_ble_notify(self, dev_id: str, char_uuid: str) -> None:
        dev = self._devices.get(dev_id)
        if dev is None or dev.client is None or not dev.client.is_connected:
            return
        want = bool(self._subscribers.get(char_uuid)) or (char_uuid in KEEP_ALIVE_NOTIFY_CHARS)
        have = char_uuid in dev.active_ble_notifies

        if want and not have:
            def _handler(_sender: Any, data: bytearray) -> None:
                now = time.monotonic()
                payload = bytes(data)
                dev.notifications_forwarded += 1
                dev.last_notification_monotonic = now
                dev.recent_notify_times.append(now)
                if char_uuid == BATTERY_LEVEL_CHAR_UUID:
                    self._update_device_battery(dev, payload)
                self.telemetry.ingest_notification(char_uuid, payload, now=now)
                self._dispatch_notification(char_uuid, payload)

            await dev.client.start_notify(char_uuid, _handler)
            dev.active_ble_notifies.add(char_uuid)
            logger.debug("[%s] Enabled BLE notify/indicate on %s", dev_id, char_uuid)
        elif not want and have:
            try:
                await dev.client.stop_notify(char_uuid)
            except Exception:
                logger.debug("[%s] stop_notify failed for %s", dev_id, char_uuid, exc_info=True)
            dev.active_ble_notifies.discard(char_uuid)
            logger.debug("[%s] Disabled BLE notify/indicate on %s", dev_id, char_uuid)

    def _dispatch_notification(self, char_uuid: str, payload: bytes) -> None:
        subs = list(self._subscribers.get(char_uuid, ()))
        if not subs:
            return
        loop = asyncio.get_running_loop()
        for cb in subs:
            res = cb(char_uuid, payload)
            if asyncio.iscoroutine(res):
                loop.create_task(res)

    def _update_device_battery(self, dev: UpstreamDeviceState, payload: bytes | bytearray) -> int | None:
        """Update cached battery percentage on a device from a raw 0x2A19 payload."""
        level = parse_battery_level(payload)
        if level is not None:
            dev.battery_level = level
            dev.battery_updated_at = datetime.now(timezone.utc).isoformat()
        return level

    @staticmethod
    def _find_readable_battery_char(client: BleakClient) -> Any | None:
        """Return the readable 0x2A19 characteristic on this client if present."""
        for svc in client.services:
            if normalize_uuid(svc.uuid) != BATTERY_SERVICE_UUID:
                continue
            for ch in svc.characteristics:
                if normalize_uuid(ch.uuid) == BATTERY_LEVEL_CHAR_UUID and "read" in ch.properties:
                    return ch
        return None

    async def _read_device_battery(self, dev: UpstreamDeviceState) -> int | None:
        """Read standard BLE Battery Level (0x2A19) directly from an upstream device if supported."""
        if dev.client is None or not dev.client.is_connected:
            return None
        char = self._find_readable_battery_char(dev.client)
        if char is None:
            return None
        try:
            raw = await dev.client.read_gatt_char(char)
            level = self._update_device_battery(dev, bytes(raw))
            if level is not None:
                logger.debug("[%s] Battery level: %d%%", dev.device_id, level)
            return level
        except Exception as exc:
            logger.debug("[%s] Failed to read battery level: %s", dev.device_id, self._format_exc(exc))
            return None

    def _prune_adv_cache(self, now: float) -> None:
        """Evict expired BLE advertisements so 24/7 operation stays bounded in memory."""
        cutoff = now - self._adv_cache_ttl_s
        expired = [addr for addr, entry in self._adv_cache.items() if entry[3] < cutoff]
        for addr in expired:
            self._adv_cache.pop(addr, None)

    async def _discover_device(self, dev: UpstreamDeviceState) -> tuple[BLEDevice | None, str | None]:
        """Find a fresh BLEDevice handle (updating RSSI & name) before connecting."""
        target_addr = (dev.config.address or "").lower()
        target_name = (dev.config.name_contains or "").lower()
        now = time.monotonic()
        self._prune_adv_cache(now)

        # Check fresh advertisement cache first (e.g., populated by another device's scan).
        if target_addr and target_addr in self._adv_cache:
            ble_dev, rssi, name, _seen_at = self._adv_cache[target_addr]
            dev.resolved_address = ble_dev.address
            if name:
                dev.resolved_name = name
            if rssi is not None:
                dev.rssi = rssi
                dev.rssi_updated_at = datetime.now(timezone.utc).isoformat()
            return ble_dev, ble_dev.address

        async with self.ble_op_lock:
            # Re-check cache after acquiring lock in case a concurrent scan just populated it.
            now = time.monotonic()
            self._prune_adv_cache(now)
            if target_addr and target_addr in self._adv_cache:
                ble_dev, rssi, name, _seen_at = self._adv_cache[target_addr]
                dev.resolved_address = ble_dev.address
                if name:
                    dev.resolved_name = name
                if rssi is not None:
                    dev.rssi = rssi
                    dev.rssi_updated_at = datetime.now(timezone.utc).isoformat()
                return ble_dev, ble_dev.address

            found = await asyncio.wait_for(
                BleakScanner.discover(timeout=5.0, return_adv=True),
                timeout=12.0,
            )
            seen_ts = time.monotonic()
            now_iso = datetime.now(timezone.utc).isoformat()
            matched: tuple[BLEDevice, str] | None = None

            self._prune_adv_cache(seen_ts)
            for address, (ble_dev, adv) in found.items():
                name = adv.local_name or ble_dev.name or ""
                addr_l = address.lower()
                self._adv_cache[addr_l] = (ble_dev, adv.rssi, name, seen_ts)
                # Refresh RSSI for any configured device seen during this scan.
                self.update_rssi(address, adv.rssi, name)

                if target_addr and addr_l == target_addr:
                    matched = (ble_dev, address)
                elif not target_addr and target_name and name and target_name in name.lower():
                    matched = (ble_dev, address)

            if matched is not None:
                ble_dev, address = matched
                _, rssi, name, _ = self._adv_cache[address.lower()]
                dev.resolved_address = address
                if name:
                    dev.resolved_name = name
                if rssi is not None:
                    dev.rssi = rssi
                    dev.rssi_updated_at = now_iso
                return ble_dev, address

        return None, None

    @staticmethod
    def _format_exc(exc: Exception) -> str:
        msg = str(exc).strip()
        return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__

    async def _device_loop(self, dev: UpstreamDeviceState) -> None:
        idle_misses = 0
        while self._running:
            disconnected_event = asyncio.Event()
            dev.reconnect_event = disconnected_event
            try:
                dev.status = "searching"
                ble_dev, addr = await self._discover_device(dev)
                if ble_dev is None or not addr:
                    # Gentle adaptive backoff while watch/trainer is asleep (e.g. 5s -> 10s -> 15s cap).
                    idle_misses += 1
                    wait_s = min(self.reconnect_interval_s * idle_misses, self.max_idle_backoff_s)
                    logger.debug(
                        "[%s] Device %s not advertising yet; retrying in %.1fs",
                        dev.device_id,
                        dev.config.address or dev.config.name_contains,
                        wait_s,
                    )
                    # Wake immediately if user clicks Reconnect in Web UI.
                    try:
                        await asyncio.wait_for(disconnected_event.wait(), timeout=wait_s)
                        idle_misses = 0
                    except asyncio.TimeoutError:
                        pass
                    continue

                idle_misses = 0
                dev.status = "connecting"
                dev.resolved_address = addr
                logger.info("[%s] Connecting to BLE %s...", dev.device_id, addr)

                def _on_disconnect(
                    _client: BleakClient,
                    *,
                    _addr: str = addr,
                    _ev: asyncio.Event = disconnected_event,
                ) -> None:
                    logger.warning("[%s] BLE disconnected (%s)", dev.device_id, _addr)
                    _ev.set()

                async with self.ble_op_lock:
                    client = BleakClient(
                        ble_dev,
                        timeout=self.connect_timeout_s,
                        disconnected_callback=_on_disconnect,
                    )
                    # Hard timeout guard prevents WinRT/BlueZ connect() from ever hanging indefinitely.
                    await asyncio.wait_for(client.connect(), timeout=self.connect_timeout_s + 5.0)

                # Consume cached advertisement so next reconnect always waits for a fresh beacon.
                self._adv_cache.pop(addr.lower(), None)

                dev.client = client
                dev.status = "connected"
                dev.last_error = None
                dev.connected_at = datetime.now(timezone.utc).isoformat()
                dev.connected_monotonic = time.monotonic()
                if dev.has_connected_once:
                    dev.reconnect_count += 1
                dev.has_connected_once = True
                dev.active_ble_notifies.clear()

                # Populate device name from GAP 0x2A00 if not already known.
                if not dev.resolved_name:
                    try:
                        raw_name = await client.read_gatt_char("00002a00-0000-1000-8000-00805f9b34fb")
                        decoded_name = bytes(raw_name).decode("utf-8", errors="replace").strip("\x00").strip()
                        if decoded_name:
                            dev.resolved_name = decoded_name
                    except Exception:
                        pass

                await self._rebuild_gatt_table()
                has_battery_char = self._find_readable_battery_char(client) is not None
                if has_battery_char:
                    await self._read_device_battery(dev)
                logger.info(
                    "[%s] Connected to %s; proxying %d service(s): %s",
                    dev.device_id,
                    addr,
                    len(dev.services),
                    ", ".join(dev.services),
                )

                # Re-attach active downstream subscriptions AND keep-alive characteristics
                # (e.g. 0x2A37 Heart Rate so Garmin watches don't drop idle links after ~60s).
                chars_to_enable = {
                    cu for cu, subs in list(self._subscribers.items()) if subs
                } | set(KEEP_ALIVE_NOTIFY_CHARS)
                for cu in chars_to_enable:
                    vchar = self._char_to_device.get(cu)
                    if vchar and vchar.device_id == dev.device_id and (vchar.dircon_properties & 0x04):
                        try:
                            await self._sync_ble_notify(dev.device_id, cu)
                        except Exception as exc:
                            logger.warning(
                                "[%s] Failed to enable notify on %s: %s",
                                dev.device_id,
                                cu,
                                self._format_exc(exc),
                            )

                # Stay connected until disconnect or manual reconnect trigger,
                # refreshing Battery Level (0x2A19) periodically when supported.
                if has_battery_char and self.battery_poll_interval_s > 0:
                    while not disconnected_event.is_set() and self._running:
                        try:
                            await asyncio.wait_for(
                                disconnected_event.wait(),
                                timeout=self.battery_poll_interval_s,
                            )
                            break
                        except asyncio.TimeoutError:
                            await self._read_device_battery(dev)
                else:
                    await disconnected_event.wait()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                err_text = self._format_exc(exc)
                dev.last_error = err_text
                if dev.resolved_address:
                    self._adv_cache.pop(dev.resolved_address.lower(), None)
                logger.warning("[%s] Connection error: %s", dev.device_id, err_text)
            finally:
                if dev.client is not None:
                    try:
                        if dev.client.is_connected:
                            await dev.client.disconnect()
                    except Exception:
                        pass
                dev.client = None
                dev.active_ble_notifies.clear()
                dev.connected_monotonic = None
                dev.battery_level = None
                dev.battery_updated_at = None
                dev.services = []
                if self._running:
                    dev.status = "searching"
                    try:
                        await self._rebuild_gatt_table()
                    except Exception as exc:
                        logger.warning(
                            "[%s] Error rebuilding GATT table on cleanup: %s",
                            dev.device_id,
                            self._format_exc(exc),
                        )
                    await asyncio.sleep(self.reconnect_interval_s)
                else:
                    dev.status = "disconnected"

    def _service_allowed(self, service_uuid: str) -> bool:
        if service_uuid in EXCLUDED_SERVICES:
            return False
        if self.include_all_services:
            return True
        return service_uuid in DEFAULT_ALLOWED_SERVICES

    async def _rebuild_gatt_table(self) -> None:
        async with self._gatt_lock:
            new_services: dict[str, VirtualService] = {}
            new_chars: dict[str, VirtualCharacteristic] = {}

            for dev in self._devices.values():
                dev.services = []
                if dev.client is None or not dev.client.is_connected:
                    continue
                for svc in dev.client.services:
                    su = normalize_uuid(svc.uuid)
                    if not self._service_allowed(su):
                        continue
                    # First configured device (e.g. primary trainer) owns duplicate services like 0x180A.
                    if su in new_services:
                        continue
                    vsvc = VirtualService(uuid=su, device_id=dev.device_id)
                    for ch in svc.characteristics:
                        cu = normalize_uuid(ch.uuid)
                        if cu in new_chars:
                            continue
                        props = list(ch.properties)
                        vchar = VirtualCharacteristic(
                            uuid=cu,
                            service_uuid=su,
                            device_id=dev.device_id,
                            properties=props,
                            dircon_properties=ble_properties_to_dircon(props),
                        )
                        vsvc.characteristics.append(vchar)
                        new_chars[cu] = vchar
                    new_services[su] = vsvc
                    dev.services.append(su)

            changed = list(new_services.keys()) != list(self._services.keys())
            self._services = new_services
            self._char_to_device = new_chars

        if changed and self._on_gatt_changed is not None:
            try:
                res = self._on_gatt_changed()
                if asyncio.iscoroutine(res):
                    await res
            except Exception as exc:
                logger.warning("on_gatt_changed callback failed: %s", self._format_exc(exc))
