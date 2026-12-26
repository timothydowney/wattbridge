"""Direct local LAN HTTP client and one-time key fetcher for Meross smart lights.

Controls Meross Wi-Fi light strips (e.g. MSL320 / MSL320CPR) directly over the
local network via ``http://<host>/config`` using signed JSON payloads — zero cloud
calls are made during rides once the account's local signing ``key`` is stored.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import random
import string
import time
import uuid
from dataclasses import dataclass
from typing import Any

import aiohttp

logger = logging.getLogger(__name__)

MEROSS_CLOUD_SECRET = "23x17ahWarFH6w29"
MEROSS_DEFAULT_CLOUD_DOMAINS = (
    "https://iotx-us.meross.com",
    "https://iotx-eu.meross.com",
    "https://iotx-ap.meross.com",
)

# Meross Appliance.Control.Light capacity bitmask values
CAPACITY_RGB = 1
CAPACITY_TEMPERATURE = 2
CAPACITY_LUMINANCE = 4
CAPACITY_RGB_LUMINANCE = 5
CAPACITY_TEMP_LUMINANCE = 6


class MerossError(RuntimeError):
    """Raised when a Meross local or cloud API call fails."""


@dataclass
class MerossLightState:
    """Snapshot of a Meross light strip's state for capture & revert."""

    onoff: int = 0
    rgb: int | None = None
    luminance: int | None = None
    temperature: int | None = None
    capacity: int | None = None
    model: str = ""
    uuid: str = ""
    firmware: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "onoff": self.onoff,
            "rgb": self.rgb,
            "luminance": self.luminance,
            "temperature": self.temperature,
            "capacity": self.capacity,
            "model": self.model,
            "uuid": self.uuid,
            "firmware": self.firmware,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> MerossLightState | None:
        if not data or not isinstance(data, dict):
            return None
        return cls(
            onoff=int(data.get("onoff", 0)),
            rgb=int(data["rgb"]) if isinstance(data.get("rgb"), (int, float)) else None,
            luminance=int(data["luminance"]) if isinstance(data.get("luminance"), (int, float)) else None,
            temperature=int(data["temperature"]) if isinstance(data.get("temperature"), (int, float)) else None,
            capacity=int(data["capacity"]) if isinstance(data.get("capacity"), (int, float)) else None,
            model=str(data.get("model", "")),
            uuid=str(data.get("uuid", "")),
            firmware=str(data.get("firmware", "")),
        )

    def rgb_hex(self) -> str | None:
        if self.rgb is None:
            return None
        return f"#{self.rgb & 0xFFFFFF:06X}"

    def summary(self) -> str:
        if not self.onoff:
            return "Off"
        parts: list[str] = ["On"]
        if self.capacity is not None and (self.capacity & CAPACITY_RGB) and self.rgb is not None:
            parts.append(self.rgb_hex() or "")
        elif self.temperature is not None:
            parts.append(f"Warm/White ({self.temperature}%)")
        elif self.rgb is not None:
            parts.append(self.rgb_hex() or "")
        if self.luminance is not None:
            parts.append(f"{self.luminance}%")
        return " · ".join(p for p in parts if p)


def rgb_tuple_to_int(r: int, g: int, b: int) -> int:
    """Pack (r, g, b) 0..255 components into a 24-bit Meross RGB integer."""
    return ((max(0, min(255, int(r))) & 0xFF) << 16) | ((max(0, min(255, int(g))) & 0xFF) << 8) | (
        max(0, min(255, int(b))) & 0xFF
    )


def hex_to_rgb_int(color_hex: str) -> int:
    """Convert '#RRGGBB' (or 'RRGGBB') into a 24-bit integer."""
    cleaned = color_hex.strip().lstrip("#")
    if len(cleaned) != 6:
        raise ValueError(f"Expected 6-digit hex color, got {color_hex!r}")
    return int(cleaned, 16)


