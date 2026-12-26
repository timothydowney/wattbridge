import logging
import struct

from wattbridge.telemetry import (
    CPS_MEASUREMENT_UUID,
    CSC_MEASUREMENT_UUID,
    FTMS_INDOOR_BIKE_UUID,
    HRS_MEASUREMENT_UUID,
    ZWIFT_ASYNC_UUID,
    ZWIFT_SYNC_RX_UUID,
    LogRingBuffer,
    TelemetryTracker,
    parse_cycling_power,
    parse_csc_measurement,
    parse_ftms_indoor_bike,
    parse_heart_rate,
)


def test_parse_heart_rate_8bit_and_16bit() -> None:
    # Real Epix Pro Gen 2 packet captured in live test (flags=0x06, bpm=0x56=86)
    assert parse_heart_rate(bytes.fromhex("0656")) == 86
    # 16-bit HR format (flags=0x01, bpm=185)
    assert parse_heart_rate(struct.pack("<BH", 0x01, 185)) == 185
    assert parse_heart_rate(b"\x00") is None


def test_parse_cycling_power_real_neo_2t_packet() -> None:
    # Real Tacx Neo 2T CPS notification captured in live test:
    # flags=0x0030 (wheel + crank present), power=49W (0x0031), wheel=..., crank_revs=0x73eb, crank_time=0x4482
    sample = parse_cycling_power(bytes.fromhex("3000310046310100a80aeb738244"))
    assert sample is not None
    assert sample.power_watts == 49
    assert sample.crank_revolutions == 0x73EB
    assert sample.last_crank_event_time == 0x4482


def test_parse_csc_measurement_real_neo_2t_packet() -> None:
    sample = parse_csc_measurement(bytes.fromhex("03463101000c84eb738244"))
    assert sample is not None
    assert sample.wheel_revolutions is not None
    assert sample.crank_revolutions == 0x73EB
    assert sample.last_crank_event_time == 0x4482


def test_parse_ftms_indoor_bike() -> None:
    # flags: speed present (bit 0 = 0), cadence present (bit 2 = 0x0004), power present (bit 6 = 0x0040)
    # speed=3000 (30.00 km/h), cadence=180 (90.0 rpm), power=245W
    raw = struct.pack("<HHHh", 0x0044, 3000, 180, 245)
    sample = parse_ftms_indoor_bike(raw)
    assert sample is not None
    assert sample.cadence_rpm == 90.0
    assert sample.power_watts == 245


def test_telemetry_tracker_cadence_hr_and_staleness() -> None:
    tracker = TelemetryTracker(stale_timeout_s=5.0)
    tracker.ingest_notification(HRS_MEASUREMENT_UUID, bytes.fromhex("0656"), now=10.0)

    # Two crank revolutions in 1.3333s (1365 ticks @ 1024 Hz) => ~90.0 RPM, testing uint16 wrap-around
    pkt1 = struct.pack("<BHH", 0x02, 65535, 65000)
    pkt2 = struct.pack("<BHH", 0x02, 1, (65000 + 1365) & 0xFFFF)
    tracker.ingest_notification(CSC_MEASUREMENT_UUID, pkt1, now=10.0)
    tracker.ingest_notification(CSC_MEASUREMENT_UUID, pkt2, now=11.0)
    tracker.ingest_notification(CPS_MEASUREMENT_UUID, struct.pack("<Hh", 0x0000, 210), now=11.0)
    tracker.ingest_write(ZWIFT_SYNC_RX_UUID, now=11.0)
    tracker.ingest_notification(ZWIFT_ASYNC_UUID, b"\x03\x08\x00", now=11.0)

    snap = tracker.snapshot(now=11.5)
    assert snap["heart_rate_bpm"] == 86
    assert snap["power_watts"] == 210
    assert snap["cadence_rpm"] is not None and 89.5 <= snap["cadence_rpm"] <= 90.5
    assert snap["virtual_shifting_active"] is True

    # After stale_timeout_s elapses, live values clear to None while age_s remains visible.
    stale_snap = tracker.snapshot(now=20.0)
    assert stale_snap["heart_rate_bpm"] is None
    assert stale_snap["power_watts"] is None
    assert stale_snap["heart_rate_age_s"] == 10.0


def test_log_ring_buffer() -> None:
    buf = LogRingBuffer(max_entries=3)
    log = logging.getLogger("wattbridge.test_ring")
    log.setLevel(logging.DEBUG)
    log.addHandler(buf)
    try:
        log.info("one")
        log.info("two")
        log.warning("three")
        log.error("four")
    finally:
        log.removeHandler(buf)

    entries = buf.tail(limit=10)
    assert [e["message"] for e in entries] == ["two", "three", "four"]
    assert entries[-1]["level"] == "ERROR"
    newer = buf.tail(since_seq=entries[0]["seq"])
    assert [e["message"] for e in newer] == ["three", "four"]
