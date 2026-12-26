"""Telemetry-driven Zwift power/HR zone lighting controller.

Consumes live power (W) and heart rate (BPM) from WattBridge's TelemetryTracker
and drives a local Meross Wi-Fi light strip with:
  - Persistent HTTP keep-alive session (skips redundant ToggleX when already on)
  - Smooth software RGB crossfade transitions (smoothstep, cancellable mid-fade)
  - Configurable power smoothing window + zone-boundary hysteresis (no flicker)
  - Optional continuous color gradient mode across %FTP / %MaxHR
  - Automatic pre-ride state capture before WattBridge's first light change
  - Dim warm-white ambient state when idle after a ride + one-click revert
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import aiohttp

from wattbridge.config import MerossLightConfig
from wattbridge.meross import (
    MerossError,
    MerossLightState,
    MerossLocalLight,
    hex_to_rgb_int,
    interpolate_rgb,
    rediscover_meross_ip,
    rgb_int_to_hex,
    rgb_int_to_tuple,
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

# Upper boundaries in %FTP / %MaxHR for zones 1..N-1.
POWER_BOUNDARIES_PCT: tuple[float, ...] = (60.0, 76.0, 90.0, 105.0, 119.0)
HR_BOUNDARIES_PCT: tuple[float, ...] = (60.0, 70.0, 80.0, 90.0)

# Gradient anchor points (%FTP or %MaxHR -> RGB) for continuous color blending.
POWER_GRADIENT_STOPS: tuple[tuple[float, int], ...] = (
    (45.0, POWER_ZONES[0].rgb_int),
    (68.0, POWER_ZONES[1].rgb_int),
    (83.0, POWER_ZONES[2].rgb_int),
    (97.0, POWER_ZONES[3].rgb_int),
    (112.0, POWER_ZONES[4].rgb_int),
    (128.0, POWER_ZONES[5].rgb_int),
)
HR_GRADIENT_STOPS: tuple[tuple[float, int], ...] = (
    (52.0, HR_ZONES[0].rgb_int),
    (65.0, HR_ZONES[1].rgb_int),
    (75.0, HR_ZONES[2].rgb_int),
    (85.0, HR_ZONES[3].rgb_int),
    (95.0, HR_ZONES[4].rgb_int),
)

WARM_WHITE_PREVIEW_HEX = "#FFD2A1"
ACTIVE_POWER_THRESHOLD_W = 15
ACTIVE_HR_THRESHOLD_BPM = 45
MIN_SEND_INTERVAL_S = 0.5
POWER_HYSTERESIS_PCT = 3.0
HR_HYSTERESIS_PCT = 2.0
FADE_STEP_INTERVAL_S = 0.14  # ~7 updates/sec max — smooth and gentle on Meross Wi-Fi MCU
GRADIENT_COLOR_DELTA_THRESHOLD = 10  # min Manhattan RGB delta before pushing a gradient step


def _classify_with_hysteresis(
    pct: float,
    zones: tuple[ZoneDefinition, ...],
    boundaries: tuple[float, ...],
    prev_zone: int | None,
    hysteresis_pct: float,
) -> ZoneDefinition:
    """Classify a percentage into a zone with deadband hysteresis around boundaries."""
    raw_idx = 0
    for bound in boundaries:
        if pct >= bound:
            raw_idx += 1
        else:
            break

    if prev_zone is None or not (1 <= prev_zone <= len(zones)):
        return zones[raw_idx]

    prev_idx = prev_zone - 1
    if raw_idx == prev_idx:
        return zones[prev_idx]

    # Moving up: require crossing boundary + hysteresis/2 (or full boundary if jumping >1 zone).
    if raw_idx == prev_idx + 1:
        upper_bound = boundaries[prev_idx]
        if pct < upper_bound + (hysteresis_pct * 0.5):
            return zones[prev_idx]
    # Moving down: require dropping below boundary - hysteresis.
    elif raw_idx == prev_idx - 1:
        lower_bound = boundaries[prev_idx - 1]
        if pct > lower_bound - hysteresis_pct:
            return zones[prev_idx]

    return zones[raw_idx]


def classify_power_zone(
    watts: float,
    ftp: int,
    *,
    prev_zone: int | None = None,
    hysteresis_pct: float = POWER_HYSTERESIS_PCT,
) -> ZoneDefinition:
    """Classify power (W) into classic Zwift 6-zone FTP colors (with optional hysteresis)."""
    effective_ftp = max(50, int(ftp))
    pct = (watts / effective_ftp) * 100.0
    return _classify_with_hysteresis(pct, POWER_ZONES, POWER_BOUNDARIES_PCT, prev_zone, hysteresis_pct)


def classify_hr_zone(
    bpm: float,
    max_hr: int,
    *,
    prev_zone: int | None = None,
    hysteresis_pct: float = HR_HYSTERESIS_PCT,
) -> ZoneDefinition:
    """Classify heart rate (BPM) into 5-zone %MaxHR colors (with optional hysteresis)."""
    effective_max = max(100, int(max_hr))
    pct = (bpm / effective_max) * 100.0
    return _classify_with_hysteresis(pct, HR_ZONES, HR_BOUNDARIES_PCT, prev_zone, hysteresis_pct)


def _sample_gradient(pct: float, stops: tuple[tuple[float, int], ...]) -> int:
    if pct <= stops[0][0]:
        return stops[0][1]
    if pct >= stops[-1][0]:
        return stops[-1][1]
    for i in range(len(stops) - 1):
        p0, c0 = stops[i]
        p1, c1 = stops[i + 1]
        if p0 <= pct <= p1:
            t = (pct - p0) / max(0.001, p1 - p0)
            return interpolate_rgb(c0, c1, t)
    return stops[-1][1]


def compute_gradient_rgb(value: float, reference: int, *, mode: str) -> int:
    """Compute a continuous blended RGB color for power (%FTP) or heart rate (%MaxHR)."""
    if mode == "hr":
        pct = (value / max(100, int(reference))) * 100.0
        return _sample_gradient(pct, HR_GRADIENT_STOPS)
    pct = (value / max(50, int(reference))) * 100.0
    return _sample_gradient(pct, POWER_GRADIENT_STOPS)


def rgb_distance(rgb_a: int, rgb_b: int) -> int:
    """Manhattan RGB distance (0..765) for perceptually gating gradient updates."""
    r1, g1, b1 = rgb_int_to_tuple(rgb_a)
    r2, g2, b2 = rgb_int_to_tuple(rgb_b)
    return abs(r1 - r2) + abs(g1 - g2) + abs(b1 - b2)


def smoothstep(t: float) -> float:
    """Cubic Hermite ease-in-out curve for natural LED crossfades."""
    x = max(0.0, min(1.0, t))
    return x * x * (3.0 - 2.0 * x)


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
        self._client_factory = client_factory
        self._rediscover_fn = rediscover_fn or _default_rediscover

        self._http_session: aiohttp.ClientSession | None = None
        self._lock = asyncio.Lock()
        self._fade_task: asyncio.Task[None] | None = None
        self._power_window: deque[tuple[float, float]] = deque(maxlen=120)
        self._last_active_ts: float | None = None
        self._last_send_ts: float = 0.0
        self._last_rediscover_ts: float = -REDISCOVER_COOLDOWN_S
        self._last_applied_key: tuple[Any, ...] | None = None
        self._displayed_rgb: int | None = None
        self._strip_powered_on: bool = False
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

    def _get_session(self) -> aiohttp.ClientSession:
        if self._http_session is None or self._http_session.closed:
            connector = aiohttp.TCPConnector(limit=4, keepalive_timeout=30.0)
            self._http_session = aiohttp.ClientSession(connector=connector)
        return self._http_session

    def _make_client(self) -> MerossLocalLight:
        if self._client_factory is not None:
            return self._client_factory(self.config.host, self.config.key)
        return MerossLocalLight(
            self.config.host,
            self.config.key,
            session=self._get_session(),
        )

    async def aclose(self) -> None:
        """Cancel any active fade task and close the persistent HTTP session."""
        await self._cancel_fade()
        if self._http_session is not None and not self._http_session.closed:
            await self._http_session.close()
        self._http_session = None

    async def _cancel_fade(self) -> None:
        if self._fade_task is not None and not self._fade_task.done():
            self._fade_task.cancel()
            await asyncio.gather(self._fade_task, return_exceptions=True)
        self._fade_task = None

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
        self._strip_powered_on = bool(snap.onoff)
        if snap.onoff and snap.rgb is not None and self._displayed_rgb is None:
            self._displayed_rgb = snap.rgb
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
            if self._fade_task is not None and not self._fade_task.done():
                self._fade_task.cancel()
        elif self.phase == "disabled":
            self.phase = "standby"
            self._paused_by_revert = False

    def _smoothed_power(self, watts: int | None, now: float) -> float | None:
        if watts is not None:
            self._power_window.append((now, float(watts)))
        window_s = max(1.0, float(self.config.power_smoothing_s))
        cutoff = now - window_s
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

    async def _send_rgb_step(self, rgb: int, luminance: int, *, now: float | None = None) -> None:
        need_toggle = not self._strip_powered_on
        await self._run_with_rediscover(
            lambda c: c.set_rgb(rgb, luminance=luminance, turn_on=need_toggle),
            now=now,
        )
        self._strip_powered_on = True
        self._displayed_rgb = rgb

    async def _run_rgb_fade(self, start_rgb: int, target_rgb: int, luminance: int, duration_s: float) -> None:
        steps = max(2, min(16, int(round(duration_s / FADE_STEP_INTERVAL_S))))
        step_delay = duration_s / steps
        for i in range(1, steps + 1):
            t = smoothstep(i / steps)
            step_rgb = target_rgb if i == steps else interpolate_rgb(start_rgb, target_rgb, t)
            async with self._lock:
                try:
                    await self._send_rgb_step(step_rgb, luminance)
                except MerossError as exc:
                    self.phase = "error"
                    self.last_error = str(exc)
                    logger.warning("Meross fade step failed: %s", exc)
                    return
            if i < steps:
                await asyncio.sleep(step_delay)

    async def _apply_rgb_smoothly(self, target_rgb: int, luminance: int, *, ts: float) -> None:
        await self._cancel_fade()
        duration_s = max(0.0, float(self.config.transition_s))
        start_rgb = self._displayed_rgb

        # Instant snap when transition_s == 0 or we don't have a starting RGB yet.
        if duration_s <= 0.05 or start_rgb is None or start_rgb == target_rgb or not self._strip_powered_on:
            async with self._lock:
                if not self._session_active:
                    await self._capture_pre_ride_state(now=ts)
                    self._session_active = True
                await self._send_rgb_step(target_rgb, luminance, now=ts)
            return

        async with self._lock:
            if not self._session_active:
                await self._capture_pre_ride_state(now=ts)
                self._session_active = True

        # Kick off cancellable background crossfade so tick() stays responsive.
        self._fade_task = asyncio.create_task(
            self._run_rgb_fade(start_rgb, target_rgb, luminance, duration_s),
            name="meross-rgb-fade",
        )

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

        prev_zone_num = self.current_zone.zone if self.current_zone is not None else None
        target_zone: ZoneDefinition | None = None
        target_rgb: int | None = None
        metric_label: str | None = None
        is_active = False

        if mode == "hr":
            if raw_hr is not None and raw_hr >= ACTIVE_HR_THRESHOLD_BPM:
                is_active = True
                target_zone = classify_hr_zone(float(raw_hr), self.config.max_hr, prev_zone=prev_zone_num)
                target_rgb = (
                    compute_gradient_rgb(float(raw_hr), self.config.max_hr, mode="hr")
                    if self.config.color_style == "gradient"
                    else target_zone.rgb_int
                )
                metric_label = f"{int(raw_hr)} BPM"
        else:
            if smoothed_w is not None and smoothed_w >= ACTIVE_POWER_THRESHOLD_W:
                is_active = True
                target_zone = classify_power_zone(smoothed_w, self.config.ftp, prev_zone=prev_zone_num)
                target_rgb = (
                    compute_gradient_rgb(smoothed_w, self.config.ftp, mode="power")
                    if self.config.color_style == "gradient"
                    else target_zone.rgb_int
                )
                metric_label = f"{int(round(smoothed_w))} W"

        # If the user manually reverted, stay reverted until they stop & restart a ride.
        if self._paused_by_revert:
            if not is_active:
                self._paused_by_revert = False
            else:
                return

        if is_active and target_zone is not None and target_rgb is not None:
            self._last_active_ts = ts
            self.current_zone = target_zone
            self.current_color_hex = rgb_int_to_hex(target_rgb)
            self.current_metric_label = metric_label

            if self.config.color_style == "gradient":
                if (
                    self._displayed_rgb is not None
                    and self._last_applied_key is not None
                    and self._last_applied_key[0] == "gradient"
                    and self._last_applied_key[2] == self.config.brightness
                    and rgb_distance(self._displayed_rgb, target_rgb) < GRADIENT_COLOR_DELTA_THRESHOLD
                ):
                    self.phase = "active"
                    return
                desired_key: tuple[Any, ...] = ("gradient", target_rgb, self.config.brightness)
            else:
                desired_key = ("zone", target_zone.zone, target_rgb, self.config.brightness)
                if desired_key == self._last_applied_key:
                    self.phase = "active"
                    return

            if (ts - self._last_send_ts) < MIN_SEND_INTERVAL_S:
                return

            try:
                await self._apply_rgb_smoothly(target_rgb, self.config.brightness, ts=ts)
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
                await self._cancel_fade()
                async with self._lock:
                    try:
                        need_toggle = not self._strip_powered_on
                        await self._run_with_rediscover(
                            lambda c: c.set_warm_white(
                                luminance=self.config.idle_brightness,
                                temperature=15,
                                turn_on=need_toggle,
                            ),
                            now=ts,
                        )
                        self._strip_powered_on = True
                        self._displayed_rgb = None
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
        """Capture current state, smoothly cycle 4 zone colors, and restore."""
        await self._cancel_fade()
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
            duration_s = max(0.0, min(1.5, float(self.config.transition_s)))
            prev_rgb: int | None = None
            try:
                if not before.onoff:
                    await client.set_toggle(True)
                    self._strip_powered_on = True
                for z in preview_zones:
                    if prev_rgb is None or duration_s <= 0.05:
                        await client.set_rgb(z.rgb_int, luminance=self.config.brightness, turn_on=False)
                        await asyncio.sleep(0.5)
                    else:
                        steps = max(2, min(10, int(round(duration_s / FADE_STEP_INTERVAL_S))))
                        delay = duration_s / steps
                        for i in range(1, steps + 1):
                            step_rgb = (
                                z.rgb_int
                                if i == steps
                                else interpolate_rgb(prev_rgb, z.rgb_int, smoothstep(i / steps))
                            )
                            await client.set_rgb(step_rgb, luminance=self.config.brightness, turn_on=False)
                            if i < steps:
                                await asyncio.sleep(delay)
                        await asyncio.sleep(0.25)
                    prev_rgb = z.rgb_int
            finally:
                await client.restore_state(before)
                self._strip_powered_on = bool(before.onoff)
                self._displayed_rgb = before.rgb if before.onoff else None
            self._last_applied_key = None
            self.last_contact_ts = time.monotonic()
            self.last_error = None
            return before

    async def revert(self) -> MerossLightState:
        """Restore the saved pre-ride light strip state."""
        await self._cancel_fade()
        async with self._lock:
            if self.saved_state is None:
                raise MerossError("No previous light state has been captured yet")
            saved = self.saved_state
            await self._run_with_rediscover(
                lambda c: c.restore_state(saved),
                force_rediscover=True,
            )
            self._strip_powered_on = bool(saved.onoff)
            self._displayed_rgb = saved.rgb if saved.onoff else None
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
            "color_style": self.config.color_style,
            "ftp": self.config.ftp,
            "max_hr": self.config.max_hr,
            "brightness": self.config.brightness,
            "idle_brightness": self.config.idle_brightness,
            "idle_timeout_s": self.config.idle_timeout_s,
            "transition_s": self.config.transition_s,
            "power_smoothing_s": self.config.power_smoothing_s,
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
