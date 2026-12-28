"""Mobile-friendly Web UI, REST + WebSocket API, and unified `wattbridge` runner.

Starts:
  1. BleHub (multi-device BLE central)
  2. DirConServer (_wahoo-fitness-tnp._tcp on TCP 36866)
  3. aiohttp Web UI + API (default TCP 8080)
  4. mDNS _http._tcp.local. advertisement (http://wattbridge.local:8080)
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import socket
import subprocess
import sys
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web
from zeroconf import InterfaceChoice, IPVersion
from zeroconf.asyncio import AsyncServiceInfo, AsyncZeroconf

from wattbridge import __version__
from wattbridge.ble_hub import BleHub
from wattbridge.config import (
    DEFAULT_CONFIG_PATH,
    BridgeConfig,
    DeviceEntry,
    load_config,
    save_config,
)
from wattbridge.dircon_server import (
    DirConServer,
    detect_lan_ipv4,
    targets_from_config,
)
from wattbridge.gpio_leds import GpioLedController
from wattbridge.meross import MerossError, fetch_meross_key
from wattbridge.power import prevent_system_sleep
from wattbridge.scanner import normalize_uuid, run_scan
from wattbridge.telemetry import LogRingBuffer
from wattbridge.zone_lights import ZoneLightController

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "web" / "static"
HTTP_MDNS_SERVICE_TYPE = "_http._tcp.local."

TRAINER_SERVICE_UUIDS: set[str] = {
    "00001826-0000-1000-8000-00805f9b34fb",  # FTMS
    "00001818-0000-1000-8000-00805f9b34fb",  # CPS
    "6e40fec1-b5a3-f393-e0a9-e50e24dcca9e",  # Tacx FE-C
}
HRM_SERVICE_UUIDS: set[str] = {
    "0000180d-0000-1000-8000-00805f9b34fb",  # HRS
}
TRAINER_KEYWORDS: tuple[str, ...] = (
    "tacx",
    "neo",
    "flux",
    "kickr",
    "wahoo",
    "elite",
    "direto",
    "suito",
    "saris",
    "hammer",
    "jetblack",
    "victory",
    "zwift hub",
    "trainer",
)
HRM_KEYWORDS: tuple[str, ...] = (
    "epix",
    "fenix",
    "forerunner",
    "garmin",
    "polar",
    "tickr",
    "hrm",
    "heart",
    "whoop",
    "coospo",
    "magene",
    "watch",
)

ScannerFn = Callable[[float], Awaitable[list[dict[str, Any]]]]
LifecycleCallback = Callable[[str], None]


def is_systemd_managed() -> bool:
    """Return True when running under systemd (sets INVOCATION_ID automatically)."""
    return bool(os.environ.get("INVOCATION_ID"))


def rssi_to_signal(rssi: int | None) -> tuple[int, str]:
    """Convert RSSI (dBm) into (bars 0..4, human label)."""
    if rssi is None:
        return 0, "Unknown"
    if rssi >= -62:
        return 4, "Excellent"
    if rssi >= -74:
        return 3, "Good"
    if rssi >= -84:
        return 2, "Fair"
    return 1, "Weak"


def _is_zwift_controller(record: dict[str, Any]) -> bool:
    for mfg in record.get("manufacturer_data", []):
        if mfg.get("company_id") == "0x094A":
            return True
    return False


def matches_role(record: dict[str, Any], role: str) -> bool:
    """Return True if a scanned BLE advertisement is a strong candidate for `role`."""
    role = role.lower()
    if role == "all":
        return True

    name = (record.get("name") or "").lower()
    svcs = {normalize_uuid(u) for u in record.get("service_uuids", [])}

    if role == "trainer":
        if _is_zwift_controller(record):
            return False
        if svcs & TRAINER_SERVICE_UUIDS:
            return True
        if svcs & HRM_SERVICE_UUIDS:
            return False
        return any(kw in name for kw in TRAINER_KEYWORDS)

    if role == "hrm":
        if _is_zwift_controller(record):
            return False
        if svcs & TRAINER_SERVICE_UUIDS:
            return False
        if svcs & HRM_SERVICE_UUIDS:
            return True
        return any(kw in name for kw in HRM_KEYWORDS)

    if role == "extra":
        if _is_zwift_controller(record):
            return False
        return bool(record.get("interesting"))

    return True


def enrich_scan_record(record: dict[str, Any], role: str, paired_addrs: set[str]) -> dict[str, Any]:
    bars, label = rssi_to_signal(record.get("rssi"))
    addr = str(record.get("address", ""))
    return {
        **record,
        "signal_bars": bars,
        "signal_label": label,
        "role_match": matches_role(record, role),
        "already_paired": addr.lower() in paired_addrs,
    }


def compute_pipeline_health(
    hub_snap: dict[str, Any],
    dircon_snap: dict[str, Any],
) -> dict[str, Any]:
    """Compute the 3-stage top-bar health banner: Sensors -> Bridge -> Zwift."""
    devices = hub_snap.get("devices", [])
    total = len(devices)
    connected = sum(1 for d in devices if d.get("status") == "connected")
    active_wait = sum(1 for d in devices if d.get("status") in ("connecting", "searching"))

    if total == 0:
        sensors_state = {"level": "idle", "summary": "No devices paired"}
    elif connected == total:
        sensors_state = {"level": "ok", "summary": f"{connected}/{total} connected"}
    elif connected > 0 or active_wait > 0:
        sensors_state = {"level": "warn", "summary": f"{connected}/{total} connected"}
    else:
        sensors_state = {"level": "error", "summary": f"0/{total} connected"}

    if not dircon_snap.get("running"):
        bridge_state = {"level": "error", "summary": "DirCon stopped"}
    elif not hub_snap.get("services"):
        bridge_state = {"level": "warn", "summary": "Waiting for trainer"}
    else:
        bridge_state = {
            "level": "ok",
            "summary": f"{dircon_snap['advertise_ip']}:{dircon_snap['port']}",
        }

    clients = dircon_snap.get("clients", [])
    if clients:
        zwift_state = {
            "level": "ok",
            "summary": f"{clients[0]['peer_ip']}"
            + (f" (+{len(clients) - 1})" if len(clients) > 1 else ""),
        }
    elif dircon_snap.get("running") and hub_snap.get("services"):
        zwift_state = {"level": "warn", "summary": "Waiting for Zwift"}
    else:
        zwift_state = {"level": "idle", "summary": "Not connected"}

    return {
        "sensors": sensors_state,
        "bridge": bridge_state,
        "zwift": zwift_state,
    }


class WattBridgeWebApp:
    """Coordinates Config, BleHub, DirConServer, HTTP mDNS, and the aiohttp Web UI."""

    def __init__(
        self,
        *,
        config_path: Path = DEFAULT_CONFIG_PATH,
        config: BridgeConfig | None = None,
        hub: BleHub | None = None,
        dircon: DirConServer | None = None,
        log_buffer: LogRingBuffer | None = None,
        scanner_fn: ScannerFn = run_scan,
        enable_http_mdns: bool = True,
        systemd_managed: bool | None = None,
        on_lifecycle_action: LifecycleCallback | None = None,
    ) -> None:
        self.config_path = config_path
        self.config = config if config is not None else load_config(config_path)
        self.log_buffer = log_buffer if log_buffer is not None else LogRingBuffer(max_entries=250)
        self.scanner_fn = scanner_fn
        self.enable_http_mdns = enable_http_mdns
        self.systemd_managed = is_systemd_managed() if systemd_managed is None else systemd_managed
        self._on_lifecycle_action = on_lifecycle_action

        self._scan_lock = asyncio.Lock()
        self._http_mdns_lock = asyncio.Lock()
        self._ws_clients: set[web.WebSocketResponse] = set()
        self._ws_broadcast_task: asyncio.Task[None] | None = None
        self._lights_task: asyncio.Task[None] | None = None
        self._http_aiozc: AsyncZeroconf | None = None
        self._owns_http_aiozc = False
        self._http_mdns_info: AsyncServiceInfo | None = None

        self.lights = ZoneLightController(
            self.config.meross_light,
            on_config_updated=self._on_light_config_updated,
            on_saved_state_changed=self._on_light_saved_state_changed,
        )
        self.gpio_leds = GpioLedController(self.config.gpio_leds)

        if hub is not None:
            self.hub = hub
        else:
            self.hub = BleHub(
                targets_from_config(self.config),
                include_all_services=self.config.include_all_services,
                on_gatt_changed=self._on_gatt_changed,
            )

        if dircon is not None:
            self.dircon = dircon
        else:
            self.dircon = DirConServer(
                self.hub,
                device_name=self.config.effective_broadcast_name(),
                mac_address=self.config.effective_mac(),
                serial_number=self.config.effective_serial(),
                advertise_ip=self.config.advertise_ip,
                port=self.config.dircon_port,
            )

    async def _on_gatt_changed(self) -> None:
        await self.dircon.refresh_mdns()
        await self.broadcast_status()

    def _on_light_config_updated(self, _ml: Any) -> None:
        try:
            save_config(self.config, self.config_path)
        except Exception:
            logger.debug("Could not persist updated Meross light config", exc_info=True)

    def _on_light_saved_state_changed(self, saved_state: dict[str, Any] | None) -> None:
        self.config.meross_light.saved_state = saved_state
        try:
            save_config(self.config, self.config_path)
        except Exception:
            logger.debug("Could not persist captured Meross light state", exc_info=True)

    def build_status(self) -> dict[str, Any]:
        hub_snap = self.hub.status_snapshot()
        dircon_snap = self.dircon.status_snapshot()
        lan_ip = dircon_snap.get("advertise_ip") or detect_lan_ipv4()
        web_port = self.config.web_port
        port_suffix = "" if web_port == 80 else f":{web_port}"
        mdns_url = f"http://{self.config.mdns_host}.local{port_suffix}"
        ip_url = f"http://{lan_ip}{port_suffix}"

        # Enrich hub devices with RSSI bar helpers for the UI.
        for dev in hub_snap.get("devices", []):
            bars, label = rssi_to_signal(dev.get("rssi"))
            dev["signal_bars"] = bars
            dev["signal_label"] = label

        return {
            "version": __version__,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "urls": {
                "mdns": mdns_url,
                "ip": ip_url,
            },
            "debug": logging.getLogger("wattbridge").level == logging.DEBUG,
            "lifecycle": {
                "systemd_managed": self.systemd_managed,
                "can_restart": True,
                "can_stop": not self.systemd_managed,
            },
            "config": self.config.to_dict(redact_secrets=True),
            "pipeline": compute_pipeline_health(hub_snap, dircon_snap),
            "hub": hub_snap,
            "dircon": dircon_snap,
            "lights": self.lights.status_snapshot(),
            "gpio_leds": self.gpio_leds.status_snapshot(),
        }

    async def start_http_mdns(self) -> None:
        if not self.enable_http_mdns:
            return
        lan_ip = self.dircon.advertise_ip or detect_lan_ipv4()
        # Share DirConServer's AsyncZeroconf instance when available so only one UDP 5353
        # listener runs in this process (avoids Windows multicast socket contention).
        if self.dircon._aiozc is not None:
            self._http_aiozc = self.dircon._aiozc
            self._owns_http_aiozc = False
        else:
            interfaces: list[str] | InterfaceChoice = (
                [lan_ip] if lan_ip and lan_ip != "127.0.0.1" else InterfaceChoice.Default
            )
            self._http_aiozc = AsyncZeroconf(interfaces=interfaces, ip_version=IPVersion.V4Only)
            self._owns_http_aiozc = True
        await self._register_http_mdns(lan_ip)

    async def _register_http_mdns(self, lan_ip: str) -> None:
        async with self._http_mdns_lock:
            if self._http_aiozc is None:
                return
            if self._http_mdns_info is not None:
                try:
                    await self._http_aiozc.async_unregister_service(self._http_mdns_info)
                except Exception:
                    logger.debug("Ignoring HTTP mDNS unregister error", exc_info=True)
            host_label = self.config.mdns_host or "wattbridge"
            info = AsyncServiceInfo(
                type_=HTTP_MDNS_SERVICE_TYPE,
                name=f"{self.config.effective_broadcast_name()}.{HTTP_MDNS_SERVICE_TYPE}",
                addresses=[socket.inet_aton(lan_ip)],
                port=self.config.web_port,
                properties={"path": "/", "app": "wattbridge"},
                server=f"{host_label}.local.",
            )
            await self._http_aiozc.async_register_service(
                info,
                allow_name_change=True,
                cooperating_responders=True,
            )
            self._http_mdns_info = info
            logger.info("Web UI mDNS registered: http://%s.local:%d -> %s", host_label, self.config.web_port, lan_ip)

    async def stop_http_mdns(self) -> None:
        if self._http_aiozc is not None:
            if self._http_mdns_info is not None:
                try:
                    await self._http_aiozc.async_unregister_service(self._http_mdns_info)
                except Exception:
                    pass
            if self._owns_http_aiozc:
                await self._http_aiozc.async_close()
            self._http_aiozc = None
            self._owns_http_aiozc = False
            self._http_mdns_info = None

    async def broadcast_status(self) -> None:
        if not self._ws_clients:
            return
        payload = {"type": "status", "data": self.build_status()}
        stale: list[web.WebSocketResponse] = []
        for ws in list(self._ws_clients):
            try:
                await ws.send_json(payload)
            except Exception:
                stale.append(ws)
        for ws in stale:
            self._ws_clients.discard(ws)

    async def _lights_loop(self) -> None:
        # Probe once at startup if configured so the UI immediately reflects Connected
        # status (and auto-heals the IP if DHCP changed while WattBridge was stopped).
        if self.config.meross_light.host and self.config.meross_light.key:
            try:
                await self.lights.probe_strip(force_rediscover=True)
            except Exception:
                logger.debug("Initial Meross strip probe failed", exc_info=True)
        while True:
            await asyncio.sleep(0.5)
            try:
                await self.lights.tick(self.hub.telemetry.snapshot())
            except Exception:
                logger.debug("ZoneLightController tick error", exc_info=True)
            try:
                self.gpio_leds.tick(self.hub.status_snapshot(), self.dircon.status_snapshot())
            except Exception:
                logger.debug("GpioLedController tick error", exc_info=True)

    async def _ws_loop(self) -> None:
        last_log_seq = 0
        while True:
            await asyncio.sleep(0.5)
            if not self._ws_clients:
                continue
            await self.broadcast_status()
            new_logs = self.log_buffer.tail(limit=50, since_seq=last_log_seq)
            if new_logs:
                last_log_seq = new_logs[-1]["seq"]
                msg = {"type": "logs", "data": new_logs}
                for ws in list(self._ws_clients):
                    try:
                        await ws.send_json(msg)
                    except Exception:
                        self._ws_clients.discard(ws)

    async def _apply_config(self) -> None:
        save_config(self.config, self.config_path)
        self.hub.include_all_services = self.config.include_all_services
        await self.hub.set_targets(targets_from_config(self.config))
        await self.dircon.update_identity(
            device_name=self.config.effective_broadcast_name(),
            mac_address=self.config.effective_mac(),
            serial_number=self.config.effective_serial(),
            advertise_ip=self.config.advertise_ip,
        )
        if self._http_aiozc is not None:
            await self._register_http_mdns(self.dircon.advertise_ip)
        await self.broadcast_status()

    # ------------------------------------------------------------------
    # HTTP & WebSocket Route Handlers
    # ------------------------------------------------------------------

    async def handle_index(self, _request: web.Request) -> web.FileResponse:
        return web.FileResponse(STATIC_DIR / "index.html")

    async def handle_favicon(self, _request: web.Request) -> web.Response:
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
            '<rect width="64" height="64" rx="16" fill="#fc6719"/>'
            '<path d="M36 10L16 36h14l-2 18 20-26H34l2-18z" fill="#fff"/>'
            "</svg>"
        )
        return web.Response(text=svg, content_type="image/svg+xml")

    async def handle_status(self, _request: web.Request) -> web.Response:
        return web.json_response(self.build_status())

    async def handle_scan(self, request: web.Request) -> web.Response:
        try:
            body = await request.json() if request.can_read_body else {}
        except Exception:
            body = {}
        role = str(body.get("role", "all")).lower()
        timeout = float(body.get("timeout", 6.0))
        timeout = max(2.0, min(timeout, 20.0))
        include_all = bool(body.get("include_all", False))

        # Serialize UI scans with BleHub's scan/connect lock to prevent WinRT/BlueZ radio collisions.
        async with self._scan_lock, self.hub.ble_op_lock:
            try:
                raw_records = await self.scanner_fn(timeout)
            except Exception as exc:
                logger.warning("BLE scan failed: %s", exc)
                return web.json_response({"error": str(exc)}, status=500)

        role_paired_addrs: set[str] = set()
        if role == "trainer" and self.config.trainer:
            role_paired_addrs.add(self.config.trainer.address.lower())
        elif role == "hrm" and self.config.hrm:
            role_paired_addrs.add(self.config.hrm.address.lower())
        elif role == "extra":
            for ex in self.config.extras:
                role_paired_addrs.add(ex.address.lower())
        elif role == "all":
            if self.config.trainer:
                role_paired_addrs.add(self.config.trainer.address.lower())
            if self.config.hrm:
                role_paired_addrs.add(self.config.hrm.address.lower())
            for ex in self.config.extras:
                role_paired_addrs.add(ex.address.lower())

        enriched: list[dict[str, Any]] = []
        for rec in raw_records:
            self.hub.update_rssi(rec["address"], rec.get("rssi"), rec.get("name"))
            item = enrich_scan_record(rec, role, role_paired_addrs)
            if include_all or item["role_match"]:
                enriched.append(item)

        enriched.sort(
            key=lambda d: (
                0 if d["role_match"] else 1,
                -(d["rssi"] if d["rssi"] is not None else -999),
                (d.get("name") or "").lower(),
            )
        )
        return web.json_response(
            {
                "scanned_at": datetime.now(timezone.utc).isoformat(),
                "role": role,
                "total_seen": len(raw_records),
                "devices": enriched,
            }
        )

    async def handle_pair_device(self, request: web.Request) -> web.Response:
        role = request.match_info["role"].lower()
        if role not in ("trainer", "hrm", "extra"):
            return web.json_response({"error": f"Unknown role: {role}"}, status=400)

        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)

        entry = DeviceEntry.from_dict(body)
        if entry is None:
            return web.json_response({"error": "Missing device 'address'"}, status=400)

        if role == "trainer":
            self.config.trainer = entry
        elif role == "hrm":
            self.config.hrm = entry
        else:
            existing_idx = next(
                (i for i, e in enumerate(self.config.extras) if e.address.lower() == entry.address.lower()),
                None,
            )
            if existing_idx is not None:
                self.config.extras[existing_idx] = entry
            else:
                self.config.extras.append(entry)

        await self._apply_config()
        logger.info("Paired %s -> %s (%s)", role, entry.name or "<unnamed>", entry.address)
        return web.json_response(self.build_status())

    async def handle_unpair_device(self, request: web.Request) -> web.Response:
        role = request.match_info["role"].lower()
        address = request.query.get("address", "").strip().lower()

        if role == "trainer":
            self.config.trainer = None
        elif role == "hrm":
            self.config.hrm = None
        elif role == "extra":
            if address:
                self.config.extras = [e for e in self.config.extras if e.address.lower() != address]
            else:
                self.config.extras = []
        else:
            return web.json_response({"error": f"Unknown role: {role}"}, status=400)

        await self._apply_config()
        logger.info("Unpaired %s %s", role, address or "")
        return web.json_response(self.build_status())

    async def handle_reconnect_device(self, request: web.Request) -> web.Response:
        role = request.match_info["role"].lower()
        ok = await self.hub.reconnect_role(role)
        if not ok:
            return web.json_response({"error": f"No active device for role {role!r}"}, status=404)
        logger.info("Triggered reconnect for role %s", role)
        return web.json_response(self.build_status())

    async def handle_update_settings(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)

        if "device_name" in body:
            raw_name = body["device_name"]
            self.config.device_name = str(raw_name).strip() or None if raw_name is not None else None
        if "serial_number" in body:
            raw_ser = body["serial_number"]
            self.config.serial_number = str(raw_ser).strip() or None if raw_ser is not None else None
        if "mdns_host" in body and body["mdns_host"]:
            host = str(body["mdns_host"]).strip().lower()
            if host.endswith(".local"):
                host = host[: -len(".local")]
            if host:
                self.config.mdns_host = host
        if "advertise_ip" in body:
            raw_ip = body["advertise_ip"]
            self.config.advertise_ip = str(raw_ip).strip() or None if raw_ip is not None else None
        if "include_all_services" in body:
            self.config.include_all_services = bool(body["include_all_services"])
        if "dircon_port" in body and body["dircon_port"]:
            self.config.dircon_port = int(body["dircon_port"])

        await self._apply_config()
        logger.info("Updated bridge settings (broadcast=%s)", self.config.effective_broadcast_name())
        return web.json_response(self.build_status())

    async def handle_dircon_refresh(self, _request: web.Request) -> web.Response:
        await self.dircon.refresh_mdns()
        if self._http_aiozc is not None:
            await self._register_http_mdns(self.dircon.advertise_ip)
        return web.json_response(self.build_status())

    async def handle_logs(self, request: web.Request) -> web.Response:
        limit = int(request.query.get("limit", "120"))
        since_seq = int(request.query.get("since_seq", "0"))
        return web.json_response({"entries": self.log_buffer.tail(limit=limit, since_seq=since_seq)})

    async def handle_toggle_debug(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = {}
        enabled = bool(body.get("enabled", False))
        logging.getLogger("wattbridge").setLevel(logging.DEBUG if enabled else logging.INFO)
        logger.info("Debug logging %s", "enabled" if enabled else "disabled")
        return web.json_response({"debug": enabled})

    async def handle_diagnostics(self, _request: web.Request) -> web.Response:
        return web.json_response(
            {
                "status": self.build_status(),
                "logs": self.log_buffer.tail(limit=100),
            }
        )

    def _schedule_lifecycle_action(self, action: str) -> None:
        if self._on_lifecycle_action is None:
            return
        cb = self._on_lifecycle_action
        loop = asyncio.get_running_loop()
        loop.call_later(0.25, cb, action)

    async def handle_server_restart(self, _request: web.Request) -> web.Response:
        logger.info("Server restart requested via Web UI (systemd=%s)", self.systemd_managed)
        self._schedule_lifecycle_action("restart")
        return web.json_response(
            {
                "ok": True,
                "action": "restart",
                "systemd_managed": self.systemd_managed,
            }
        )

    async def handle_server_stop(self, _request: web.Request) -> web.Response:
        if self.systemd_managed:
            return web.json_response(
                {
                    "error": (
                        "Stop is disabled while managed by systemd (Restart=always). "
                        "Use Restart Bridge instead, or run 'sudo systemctl stop wattbridge' via SSH."
                    )
                },
                status=400,
            )
        logger.info("Server stop requested via Web UI")
        self._schedule_lifecycle_action("stop")
        return web.json_response({"ok": True, "action": "stop"})

    async def handle_update_lights(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)

        ml = self.config.meross_light
        host_or_key_changed = False
        if "enabled" in body:
            ml.enabled = bool(body["enabled"])
        if "host" in body:
            new_host = str(body["host"] or "").strip()
            if new_host != ml.host:
                ml.host = new_host
                host_or_key_changed = True
        if "key" in body and body["key"]:
            new_key = str(body["key"]).strip()
            if new_key != ml.key:
                ml.key = new_key
                host_or_key_changed = True
        if "mode" in body:
            mode = str(body["mode"]).strip().lower()
            if mode not in ("power", "hr"):
                return web.json_response({"error": "mode must be 'power' or 'hr'"}, status=400)
            ml.mode = mode
        if "color_style" in body:
            style = str(body["color_style"]).strip().lower()
            if style not in ("zones", "gradient"):
                return web.json_response({"error": "color_style must be 'zones' or 'gradient'"}, status=400)
            ml.color_style = style
        if "ftp" in body and body["ftp"] is not None:
            ml.ftp = max(50, min(600, int(body["ftp"])))
        if "max_hr" in body and body["max_hr"] is not None:
            ml.max_hr = max(100, min(230, int(body["max_hr"])))
        if "brightness" in body and body["brightness"] is not None:
            ml.brightness = max(1, min(100, int(body["brightness"])))
        if "idle_brightness" in body and body["idle_brightness"] is not None:
            ml.idle_brightness = max(1, min(100, int(body["idle_brightness"])))
        if "idle_timeout_s" in body and body["idle_timeout_s"] is not None:
            ml.idle_timeout_s = max(5, min(3600, int(body["idle_timeout_s"])))
        if "transition_s" in body and body["transition_s"] is not None:
            ml.transition_s = round(max(0.0, min(5.0, float(body["transition_s"]))), 2)
        if "power_smoothing_s" in body and body["power_smoothing_s"] is not None:
            ml.power_smoothing_s = round(max(1.0, min(15.0, float(body["power_smoothing_s"]))), 1)

        save_config(self.config, self.config_path)
        self.lights.update_config(ml)
        if ml.host and ml.key and (host_or_key_changed or not self.lights.connected):
            try:
                await self.lights.probe_strip(force_rediscover=False)
            except MerossError as exc:
                logger.warning("Meross probe on save failed: %s", exc)
        await self.broadcast_status()
        logger.info(
            "Updated Meross light config (enabled=%s, mode=%s, host=%s)",
            ml.enabled,
            ml.mode,
            ml.host or "<unset>",
        )
        return web.json_response(self.build_status())

    async def handle_lights_fetch_key(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)

        email = str(body.get("email") or "").strip()
        password = str(body.get("password") or "")
        mfa_code = str(body.get("mfa_code") or "").strip() or None
        host = str(body.get("host") or "").strip()

        try:
            result = await fetch_meross_key(email, password, mfa_code=mfa_code)
        except MerossError as exc:
            return web.json_response({"error": str(exc)}, status=400)

        ml = self.config.meross_light
        ml.key = result["key"]
        if host:
            ml.host = host
        save_config(self.config, self.config_path)
        self.lights.update_config(ml)

        strip_summary: str | None = None
        probe_error: str | None = None
        if ml.host:
            try:
                snap = await self.lights.probe_strip(force_rediscover=True)
                strip_summary = f"{(snap.model or 'Meross strip').upper()} at {ml.host} ({snap.summary()})"
            except MerossError as exc:
                probe_error = str(exc)
                logger.warning("Fetched Meross key, but local probe of %s failed: %s", ml.host, exc)

        await self.broadcast_status()
        logger.info("Fetched Meross local signing key (cloud domain=%s)", result.get("domain"))
        return web.json_response(
            {
                "ok": True,
                "connected": self.lights.connected,
                "strip_summary": strip_summary,
                "probe_error": probe_error,
                "status": self.build_status(),
            }
        )

    async def handle_lights_test(self, _request: web.Request) -> web.Response:
        try:
            await self.lights.test_sequence()
        except MerossError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        await self.broadcast_status()
        return web.json_response(self.build_status())

    async def handle_lights_revert(self, _request: web.Request) -> web.Response:
        try:
            await self.lights.revert()
        except MerossError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        await self.broadcast_status()
        return web.json_response(self.build_status())

    async def handle_lights_probe(self, _request: web.Request) -> web.Response:
        try:
            snap = await self.lights.probe_strip()
        except MerossError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        await self.broadcast_status()
        return web.json_response({"ok": True, "state": snap.to_dict(), "status": self.build_status()})

    async def handle_update_gpio(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)

        gl = self.config.gpio_leds
        if "enabled" in body:
            gl.enabled = bool(body["enabled"])
        for attr in ("server_pin", "trainer_pin", "hrm_pin", "zwift_pin"):
            if attr in body and body[attr] is not None:
                val = int(body[attr])
                if not (2 <= val <= 27):
                    return web.json_response({"error": f"{attr} must be a valid BCM GPIO pin (2..27)"}, status=400)
                setattr(gl, attr, val)

        save_config(self.config, self.config_path)
        self.gpio_leds.update_config(gl)
        await self.broadcast_status()
        logger.info("Updated GPIO status LEDs config (enabled=%s)", gl.enabled)
        return web.json_response(self.build_status())

    async def handle_gpio_test(self, _request: web.Request) -> web.Response:
        try:
            await self.gpio_leds.blink_test()
        except RuntimeError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"ok": True, "status": self.build_status()})

    async def handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=20.0)
        await ws.prepare(request)
        self._ws_clients.add(ws)
        try:
            await ws.send_json({"type": "status", "data": self.build_status()})
            await ws.send_json({"type": "logs", "data": self.log_buffer.tail(limit=80)})
            async for msg in ws:
                if msg.type == WSMsgType.ERROR:
                    break
        finally:
            self._ws_clients.discard(ws)
        return ws

    def create_web_app(self) -> web.Application:
        @web.middleware
        async def _api_json_errors(request: web.Request, handler: Any) -> web.StreamResponse:
            try:
                resp = await handler(request)
                if request.path == "/" or request.path.startswith("/static/"):
                    resp.headers["Cache-Control"] = "no-cache"
                return resp
            except web.HTTPException:
                raise
            except Exception as exc:
                if request.path.startswith("/api/"):
                    logger.exception("Unhandled API error on %s %s", request.method, request.path)
                    msg = str(exc).strip()
                    err = f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__
                    return web.json_response({"error": err}, status=500)
                raise

        app = web.Application(middlewares=[_api_json_errors])
        app.router.add_get("/", self.handle_index)
        app.router.add_get("/favicon.ico", self.handle_favicon)
        app.router.add_static("/static", STATIC_DIR, show_index=False)
        app.router.add_get("/api/status", self.handle_status)
        app.router.add_post("/api/scan", self.handle_scan)
        app.router.add_put("/api/devices/{role}", self.handle_pair_device)
        app.router.add_delete("/api/devices/{role}", self.handle_unpair_device)
        app.router.add_post("/api/devices/{role}/reconnect", self.handle_reconnect_device)
        app.router.add_put("/api/settings", self.handle_update_settings)
        app.router.add_post("/api/dircon/refresh", self.handle_dircon_refresh)
        app.router.add_get("/api/logs", self.handle_logs)
        app.router.add_post("/api/debug", self.handle_toggle_debug)
        app.router.add_get("/api/diagnostics", self.handle_diagnostics)
        app.router.add_post("/api/server/restart", self.handle_server_restart)
        app.router.add_post("/api/server/stop", self.handle_server_stop)
        app.router.add_put("/api/lights", self.handle_update_lights)
        app.router.add_post("/api/lights/fetch-key", self.handle_lights_fetch_key)
        app.router.add_post("/api/lights/test", self.handle_lights_test)
        app.router.add_post("/api/lights/revert", self.handle_lights_revert)
        app.router.add_post("/api/lights/probe", self.handle_lights_probe)
        app.router.add_put("/api/gpio", self.handle_update_gpio)
        app.router.add_post("/api/gpio/test", self.handle_gpio_test)
        app.router.add_get("/ws", self.handle_ws)

        async def _on_startup(_app: web.Application) -> None:
            self._ws_broadcast_task = asyncio.create_task(self._ws_loop(), name="ws-broadcast")
            self._lights_task = asyncio.create_task(self._lights_loop(), name="zone-lights")

        async def _on_cleanup(_app: web.Application) -> None:
            if self._lights_task is not None:
                self._lights_task.cancel()
                await asyncio.gather(self._lights_task, return_exceptions=True)
            await self.lights.aclose()
            self.gpio_leds.close()
            if self._ws_broadcast_task is not None:
                self._ws_broadcast_task.cancel()
                await asyncio.gather(self._ws_broadcast_task, return_exceptions=True)
            for ws in list(self._ws_clients):
                await ws.close()
            self._ws_clients.clear()

        app.on_startup.append(_on_startup)
        app.on_cleanup.append(_on_cleanup)
        return app


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wattbridge",
        description="Run WattBridge DirCon server + mobile-friendly Web UI.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help="Path to wattbridge.json config file (default: ./wattbridge.json).",
    )
    parser.add_argument(
        "--web-port",
        type=int,
        default=None,
        help="HTTP port for the Web UI (default: from config or 8080).",
    )
    parser.add_argument(
        "--dircon-port",
        type=int,
        default=None,
        help="TCP port for DirCon server (default: from config or 36866).",
    )
    parser.add_argument(
        "--mdns-host",
        default=None,
        help="Local mDNS hostname without .local (default: 'wattbridge' -> http://wattbridge.local:8080).",
    )
    parser.add_argument(
        "--ip",
        default=None,
        help="LAN IPv4 address to advertise via mDNS (auto-detected if omitted).",
    )
    parser.add_argument(
        "--no-http-mdns",
        action="store_true",
        help="Disable _http._tcp.local. mDNS advertisement for the Web UI.",
    )
    parser.add_argument(
        "--allow-sleep",
        action="store_true",
        help="Do not prevent Windows idle system sleep while WattBridge is running.",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable verbose wire-level DirCon/BLE logging.",
    )
    return parser


async def run_server(args: argparse.Namespace) -> str | None:
    cfg = load_config(args.config)
    if args.web_port is not None:
        cfg.web_port = args.web_port
    if args.dircon_port is not None:
        cfg.dircon_port = args.dircon_port
    if args.mdns_host:
        host = args.mdns_host.strip().lower()
        cfg.mdns_host = host[:-6] if host.endswith(".local") else host
    if args.ip:
        cfg.advertise_ip = args.ip

    log_buf = LogRingBuffer(max_entries=250)
    logging.getLogger("wattbridge").addHandler(log_buf)

    stop_event = asyncio.Event()
    requested_action: list[str] = []

    def _on_lifecycle(action: str) -> None:
        if not requested_action:
            requested_action.append(action)
        stop_event.set()

    bridge_app = WattBridgeWebApp(
        config_path=args.config,
        config=cfg,
        log_buffer=log_buf,
        enable_http_mdns=not args.no_http_mdns,
        on_lifecycle_action=_on_lifecycle,
    )

    await bridge_app.hub.start(wait_for_required_s=5.0)
    await bridge_app.dircon.start()
    await bridge_app.start_http_mdns()

    aio_app = bridge_app.create_web_app()
    runner = web.AppRunner(aio_app)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=cfg.web_port)
    await site.start()

    lan_ip = bridge_app.dircon.advertise_ip
    port_suffix = "" if cfg.web_port == 80 else f":{cfg.web_port}"
    print("\nWattBridge is LIVE!")
    print(f"  Web UI (Phone/LAN):  http://{cfg.mdns_host}.local{port_suffix}")
    print(f"  Web UI (Direct IP):  http://{lan_ip}{port_suffix}")
    print(f"  DirCon Broadcast:    {cfg.effective_broadcast_name()} ({lan_ip}:{cfg.dircon_port})")
    print(f"  Config File:         {args.config.resolve()}")
    print("  Press Ctrl+C to stop.\n")

    try:
        await stop_event.wait()
    finally:
        await runner.cleanup()
        await bridge_app.stop_http_mdns()
        await bridge_app.dircon.stop()
        await bridge_app.hub.stop()

    return requested_action[0] if requested_action else None


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(raw_argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    if args.debug:
        logging.getLogger("wattbridge").setLevel(logging.DEBUG)
    try:
        with prevent_system_sleep(enabled=not args.allow_sleep):
            action = asyncio.run(run_server(args))
    except KeyboardInterrupt:
        print("\nStopped.")
        sys.exit(0)

    if action == "restart":
        if is_systemd_managed():
            logger.info("Exiting cleanly so systemd restarts wattbridge.service...")
            sys.exit(0)
        logger.info("Re-launching WattBridge process...")
        cmd = [sys.executable, "-m", "wattbridge.web_server", *raw_argv]
        if sys.platform == "win32":
            subprocess.Popen(cmd)
            sys.exit(0)
        os.execv(sys.executable, cmd)
    elif action == "stop":
        print("\nStopped via Web UI.")
        sys.exit(0)


if __name__ == "__main__":
    main()
