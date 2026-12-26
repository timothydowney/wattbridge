from wattbridge.scanner import (
    decode_manufacturer_data,
    describe_service,
    is_interesting_device,
    normalize_uuid,
    short_uuid,
)


def test_uuid_normalization_and_labels() -> None:
    assert normalize_uuid("1826") == "00001826-0000-1000-8000-00805f9b34fb"
    assert short_uuid("0000180d-0000-1000-8000-00805f9b34fb") == "0x180D"
    assert "FTMS" in describe_service("1826")
    assert "Zwift" in describe_service("fc82")
    assert "Tacx FE-C" in describe_service("6E40FEC1-B5A3-F393-E0A9-E50E24DCCA9E")


def test_zwift_manufacturer_data_decoding() -> None:
    decoded = decode_manufacturer_data({0x094A: bytes([0x0A, 0xE1, 0xC9])})
    assert len(decoded) == 1
    assert decoded[0]["company_name"] == "Zwift"
    assert decoded[0]["zwift_device_type"] == "Zwift Click v2 (Side A / 0x0A)"
    assert decoded[0]["zwift_short_id"] == "e1c9"


def test_interesting_device_detection() -> None:
    assert is_interesting_device({"name": "Tacx NEO 2T 12345", "service_uuids": [], "manufacturer_data": []})
    assert is_interesting_device(
        {
            "name": "Unknown",
            "service_uuids": ["0000180d-0000-1000-8000-00805f9b34fb"],
            "manufacturer_data": [],
        }
    )
    assert not is_interesting_device({"name": "Living Room TV", "service_uuids": [], "manufacturer_data": []})