def build_local_message(
    *,
    namespace: str,
    method: str,
    payload: dict[str, Any],
    key: str,
    host: str,
    timestamp: int | None = None,
    message_id: str | None = None,
) -> dict[str, Any]:
    """Build a signed Meross local HTTP JSON envelope."""
    ts = int(time.time()) if timestamp is None else int(timestamp)
    mid = message_id or hashlib.md5(f"{ts}-{uuid.uuid4().hex}".encode()).hexdigest()
    sign = hashlib.md5(f"{mid}{key}{ts}".encode()).hexdigest()
    return {
        "header": {
            "from": f"http://{host}/config",
            "messageId": mid,
            "method": method,
            "namespace": namespace,
            "payloadVersion": 1,
            "sign": sign,
            "timestamp": ts,
            "timestampMs": 0,
        },
        "payload": payload,
    }


def parse_system_all_state(response: dict[str, Any]) -> MerossLightState:
    """Extract MerossLightState from an Appliance.System.All GETACK response."""
    payload = response.get("payload") or {}
    all_data = payload.get("all") or {}
    system = all_data.get("system") or {}
    hardware = system.get("hardware") or {}
    firmware = system.get("firmware") or {}
    digest = all_data.get("digest") or {}

    light = digest.get("light") or {}
    togglex = digest.get("togglex")
    onoff: int | None = None
    if isinstance(togglex, list) and togglex:
        # Channel 0 is the main strip switch.
        ch0 = next((item for item in togglex if isinstance(item, dict) and item.get("channel") == 0), togglex[0])
        if isinstance(ch0, dict) and "onoff" in ch0:
            onoff = int(ch0["onoff"])
    elif isinstance(togglex, dict) and "onoff" in togglex:
        onoff = int(togglex["onoff"])

    if onoff is None and "onoff" in light:
        onoff = int(light["onoff"])

    return MerossLightState(
        onoff=onoff if onoff is not None else 0,
        rgb=int(light["rgb"]) if isinstance(light.get("rgb"), (int, float)) else None,
        luminance=int(light["luminance"]) if isinstance(light.get("luminance"), (int, float)) else None,
        temperature=int(light["temperature"]) if isinstance(light.get("temperature"), (int, float)) else None,
        capacity=int(light["capacity"]) if isinstance(light.get("capacity"), (int, float)) else None,
        model=str(hardware.get("type", "")),
        uuid=str(hardware.get("uuid", "")),
        firmware=str(firmware.get("version", "")),
    )


