"""Telemetry-driven Zwift power/HR zone lighting controller.

Consumes live power (W) and heart rate (BPM) from WattBridge's TelemetryTracker
and drives a local Meross Wi-Fi light strip with:
  - 3-second rolling power smoothing and rate-limited updates
  - Automatic pre-ride state capture before WattBridge's first light change
  - Dim warm-white ambient state when idle after a ride
  - One-click revert back to the saved pre-ride strip state
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from wattbridge.config import MerossLightConfig
from wattbridge.meross import (
    MerossError,
    MerossLightState,
    MerossLocalLight,
    hex_to_rgb_int,
    rediscover_meross_ip,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ZoneDefinition:
    zone: int
    name: str
    color_hex: str
    rgb_int: int


POWER_ZONES: tuple[ZoneDefinition, ...] = (
    ZoneDefinition(1, "Z1 Recovery", "#94A3B8", hex_to_rgb_int("#94A3B8")),
    ZoneDefinition(2, "Z2 Endurance", "#2563EB", hex_to_rgb_int("#2563EB")),
    ZoneDefinition(3, "Z3 Tempo", "#16A34A", hex_to_rgb_int("#16A34A")),
    ZoneDefinition(4, "Z4 Threshold", "#EAB308", hex_to_rgb_int("#EAB308")),
    ZoneDefinition(5, "Z5 VO2 Max", "#F97316", hex_to_rgb_int("#F97316")),
    ZoneDefinition(6, "Z6 Anaerobic", "#EF4444", hex_to_rgb_int("#EF4444")),
)

HR_ZONES: tuple[ZoneDefinition, ...] = (
    ZoneDefinition(1, "Z1 Easy", "#94A3B8", hex_to_rgb_int("#94A3B8")),
    ZoneDefinition(2, "Z2 Aerobic", "#2563EB", hex_to_rgb_int("#2563EB")),
    ZoneDefinition(3, "Z3 Tempo", "#16A34A", hex_to_rgb_int("#16A34A")),
    ZoneDefinition(4, "Z4 Threshold", "#F97316", hex_to_rgb_int("#F97316")),
    ZoneDefinition(5, "Z5 Max", "#EF4444", hex_to_rgb_int("#EF4444")),
)

WARM_WHITE_PREVIEW_HEX = "#FFD2A1"
ACTIVE_POWER_THRESHOLD_W = 15
ACTIVE_HR_THRESHOLD_BPM = 45
MIN_SEND_INTERVAL_S = 1.0


def classify_power_zone(watts: float, ftp: int) -> ZoneDefinition:
    """Classify power (W) into classic Zwift 6-zone FTP colors."""
    effective_ftp = max(50, int(ftp))
    pct = (watts / effective_ftp) * 100.0
    if pct < 60.0:
        return POWER_ZONES[0]
    if pct < 76.0:
        return POWER_ZONES[1]
    if pct < 90.0:
        return POWER_ZONES[2]
    if pct < 105.0:
        return POWER_ZONES[3]
    if pct < 119.0:
        return POWER_ZONES[4]
    return POWER_ZONES[5]


def classify_hr_zone(bpm: float, max_hr: int) -> ZoneDefinition:
    """Classify heart rate (BPM) into 5-zone %MaxHR colors."""
    effective_max = max(100, int(max_hr))
    pct = (bpm / effective_max) * 100.0
    if pct < 60.0:
        return HR_ZONES[0]
    if pct < 70.0:
        return HR_ZONES[1]
    if pct < 80.0:
        return HR_ZONES[2]
    if pct < 90.0:
        return HR_ZONES[3]
    return HR_ZONES[4]


LightClientFactory = Callable[[str, str], MerossLocalLight]
RediscoverFn = Callable[[str, str, str, str], Awaitable[tuple[str, MerossLightState] | None]]
REDISCOVER_COOLDOWN_S = 60.0


async def _default_rediscover(
    key: str,
    target_uuid: str,
    target_mac: str,
    hint_ip: str,
) -> tuple[str, MerossLightState] | None:
    return await rediscover_meross_ip(
        key=key,
        target_uuid=target_uuid,
        target_mac=target_mac,
        hint_ip=hint_ip,
    )


class ZoneLightController:
    """Async controller that maps live WattBridge telemetry to a Meross light strip."""

    def __init__(
        self,
        config: MerossLightConfig,
        *,
        on_config_updated: Callable[[MerossLightConfig], None] | None = None,
        on_saved_state_changed: Callable[[dict[str, Any] | None], None] | None = None,
        client_factory: LightClientFactory | None = None,
        rediscover_fn: RediscoverFn | None = None,
    ) -> None:
        self.config = config
        self._on_config_updated = on_config_updated
        self._on_saved_state_changed = on_saved_state_changed
        self._client_factory = client_factory or (lambda host, key: MerossLocalLight(host, key))
        self._rediscover_fn = rediscover_fn or _default_rediscover

        self._lock = asyncio.Lock()
        self._power_window: deque[tuple[float, float]] = deque(maxlen=30)
        self._last_active_ts: float | None = None
        self._last_send_ts: float = 0.0
        self._last_rediscover_ts: float = -REDISCOVER_COOLDOWN_S
        self._last_applied_key: tuple[Any, ...] | None = None
        self._session_active: bool = False
        self._paused_by_revert: bool = False

        self.phase: str = "disabled"  # disabled | standby | active | idle_ambient | reverted | error
        self.connected: bool = False
        self.last_contact_ts: float | None = None
        self.current_zone: ZoneDefinition | None = None
        self.current_color_hex: str | None = None
        self.current_metric_label: str | None = None
        self.last_error: str | None = None
        self.strip_model: str = ""
        self.saved_state: MerossLightState | None = MerossLightState.from_dict(config.saved_state)

    def _make_client(self) -> MerossLocalLight:
        return self._client_factory(self.config.host, self.config.key)

    def _record_strip_identity(self, snap: MerossLightState) -> None:
        changed = False
        if snap.model:
            self.strip_model = snap.model
        if snap.uuid and snap.uuid != self.config.device_uuid:
            self.config.device_uuid = snap.uuid
            changed = True
        if snap.mac_address and snap.mac_address != self.config.mac_address:
            self.config.mac_address = snap.mac_address
            changed = True
        self.connected = True
        self.last_contact_ts = time.monotonic()
        self.last_error = None
        if changed and self._on_config_updated is not None:
            self._on_config_updated(self.config)

    async def _try_rediscover(self, *, now: float | None = None, force: bool = False) -> bool:
        """Attempt to relocate the strip if its DHCP IP changed."""
        ts = time.monotonic() if now is None else now
        if not force and (ts - self._last_rediscover_ts) < REDISCOVER_COOLDOWN_S:
            return False
        if not self.config.key or (not self.config.device_uuid and not self.config.mac_address):
            return False

        self._last_rediscover_ts = ts
        old_host = self.config.host
        result = await self._rediscover_fn(
            self.config.key,
            self.config.device_uuid,
            self.config.mac_address,
            old_host,
        )
        if result is None:
            return False
        new_ip, snap = result
        self.config.host = new_ip
        self._record_strip_identity(snap)
        if self._on_config_updated is not None:
            self._on_config_updated(self.config)
        logger.info("Meross strip IP updated automatically: %s -> %s", old_host, new_ip)
        return True

    async def _run_with_rediscover(
        self,
        action: Callable[[MerossLocalLight], Awaitable[Any]],
        *,
        now: float | None = None,
        force_rediscover: bool = False,
    ) -> Any:
        """Execute a MerossLocalLight call, auto-rediscovering IP once if unreachable."""
        try:
            res = await action(self._make_client())
            self.connected = True
            self.last_contact_ts = time.monotonic()
            self.last_error = None
            return res
        except MerossError as exc:
            self.connected = False
            if exc.unreachable and await self._try_rediscover(now=now, force=force_rediscover):
                res = await action(self._make_client())
                self.connected = True
                self.last_contact_ts = time.monotonic()
                self.last_error = None
                return res
            raise

    def update_config(self, config: MerossLightConfig) -> None:
        self.config = config
        if config.saved_state is not None and self.saved_state is None:
            self.saved_state = MerossLightState.from_dict(config.saved_state)
        self._last_applied_key = None
        if not config.enabled:
            self.phase = "disabled"
            self.current_zone = None
            self.current_color_hex = None
            self.current_metric_label = None
        elif self.phase == "disabled":
            self.phase = "standby"
            self._paused_by_revert = False

    def _smoothed_power(self, watts: int | None, now: float) -> float | None:
        if watts is not None:
            self._power_window.append((now, float(watts)))
        cutoff = now - 3.0
        while self._power_window and self._power_window[0][0] < cutoff:
            self._power_window.popleft()
        if not self._power_window:
            return None
        return sum(v for _, v in self._power_window) / len(self._power_window)

    async def _capture_pre_ride_state(self, *, now: float | None = None) -> None:
        """Read and store the strip's pre-ride state once before WattBridge touches it."""
        if self._session_active and self.saved_state is not None:
            return
        try:
            snap: MerossLightState = await self._run_with_rediscover(
                lambda c: c.get_state(),
                now=now,
            )
            self._record_strip_identity(snap)
            self.saved_state = snap
            self.config.saved_state = snap.to_dict()
            if self._on_saved_state_changed is not None:
                self._on_saved_state_changed(self.config.saved_state)
            logger.info("Captured Meross pre-ride light state: %s", snap.summary())
        except MerossError as exc:
            logger.warning("Could not read pre-ride Meross state before update: %s", exc)

    async def tick(self, telemetry: dict[str, Any], *, now: float | None = None) -> None:
        """Evaluate latest telemetry and update the strip if needed."""
        ts = time.monotonic() if now is None else now
        if not self.config.enabled:
            self.phase = "disabled"
            return
        if not self.config.host or not self.config.key:
            self.phase = "standby"
            return

        mode = self.config.mode
        raw_watts = telemetry.get("power_watts")
        raw_hr = telemetry.get("heart_rate_bpm")
        smoothed_w = self._smoothed_power(raw_watts, ts)

        target_zone: ZoneDefinition | None = None
        metric_label: str | None = None
        is_active = False

        if mode == "hr":
            if raw_hr is not None and raw_hr >= ACTIVE_HR_THRESHOLD_BPM:
                is_active = True
                target_zone = classify_hr_zone(float(raw_hr), self.config.max_hr)
                metric_label = f"{int(raw_hr)} BPM"
        else:
            if smoothed_w is not None and smoothed_w >= ACTIVE_POWER_THRESHOLD_W:
                is_active = True
                target_zone = classify_power_zone(smoothed_w, self.config.ftp)
                metric_label = f"{int(round(smoothed_w))} W"

        # If the user manually reverted, stay reverted until they pedal/resume again
        # after an idle gap or re-enable.
        if self._paused_by_revert:
            if not is_active:
                self._paused_by_revert = False
            else:
                return

        if is_active and target_zone is not None:
            self._last_active_ts = ts
            self.current_zone = target_zone
            self.current_color_hex = target_zone.color_hex
            self.current_metric_label = metric_label
            desired_key = ("zone", target_zone.zone, target_zone.rgb_int, self.config.brightness)
            if desired_key == self._last_applied_key:
                self.phase = "active"
                return
            if (ts - self._last_send_ts) < MIN_SEND_INTERVAL_S:
                return

            async with self._lock:
                if not self._session_active:
                    await self._capture_pre_ride_state(now=ts)
                    self._session_active = True
                try:
                    await self._run_with_rediscover(
                        lambda c: c.set_rgb(target_zone.rgb_int, luminance=self.config.brightness, turn_on=True),
                        now=ts,
                    )
                    self._last_applied_key = desired_key
                    self._last_send_ts = ts
                    self.phase = "active"
                    self.last_error = None
                except MerossError as exc:
                    self.phase = "error"
                    self.last_error = str(exc)
                    self._last_send_ts = ts
                    logger.warning("Meross zone update failed: %s", exc)
            return

        # Not actively riding: if we had an active session and idle timeout elapsed,
        # dim to warm-white ambient.
        if self._session_active and self._last_active_ts is not None:
            idle_elapsed = ts - self._last_active_ts
            if idle_elapsed >= max(5, int(self.config.idle_timeout_s)):
                desired_key = ("idle_ambient", self.config.idle_brightness)
                self.current_zone = None
                self.current_color_hex = WARM_WHITE_PREVIEW_HEX
                self.current_metric_label = "Idle · Warm White"
                if desired_key == self._last_applied_key:
                    self.phase = "idle_ambient"
                    return
                if (ts - self._last_send_ts) < MIN_SEND_INTERVAL_S:
                    return
                async with self._lock:
                    try:
                        await self._run_with_rediscover(
                            lambda c: c.set_warm_white(
                                luminance=self.config.idle_brightness,
                                temperature=15,
                                turn_on=True,
                            ),
                            now=ts,
                        )
                        self._last_applied_key = desired_key
                        self._last_send_ts = ts
                        self.phase = "idle_ambient"
                        self.last_error = None
                    except MerossError as exc:
                        self.phase = "error"
                        self.last_error = str(exc)
                        self._last_send_ts = ts
                        logger.warning("Meross idle warm-white update failed: %s", exc)
            return

        self.phase = "standby"
        self.current_zone = None
        self.current_color_hex = None
        self.current_metric_label = None

    async def probe_strip(self, *, force_rediscover: bool = True) -> MerossLightState:
        """Read current strip state to verify IP + key connectivity."""
        async with self._lock:
            try:
                snap: MerossLightState = await self._run_with_rediscover(
                    lambda c: c.get_state(),
                    force_rediscover=force_rediscover,
                )
            except MerossError as exc:
                self.last_error = str(exc)
                raise
            self._record_strip_identity(snap)
            if self.saved_state is None:
                self.saved_state = snap
                self.config.saved_state = snap.to_dict()
                if self._on_saved_state_changed is not None:
                    self._on_saved_state_changed(self.config.saved_state)
            return snap

    async def test_sequence(self) -> MerossLightState:
        """Capture current state, cycle 4 zone colors, and restore."""
        async with self._lock:
            before: MerossLightState = await self._run_with_rediscover(
                lambda c: c.get_state(),
                force_rediscover=True,
            )
            self._record_strip_identity(before)
            if self.saved_state is None:
                self.saved_state = before
                self.config.saved_state = before.to_dict()
                if self._on_saved_state_changed is not None:
                    self._on_saved_state_changed(self.config.saved_state)

            client = self._make_client()
            preview_zones = (POWER_ZONES[1], POWER_ZONES[2], POWER_ZONES[4], POWER_ZONES[5])
            try:
                for z in preview_zones:
                    await client.set_rgb(z.rgb_int, luminance=self.config.brightness, turn_on=True)
                    await asyncio.sleep(0.75)
            finally:
                await client.restore_state(before)
            self._last_applied_key = None
            self.last_contact_ts = time.monotonic()
            self.last_error = None
            return before

    async def revert(self) -> MerossLightState:
        """Restore the saved pre-ride light strip state."""
        async with self._lock:
            if self.saved_state is None:
                raise MerossError("No previous light state has been captured yet")
            saved = self.saved_state
            await self._run_with_rediscover(
                lambda c: c.restore_state(saved),
                force_rediscover=True,
            )
            self._session_active = False
            self._last_applied_key = None
            self._paused_by_revert = True
            self.phase = "reverted"
            self.current_zone = None
            self.current_color_hex = saved.rgb_hex() if saved.onoff else None
            self.current_metric_label = f"Reverted ({saved.summary()})"
            self.last_error = None
            logger.info("Reverted Meross strip to saved state: %s", saved.summary())
            return saved

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "enabled": self.config.enabled,
            "configured": bool(self.config.host and self.config.key),
            "connected": self.connected,
            "host": self.config.host,
            "has_key": bool(self.config.key),
            "device_uuid": self.config.device_uuid,
            "mac_address": self.config.mac_address,
            "mode": self.config.mode,
            "ftp": self.config.ftp,
            "max_hr": self.config.max_hr,
            "brightness": self.config.brightness,
            "idle_brightness": self.config.idle_brightness,
            "idle_timeout_s": self.config.idle_timeout_s,
            "phase": self.phase,
            "zone": self.current_zone.zone if self.current_zone else None,
            "zone_name": self.current_zone.name if self.current_zone else None,
            "color_hex": self.current_color_hex,
            "metric_label": self.current_metric_label,
            "strip_model": self.strip_model or (self.saved_state.model if self.saved_state else ""),
            "has_saved_state": self.saved_state is not None,
            "saved_state_summary": self.saved_state.summary() if self.saved_state else None,
            "last_error": self.last_error,
        }
