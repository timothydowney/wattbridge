"""Lightweight BLE fitness telemetry decoders & in-memory log ring buffer.

Decodes standard Bluetooth SIG cycling/HR notifications flowing through WattBridge so
the Web UI and CLI diagnostics can confirm live Watts, Cadence (RPM), Heart Rate (BPM),
and Zwift Virtual Shifting activity without interfering with raw DirCon passthrough.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import struct
import time
from typing import Any

HRS_MEASUREMENT_UUID = "00002a37-0000-1000-8000-00805f9b34fb"
CSC_MEASUREMENT_UUID = "00002a5b-0000-1000-8000-00805f9b34fb"
CPS_MEASUREMENT_UUID = "00002a63-0000-1000-8000-00805f9b34fb"
FTMS_INDOOR_BIKE_UUID = "00002ad2-0000-1000-8000-00805f9b34fb"
ZWIFT_ASYNC_UUID = "00000002-19ca-4651-86e5-fa29dcdd09d1"
ZWIFT_SYNC_RX_UUID = "00000003-19ca-4651-86e5-fa29dcdd09d1"
ZWIFT_SYNC_TX_UUID = "00000004-19ca-4651-86e5-fa29dcdd09d1"


@dataclass(frozen=True)
class CyclingPowerSample:
    power_watts: int
    crank_revolutions: int | None = None
    last_crank_event_time: int | None = None


@dataclass(frozen=True)
class CscSample:
    wheel_revolutions: int | None = None
    last_wheel_event_time: int | None = None
    crank_revolutions: int | None = None
    last_crank_event_time: int | None = None


@dataclass(frozen=True)
class FtmsIndoorBikeSample:
    cadence_rpm: float | None = None
    power_watts: int | None = None


def parse_heart_rate(data: bytes) -> int | None:
    """Parse Bluetooth SIG Heart Rate Measurement (0x2A37) -> BPM."""
    if len(data) < 2:
        return None
    flags = data[0]
    is_uint16 = bool(flags & 0x01)
    if is_uint16:
        if len(data) < 3:
            return None
        return struct.unpack_from("<H", data, 1)[0]
    return int(data[1])


def parse_cycling_power(data: bytes) -> CyclingPowerSample | None:
    """Parse Bluetooth SIG Cycling Power Measurement (0x2A63)."""
    if len(data) < 4:
        return None
    flags, power_watts = struct.unpack_from("<Hh", data, 0)
    offset = 4

    # Skip optional fields preceding Crank Revolution Data per BT SIG CPS spec.
    if flags & 0x0001:  # Pedal Power Balance Present (uint8)
        offset += 1
    if flags & 0x0004:  # Accumulated Torque Present (uint16)
        offset += 2
    if flags & 0x0010:  # Wheel Revolution Data Present (uint32 + uint16)
        offset += 6

    crank_revs: int | None = None
    crank_time: int | None = None
    if flags & 0x0020:  # Crank Revolution Data Present (uint16 + uint16)
        if len(data) >= offset + 4:
            crank_revs, crank_time = struct.unpack_from("<HH", data, offset)

    return CyclingPowerSample(
        power_watts=int(power_watts),
        crank_revolutions=crank_revs,
        last_crank_event_time=crank_time,
    )


def parse_csc_measurement(data: bytes) -> CscSample | None:
    """Parse Bluetooth SIG CSC Measurement (0x2A5B)."""
    if len(data) < 1:
        return None
    flags = data[0]
    offset = 1
    wheel_revs: int | None = None
    wheel_time: int | None = None
    crank_revs: int | None = None
    crank_time: int | None = None

    if flags & 0x01:  # Wheel Revolution Data Present
        if len(data) < offset + 6:
            return None
        wheel_revs, wheel_time = struct.unpack_from("<IH", data, offset)
        offset += 6

    if flags & 0x02:  # Crank Revolution Data Present
        if len(data) < offset + 4:
            return None
        crank_revs, crank_time = struct.unpack_from("<HH", data, offset)

    return CscSample(
        wheel_revolutions=wheel_revs,
        last_wheel_event_time=wheel_time,
        crank_revolutions=crank_revs,
        last_crank_event_time=crank_time,
    )


def parse_ftms_indoor_bike(data: bytes) -> FtmsIndoorBikeSample | None:
    """Parse Bluetooth SIG FTMS Indoor Bike Data (0x2AD2) for cadence and power."""
    if len(data) < 2:
        return None
    flags = struct.unpack_from("<H", data, 0)[0]
    offset = 2

    # Bit 0 = More Data (0 means Instantaneous Speed IS present!)
    if not (flags & 0x0001):
        offset += 2  # Instantaneous Speed (uint16)
    if flags & 0x0002:  # Average Speed
        offset += 2

    cadence_rpm: float | None = None
    if flags & 0x0004:  # Instantaneous Cadence (uint16, 0.5 rpm resolution)
        if len(data) < offset + 2:
            return None
        cadence_rpm = struct.unpack_from("<H", data, offset)[0] * 0.5
        offset += 2

    if flags & 0x0008:  # Average Cadence
        offset += 2
    if flags & 0x0010:  # Total Distance (uint24)
        offset += 3
    if flags & 0x0020:  # Resistance Level (sint16)
        offset += 2

    power_watts: int | None = None
    if flags & 0x0040:  # Instantaneous Power (sint16)
        if len(data) < offset + 2:
            return None
        power_watts = int(struct.unpack_from("<h", data, offset)[0])

    return FtmsIndoorBikeSample(cadence_rpm=cadence_rpm, power_watts=power_watts)


class TelemetryTracker:
    """Tracks live decoded watts, cadence, heart rate, and virtual-shifting activity."""

    def __init__(self, stale_timeout_s: float = 5.0) -> None:
        self.stale_timeout_s = stale_timeout_s
        self.power_watts: int | None = None
        self.power_ts: float | None = None
        self.cadence_rpm: float | None = None
        self.cadence_ts: float | None = None
        self.heart_rate_bpm: int | None = None
        self.heart_rate_ts: float | None = None
        self.zvs_last_ts: float | None = None

        self._prev_crank_revs: int | None = None
        self._prev_crank_time: int | None = None
        self._crank_stagnant_since: float | None = None

    def _update_crank_cadence(self, revs: int, event_time: int, now: float) -> None:
        if self._prev_crank_revs is None or self._prev_crank_time is None:
            self._prev_crank_revs = revs
            self._prev_crank_time = event_time
            self._crank_stagnant_since = now
            return

        delta_revs = (revs - self._prev_crank_revs) & 0xFFFF
        delta_time = (event_time - self._prev_crank_time) & 0xFFFF

        if delta_revs > 0 and delta_time > 0:
            # Event time resolution is 1/1024 s for both CPS (0x2A63) and CSC (0x2A5B).
            rpm = (delta_revs / (delta_time / 1024.0)) * 60.0
            if 0.0 <= rpm <= 250.0:
                self.cadence_rpm = round(rpm, 1)
                self.cadence_ts = now
            self._prev_crank_revs = revs
            self._prev_crank_time = event_time
            self._crank_stagnant_since = now
        else:
            if self._crank_stagnant_since is not None and (now - self._crank_stagnant_since) >= 3.0:
                self.cadence_rpm = 0.0
                self.cadence_ts = now

    def ingest_notification(
        self,
        char_uuid: str,
        data: bytes,
        *,
        now: float | None = None,
    ) -> None:
        ts = time.monotonic() if now is None else now
        cu = char_uuid.lower()

        if cu == HRS_MEASUREMENT_UUID:
            bpm = parse_heart_rate(data)
            if bpm is not None:
                self.heart_rate_bpm = bpm
                self.heart_rate_ts = ts
        elif cu == CPS_MEASUREMENT_UUID:
            sample = parse_cycling_power(data)
            if sample is not None:
                self.power_watts = sample.power_watts
                self.power_ts = ts
                if sample.crank_revolutions is not None and sample.last_crank_event_time is not None:
                    self._update_crank_cadence(sample.crank_revolutions, sample.last_crank_event_time, ts)
        elif cu == CSC_MEASUREMENT_UUID:
            sample = parse_csc_measurement(data)
            if sample is not None and sample.crank_revolutions is not None and sample.last_crank_event_time is not None:
                self._update_crank_cadence(sample.crank_revolutions, sample.last_crank_event_time, ts)
        elif cu == FTMS_INDOOR_BIKE_UUID:
            sample = parse_ftms_indoor_bike(data)
            if sample is not None:
                if sample.power_watts is not None:
                    self.power_watts = sample.power_watts
                    self.power_ts = ts
                if sample.cadence_rpm is not None:
                    self.cadence_rpm = round(sample.cadence_rpm, 1)
                    self.cadence_ts = ts
        elif cu in (ZWIFT_ASYNC_UUID, ZWIFT_SYNC_TX_UUID):
            self.zvs_last_ts = ts

    def ingest_write(self, char_uuid: str, *, now: float | None = None) -> None:
        if char_uuid.lower() == ZWIFT_SYNC_RX_UUID:
            self.zvs_last_ts = time.monotonic() if now is None else now

    def snapshot(self, *, now: float | None = None) -> dict[str, Any]:
        ts = time.monotonic() if now is None else now

        def _age(last: float | None) -> float | None:
            if last is None:
                return None
            return round(max(0.0, ts - last), 2)

        power_age = _age(self.power_ts)
        cadence_age = _age(self.cadence_ts)
        hr_age = _age(self.heart_rate_ts)
        zvs_age = _age(self.zvs_last_ts)

        return {
            "power_watts": self.power_watts if (power_age is not None and power_age <= self.stale_timeout_s) else None,
            "power_age_s": power_age,
            "cadence_rpm": self.cadence_rpm if (cadence_age is not None and cadence_age <= self.stale_timeout_s) else None,
            "cadence_age_s": cadence_age,
            "heart_rate_bpm": self.heart_rate_bpm if (hr_age is not None and hr_age <= self.stale_timeout_s) else None,
            "heart_rate_age_s": hr_age,
            "virtual_shifting_active": zvs_age is not None and zvs_age <= 15.0,
            "virtual_shifting_age_s": zvs_age,
        }


class LogRingBuffer(logging.Handler):
    """In-memory ring buffer logging handler for Web UI troubleshooting logs."""

    def __init__(self, max_entries: int = 200) -> None:
        super().__init__()
        self._entries: deque[dict[str, Any]] = deque(maxlen=max_entries)
        self._seq = 0

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._seq += 1
            self._entries.append(
                {
                    "seq": self._seq,
                    "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
                    "level": record.levelname,
                    "logger": record.name,
                    "message": record.getMessage(),
                }
            )
        except Exception:
            self.handleError(record)

    def tail(self, limit: int = 100, since_seq: int = 0) -> list[dict[str, Any]]:
        if since_seq > 0:
            items = [e for e in self._entries if e["seq"] > since_seq]
        else:
            items = list(self._entries)
        if limit > 0:
            return items[-limit:]
        return items

    def clear(self) -> None:
        self._entries.clear()