class MerossLocalLight:
    """Async local LAN HTTP client for a Meross Wi-Fi light strip."""

    def __init__(
        self,
        host: str,
        key: str,
        *,
        channel: int = 0,
        timeout_s: float = 4.0,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.host = host.strip()
        self.key = key.strip()
        self.channel = channel
        self.timeout_s = timeout_s
        self._external_session = session

    @property
    def url(self) -> str:
        return f"http://{self.host}/config"

    async def _post(self, namespace: str, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.host:
            raise MerossError("Meross strip IP address is not configured")
        body = build_local_message(
            namespace=namespace,
            method=method,
            payload=payload,
            key=self.key,
            host=self.host,
        )
        timeout = aiohttp.ClientTimeout(total=self.timeout_s)
        close_after = self._external_session is None
        session = self._external_session or aiohttp.ClientSession(timeout=timeout)
        try:
            async with session.post(self.url, json=body, timeout=timeout) as resp:
                text = await resp.text()
                if resp.status != 200:
                    raise MerossError(f"HTTP {resp.status} from {self.host}: {text[:120]}")
                data = json.loads(text)
        except aiohttp.ClientError as exc:
            raise MerossError(f"Cannot reach Meross strip at {self.host}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise MerossError(f"Invalid JSON from {self.host}: {exc}") from exc
        finally:
            if close_after:
                await session.close()

        header = data.get("header") or {}
        if header.get("method") == "ERROR":
            err = (data.get("payload") or {}).get("error") or {}
            code = err.get("code")
            detail = err.get("detail") or "unknown error"
            if code == 5001:
                raise MerossError("Invalid Meross signing key (code 5001: sign error)")
            raise MerossError(f"Meross device error (code {code}): {detail}")
        return data

    async def get_state(self) -> MerossLightState:
        """Query full device status (power, RGB, luminance, temperature, model)."""
        resp = await self._post("Appliance.System.All", "GET", {})
        return parse_system_all_state(resp)

    async def set_toggle(self, on: bool) -> None:
        """Turn the strip on or off via Appliance.Control.ToggleX."""
        await self._post(
            "Appliance.Control.ToggleX",
            "SET",
            {"togglex": {"channel": self.channel, "onoff": 1 if on else 0}},
        )

    async def set_rgb(self, rgb: int, luminance: int = 80, *, turn_on: bool = True) -> None:
        """Set RGB color and brightness (1..100), optionally ensuring the strip is turned on."""
        lum = max(1, min(100, int(luminance)))
        if turn_on:
            await self.set_toggle(True)
        await self._post(
            "Appliance.Control.Light",
            "SET",
            {
                "light": {
                    "channel": self.channel,
                    "rgb": int(rgb) & 0xFFFFFF,
                    "luminance": lum,
                    "capacity": CAPACITY_RGB_LUMINANCE,
                    "gradual": 1,
                }
            },
        )

    async def set_warm_white(self, luminance: int = 20, temperature: int = 15, *, turn_on: bool = True) -> None:
        """Set dim warm-white ambient lighting (temperature 1..100, low=warm)."""
        lum = max(1, min(100, int(luminance)))
        temp = max(1, min(100, int(temperature)))
        if turn_on:
            await self.set_toggle(True)
        await self._post(
            "Appliance.Control.Light",
            "SET",
            {
                "light": {
                    "channel": self.channel,
                    "temperature": temp,
                    "luminance": lum,
                    "capacity": CAPACITY_TEMP_LUMINANCE,
                    "gradual": 1,
                }
            },
        )

    async def restore_state(self, snapshot: MerossLightState) -> None:
        """Restore a previously captured MerossLightState snapshot."""
        if not snapshot.onoff:
            await self.set_toggle(False)
            return

        await self.set_toggle(True)
        light_payload: dict[str, Any] = {"channel": self.channel, "gradual": 1}
        if snapshot.luminance is not None:
            light_payload["luminance"] = max(1, min(100, int(snapshot.luminance)))
        if snapshot.capacity is not None:
            light_payload["capacity"] = int(snapshot.capacity)
            if (snapshot.capacity & CAPACITY_RGB) and snapshot.rgb is not None:
                light_payload["rgb"] = int(snapshot.rgb) & 0xFFFFFF
            elif (snapshot.capacity & CAPACITY_TEMPERATURE) and snapshot.temperature is not None:
                light_payload["temperature"] = max(1, min(100, int(snapshot.temperature)))
        else:
            if snapshot.rgb is not None:
                light_payload["rgb"] = int(snapshot.rgb) & 0xFFFFFF
                light_payload["capacity"] = CAPACITY_RGB_LUMINANCE
            elif snapshot.temperature is not None:
                light_payload["temperature"] = max(1, min(100, int(snapshot.temperature)))
                light_payload["capacity"] = CAPACITY_TEMP_LUMINANCE

        if "rgb" in light_payload or "temperature" in light_payload or "luminance" in light_payload:
            await self._post("Appliance.Control.Light", "SET", {"light": light_payload})


def _build_cloud_envelope(params: dict[str, Any]) -> dict[str, Any]:
    """Build a signed Meross Cloud API request body."""
    json_str = json.dumps(params, separators=(",", ":"))
    b64_params = base64.b64encode(json_str.encode("utf-8")).decode("utf-8")
    timestamp = int(time.time() * 1000)
    nonce = "".join(random.choices(string.ascii_uppercase + string.digits, k=16))
    sign = hashlib.md5(f"{MEROSS_CLOUD_SECRET}{timestamp}{nonce}{b64_params}".encode()).hexdigest().lower()
    return {
        "params": b64_params,
        "sign": sign,
        "timestamp": timestamp,
        "nonce": nonce,
    }


async def fetch_meross_key(
    email: str,
    password: str,
    *,
    mfa_code: str | None = None,
    domain: str = MEROSS_DEFAULT_CLOUD_DOMAINS[0],
    timeout_s: float = 10.0,
    session: aiohttp.ClientSession | None = None,
) -> dict[str, str]:
    """One-time login to Meross Cloud to retrieve the local LAN signing ``key``.

    Immediately logs out after obtaining the key. Callers should persist only the
    returned ``key`` and discard the user's password.
    """
    if not email.strip() or not password:
        raise MerossError("Email and password are required to fetch your Meross key")

    pw_md5 = hashlib.md5(password.encode("utf-8")).hexdigest()
    params: dict[str, Any] = {
        "email": email.strip(),
        "password": pw_md5,
        "accountCountryCode": "--",
        "mobileInfo": {
            "osVersion": "17.0",
            "uuid": uuid.uuid4().hex,
            "carrier": "",
            "deviceModel": "WattBridge",
            "mobileOs": "iOS",
        },
        "agree": 1,
        "encryption": 1,
    }
    if mfa_code and mfa_code.strip():
        params["mfaCode"] = mfa_code.strip()

    headers = {
        "Content-Type": "application/json",
        "AppVersion": "3.22.4",
        "AppType": "iOS",
        "vender": "Meross",
        "User-Agent": "WattBridge/0.1",
    }

    current_domain = domain.rstrip("/")
    timeout = aiohttp.ClientTimeout(total=timeout_s)
    close_after = session is None
    http = session or aiohttp.ClientSession(timeout=timeout)
    try:
        data_resp: dict[str, Any] = {}
        for _attempt in range(3):
            url = f"{current_domain}/v1/Auth/signIn"
            body = _build_cloud_envelope(params)
            async with http.post(url, json=body, headers=headers, timeout=timeout) as resp:
                text = await resp.text()
                if resp.status != 200:
                    raise MerossError(f"Meross cloud HTTP {resp.status}: {text[:120]}")
                data_resp = json.loads(text)

            api_status = data_resp.get("apiStatus")
            if api_status == 0:
                break
            if api_status == 1030:
                # Region redirect (e.g. US / EU / AP cluster).
                redirect_domain = (data_resp.get("data") or {}).get("domain")
                if redirect_domain:
                    current_domain = str(redirect_domain).rstrip("/")
                    continue
            if api_status == 1033:
                raise MerossError("Meross account requires an MFA / 2FA code — enter it and retry.")
            info = data_resp.get("info") or f"apiStatus {api_status}"
            raise MerossError(f"Meross login failed ({api_status}): {info}")
        else:
            raise MerossError("Meross cloud region redirect loop exceeded")

        result_data = data_resp.get("data") or {}
        key = str(result_data.get("key") or "").strip()
        token = str(result_data.get("token") or "").strip()
        if not key:
            raise MerossError("Meross login succeeded but no local signing key was returned")

        # Best-effort signOut so we don't leave a lingering cloud session.
        if token:
            try:
                logout_headers = {**headers, "Authorization": f"Basic {token}"}
                async with http.post(
                    f"{current_domain}/v1/Profile/logout",
                    json=_build_cloud_envelope({}),
                    headers=logout_headers,
                    timeout=aiohttp.ClientTimeout(total=4.0),
                ):
                    pass
            except Exception:
                logger.debug("Ignoring best-effort Meross logout error", exc_info=True)

        return {
            "key": key,
            "domain": current_domain,
            "userid": str(result_data.get("userid") or ""),
        }
    except aiohttp.ClientError as exc:
        raise MerossError(f"Network error contacting Meross cloud: {exc}") from exc
    finally:
        if close_after:
            await http.close()
