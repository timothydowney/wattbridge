"""Direct local LAN HTTP client and one-time key fetcher for Meross smart lights.

Controls Meross Wi-Fi light strips (e.g. MSL320 / MSL320CPR) directly over the
local network via ``http://<host>/config`` using signed JSON payloads — zero cloud
calls are made during rides once the account's local signing ``key`` is stored.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import random
import re
import string
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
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

    def __init__(self, message: str, *, unreachable: bool = False) -> None:
        super().__init__(message)
        self.unreachable = unreachable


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
    mac_address: str = ""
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
            "mac_address": self.mac_address,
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
            mac_address=str(data.get("mac_address", "")),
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


def rgb_int_to_tuple(rgb: int) -> tuple[int, int, int]:
    """Unpack a 24-bit Meross RGB integer into (r, g, b) 0..255 components."""
    val = int(rgb) & 0xFFFFFF
    return ((val >> 16) & 0xFF, (val >> 8) & 0xFF, val & 0xFF)


def rgb_int_to_hex(rgb: int) -> str:
    """Format a 24-bit RGB integer as '#RRGGBB'."""
    return f"#{int(rgb) & 0xFFFFFF:06X}"


def interpolate_rgb(start_rgb: int, end_rgb: int, t: float) -> int:
    """Linearly interpolate between two 24-bit RGB colors for ``t`` in [0, 1]."""
    clamped = max(0.0, min(1.0, float(t)))
    r1, g1, b1 = rgb_int_to_tuple(start_rgb)
    r2, g2, b2 = rgb_int_to_tuple(end_rgb)
    r = round(r1 + (r2 - r1) * clamped)
    g = round(g1 + (g2 - g1) * clamped)
    b = round(b1 + (b2 - b1) * clamped)
    return rgb_tuple_to_int(r, g, b)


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
        mac_address=normalize_mac(str(hardware.get("macAddress", ""))),
        firmware=str(firmware.get("version", "")),
    )


def normalize_mac(mac: str) -> str:
    """Normalize a MAC address to lowercase colon-separated form (aa:bb:cc:dd:ee:ff)."""
    hex_chars = re.sub(r"[^0-9a-fA-F]", "", mac or "").lower()
    if len(hex_chars) != 12:
        return ""
    return ":".join(hex_chars[i : i + 2] for i in range(0, 12, 2))


def parse_arp_table_output(text: str) -> dict[str, str]:
    """Parse `arp -a` or `/proc/net/arp` output into `{normalized_mac: ipv4}`."""
    mapping: dict[str, str] = {}
    pattern = re.compile(
        r"(\d{1,3}(?:\.\d{1,3}){3})\s+.*?([0-9a-fA-F]{2}(?:[:-][0-9a-fA-F]{2}){5})"
    )
    for line in text.splitlines():
        m = pattern.search(line)
        if not m:
            continue
        ip_str, mac_raw = m.group(1), m.group(2)
        mac = normalize_mac(mac_raw)
        if mac and mac != "ff:ff:ff:ff:ff:ff":
            mapping[mac] = ip_str
    return mapping


def find_ip_by_mac_in_arp(target_mac: str) -> str | None:
    """Look up a device's current LAN IPv4 by MAC address in the OS ARP cache."""
    norm = normalize_mac(target_mac)
    if not norm:
        return None
    proc_arp = Path("/proc/net/arp")
    if proc_arp.exists():
        try:
            mapping = parse_arp_table_output(proc_arp.read_text(encoding="utf-8", errors="ignore"))
            if norm in mapping:
                return mapping[norm]
        except Exception:
            pass
    try:
        out = subprocess.check_output(["arp", "-a"], text=True, timeout=3, stderr=subprocess.DEVNULL)
        mapping = parse_arp_table_output(out)
        return mapping.get(norm)
    except Exception:
        return None


async def rediscover_meross_ip(
    *,
    key: str,
    target_uuid: str = "",
    target_mac: str = "",
    hint_ip: str = "",
    timeout_s: float = 1.2,
) -> tuple[str, MerossLightState] | None:
    """Locate a Meross strip on the local /24 subnet after a DHCP IP change.

    1. Fast path: checks the OS ARP cache for ``target_mac`` and verifies via HTTP.
    2. Fallback: bounded async sweep of the /24 subnet matching ``target_uuid`` or ``target_mac``.
    """
    norm_uuid = target_uuid.strip().lower()
    norm_mac = normalize_mac(target_mac)
    if not norm_uuid and not norm_mac:
        return None

    async def _probe_candidate(session: aiohttp.ClientSession, ip: str) -> tuple[str, MerossLightState] | None:
        client = MerossLocalLight(ip, key, timeout_s=timeout_s, session=session)
        try:
            snap = await client.get_state()
        except MerossError:
            return None
        if norm_uuid and snap.uuid.lower() == norm_uuid:
            return ip, snap
        if norm_mac and normalize_mac(snap.mac_address) == norm_mac:
            return ip, snap
        return None

    connector = aiohttp.TCPConnector(limit=48, force_close=True)
    async with aiohttp.ClientSession(connector=connector) as session:
        # 1. Fast ARP lookup by MAC address.
        if norm_mac:
            arp_ip = await asyncio.to_thread(find_ip_by_mac_in_arp, norm_mac)
            if arp_ip and arp_ip != hint_ip:
                hit = await _probe_candidate(session, arp_ip)
                if hit is not None:
                    logger.info("Rediscovered Meross strip via ARP cache at %s", arp_ip)
                    return hit

        # 2. Bounded /24 subnet sweep around hint_ip.
        try:
            net = ipaddress.ip_network(f"{hint_ip}/24", strict=False)
        except ValueError:
            return None

        sem = asyncio.Semaphore(48)
        found: tuple[str, MerossLightState] | None = None

        async def _worker(ip: str) -> None:
            nonlocal found
            if found is not None:
                return
            async with sem:
                if found is not None:
                    return
                hit = await _probe_candidate(session, ip)
                if hit is not None:
                    found = hit

        candidates = [str(h) for h in net.hosts() if str(h) != hint_ip]
        tasks = [asyncio.create_task(_worker(ip)) for ip in candidates]
        try:
            for coro in asyncio.as_completed(tasks):
                await coro
                if found is not None:
                    break
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        if found is not None:
            logger.info("Rediscovered Meross strip via LAN sweep at %s", found[0])
        return found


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
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise MerossError(
                f"Cannot reach Meross strip at {self.host}: {exc}",
                unreachable=True,
            ) from exc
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
