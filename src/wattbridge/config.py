"""Persistent JSON configuration for WattBridge."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from wattbridge.dircon_protocol import DIRCON_DEFAULT_PORT

DEFAULT_CONFIG_PATH = Path("wattbridge.json")
DEFAULT_WEB_PORT = 8080
DEFAULT_MDNS_HOST = "wattbridge"


@dataclass
class DeviceEntry:
    """Saved BLE device selection for a bridge slot."""

    address: str
    name: str = ""
    last_rssi: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "address": self.address,
            "name": self.name,
            "last_rssi": self.last_rssi,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> DeviceEntry | None:
        if not data or not isinstance(data, dict):
            return None
        addr = str(data.get("address", "")).strip()
        if not addr:
            return None
        rssi_raw = data.get("last_rssi")
        rssi = int(rssi_raw) if isinstance(rssi_raw, (int, float)) else None
        return cls(
            address=addr,
            name=str(data.get("name", "")).strip(),
            last_rssi=rssi,
        )


@dataclass
class MerossLightConfig:
    """Persisted configuration for optional local Meross zone lighting."""

    enabled: bool = False
    host: str = ""
    key: str = ""
    device_uuid: str = ""
    mac_address: str = ""
    mode: str = "power"  # "power" | "hr"
    color_style: str = "zones"  # "zones" | "gradient"
    ftp: int = 220
    max_hr: int = 185
    brightness: int = 80
    idle_brightness: int = 20
    idle_timeout_s: int = 120
    transition_s: float = 1.0
    power_smoothing_s: float = 5.0
    saved_state: dict[str, Any] | None = None

    def to_dict(self, *, redact_key: bool = False) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "host": self.host,
            "key": "" if redact_key else self.key,
            "has_key": bool(self.key),
            "device_uuid": self.device_uuid,
            "mac_address": self.mac_address,
            "mode": self.mode,
            "color_style": self.color_style,
            "ftp": self.ftp,
            "max_hr": self.max_hr,
            "brightness": self.brightness,
            "idle_brightness": self.idle_brightness,
            "idle_timeout_s": self.idle_timeout_s,
            "transition_s": self.transition_s,
            "power_smoothing_s": self.power_smoothing_s,
            "saved_state": self.saved_state,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> MerossLightConfig:
        if not data or not isinstance(data, dict):
            return cls()
        mode = str(data.get("mode", "power")).strip().lower()
        if mode not in ("power", "hr"):
            mode = "power"
        color_style = str(data.get("color_style", "zones")).strip().lower()
        if color_style not in ("zones", "gradient"):
            color_style = "zones"
        saved = data.get("saved_state")
        return cls(
            enabled=bool(data.get("enabled", False)),
            host=str(data.get("host", "")).strip(),
            key=str(data.get("key", "")).strip(),
            device_uuid=str(data.get("device_uuid", "")).strip(),
            mac_address=str(data.get("mac_address", "")).strip().lower(),
            mode=mode,
            color_style=color_style,
            ftp=max(50, min(600, int(data.get("ftp", 220)))),
            max_hr=max(100, min(230, int(data.get("max_hr", 185)))),
            brightness=max(1, min(100, int(data.get("brightness", 80)))),
            idle_brightness=max(1, min(100, int(data.get("idle_brightness", 20)))),
            idle_timeout_s=max(5, min(3600, int(data.get("idle_timeout_s", 120)))),
            transition_s=round(max(0.0, min(5.0, float(data.get("transition_s", 1.0)))), 2),
            power_smoothing_s=round(max(1.0, min(15.0, float(data.get("power_smoothing_s", 5.0)))), 1),
            saved_state=saved if isinstance(saved, dict) else None,
        )


@dataclass
class GpioLedConfig:
    """Persisted configuration for optional Raspberry Pi 4-LED GPIO status panel."""

    enabled: bool = False
    server_pin: int = 17
    trainer_pin: int = 27
    hrm_pin: int = 22
    zwift_pin: int = 23

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "server_pin": self.server_pin,
            "trainer_pin": self.trainer_pin,
            "hrm_pin": self.hrm_pin,
            "zwift_pin": self.zwift_pin,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> GpioLedConfig:
        if not data or not isinstance(data, dict):
            return cls()

        def _pin(key: str, default: int) -> int:
            raw = data.get(key, default)
            try:
                val = int(raw)
            except (TypeError, ValueError):
                return default
            return val if 2 <= val <= 27 else default

        return cls(
            enabled=bool(data.get("enabled", False)),
            server_pin=_pin("server_pin", 17),
            trainer_pin=_pin("trainer_pin", 27),
            hrm_pin=_pin("hrm_pin", 22),
            zwift_pin=_pin("zwift_pin", 23),
        )


@dataclass
class BridgeConfig:
    """Top-level persisted WattBridge configuration."""

    device_name: str | None = None
    serial_number: str | None = None
    dircon_port: int = DIRCON_DEFAULT_PORT
    web_port: int = DEFAULT_WEB_PORT
    mdns_host: str = DEFAULT_MDNS_HOST
    advertise_ip: str | None = None
    include_all_services: bool = False
    trainer: DeviceEntry | None = None
    hrm: DeviceEntry | None = None
    extras: list[DeviceEntry] = field(default_factory=list)
    meross_light: MerossLightConfig = field(default_factory=MerossLightConfig)
    gpio_leds: GpioLedConfig = field(default_factory=GpioLedConfig)

    def to_dict(self, *, redact_secrets: bool = False) -> dict[str, Any]:
        return {
            "device_name": self.device_name,
            "serial_number": self.serial_number,
            "dircon_port": self.dircon_port,
            "web_port": self.web_port,
            "mdns_host": self.mdns_host,
            "advertise_ip": self.advertise_ip,
            "include_all_services": self.include_all_services,
            "trainer": self.trainer.to_dict() if self.trainer else None,
            "hrm": self.hrm.to_dict() if self.hrm else None,
            "extras": [e.to_dict() for e in self.extras],
            "meross_light": self.meross_light.to_dict(redact_key=redact_secrets),
            "gpio_leds": self.gpio_leds.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BridgeConfig:
        extras_raw = data.get("extras") or []
        extras: list[DeviceEntry] = []
        if isinstance(extras_raw, list):
            for item in extras_raw:
                parsed = DeviceEntry.from_dict(item)
                if parsed is not None:
                    extras.append(parsed)

        device_name = data.get("device_name")
        if isinstance(device_name, str):
            device_name = device_name.strip() or None
        else:
            device_name = None

        serial_number = data.get("serial_number")
        if isinstance(serial_number, str):
            serial_number = serial_number.strip() or None
        else:
            serial_number = None

        advertise_ip = data.get("advertise_ip")
        if isinstance(advertise_ip, str):
            advertise_ip = advertise_ip.strip() or None
        else:
            advertise_ip = None

        mdns_host = str(data.get("mdns_host") or DEFAULT_MDNS_HOST).strip().lower()
        if mdns_host.endswith(".local"):
            mdns_host = mdns_host[: -len(".local")]
        mdns_host = mdns_host or DEFAULT_MDNS_HOST

        return cls(
            device_name=device_name,
            serial_number=serial_number,
            dircon_port=int(data.get("dircon_port", DIRCON_DEFAULT_PORT)),
            web_port=int(data.get("web_port", DEFAULT_WEB_PORT)),
            mdns_host=mdns_host,
            advertise_ip=advertise_ip,
            include_all_services=bool(data.get("include_all_services", False)),
            trainer=DeviceEntry.from_dict(data.get("trainer")),
            hrm=DeviceEntry.from_dict(data.get("hrm")),
            extras=extras,
            meross_light=MerossLightConfig.from_dict(data.get("meross_light")),
            gpio_leds=GpioLedConfig.from_dict(data.get("gpio_leds")),
        )

    def effective_mac(self) -> str:
        if self.trainer and self.trainer.address:
            return self.trainer.address
        return "00:00:00:00:00:01"

    def effective_serial(self) -> str:
        if self.serial_number:
            return self.serial_number
        hex_only = "".join(ch for ch in self.effective_mac().upper() if ch in "0123456789ABCDEF")
        return hex_only[-4:] if len(hex_only) >= 4 else "0001"

    def effective_broadcast_name(self) -> str:
        if self.device_name:
            return self.device_name
        suffix = self.serial_number[-5:] if self.serial_number else self.effective_serial()
        return f"WattBridge {suffix}"


def load_config(path: Path = DEFAULT_CONFIG_PATH) -> BridgeConfig:
    """Load BridgeConfig from JSON file, returning defaults if file does not exist."""
    if not path.exists():
        return BridgeConfig()
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return BridgeConfig.from_dict(raw)


def save_config(config: BridgeConfig, path: Path = DEFAULT_CONFIG_PATH) -> Path:
    """Atomically write BridgeConfig JSON to disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(config.to_dict(), indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(path)
    return path
