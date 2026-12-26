"""Persistent JSON configuration for WattBridge."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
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

    def to_dict(self) -> dict[str, Any]:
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
