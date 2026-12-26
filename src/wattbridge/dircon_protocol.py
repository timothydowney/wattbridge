"""Wahoo Direct Connect (DirCon / _wahoo-fitness-tnp._tcp) binary wire protocol.

Protocol overview (big-endian):
    Header (6 bytes):
        byte 0:   version (0x01)
        byte 1:   message_id (0x01..0x06)
        byte 2:   sequence_number (uint8; echoed on responses, 0x00 on unsolicited)
        byte 3:   response_code (0x00 on requests/success/unsolicited; error code otherwise)
        bytes 4-5: payload_length (uint16 big-endian)
    Payload (payload_length bytes):
        0x01 Discover Services:
            req:  empty
            resp: N * 16-byte service UUIDs
        0x02 Discover Characteristics:
            req:  16-byte service UUID
            resp: 16-byte service UUID + N * (16-byte char UUID + 1-byte properties)
        0x03 Read Characteristic:
            req:  16-byte char UUID
            resp: 16-byte char UUID + value bytes
        0x04 Write Characteristic:
            req:  16-byte char UUID + value bytes
            resp: 16-byte char UUID + written value bytes
        0x05 Enable Characteristic Notifications:
            req:  16-byte char UUID + 1-byte flag (0x01=enable, 0x00=disable)
            resp: 16-byte char UUID
        0x06 Unsolicited Characteristic Notification (server -> client):
            msg:  16-byte char UUID + value bytes (seq=0x00, resp=0x00)
"""

from __future__ import annotations

import struct
from collections.abc import Iterable
from dataclasses import dataclass
from enum import IntEnum, IntFlag
from uuid import UUID

DIRCON_VERSION = 0x01
DIRCON_DEFAULT_PORT = 36866
DIRCON_MDNS_SERVICE_TYPE = "_wahoo-fitness-tnp._tcp.local."
HEADER_STRUCT = struct.Struct(">BBBBH")
HEADER_SIZE = HEADER_STRUCT.size  # 6 bytes
UUID_SIZE = 16
BT_BASE_SUFFIX = "-0000-1000-8000-00805f9b34fb"


class DirConMessageId(IntEnum):
    DISCOVER_SERVICES = 0x01
    DISCOVER_CHARACTERISTICS = 0x02
    READ_CHARACTERISTIC = 0x03
    WRITE_CHARACTERISTIC = 0x04
    ENABLE_NOTIFICATIONS = 0x05
    UNSOLICITED_NOTIFICATION = 0x06


class DirConResponseCode(IntEnum):
    SUCCESS = 0x00
    UNKNOWN_MESSAGE_TYPE = 0x01
    UNEXPECTED_ERROR = 0x02
    SERVICE_NOT_FOUND = 0x03
    CHARACTERISTIC_NOT_FOUND = 0x04
    OPERATION_NOT_SUPPORTED = 0x05
    WRITE_FAILED = 0x06
    UNKNOWN_PROTOCOL = 0x07


class DirConCharProperties(IntFlag):
    READ = 0x01
    WRITE = 0x02
    NOTIFY = 0x04


@dataclass(frozen=True)
class DirConPacket:
    version: int
    message_id: int
    sequence_number: int
    response_code: int
    payload: bytes = b""

    def encode(self) -> bytes:
        header = HEADER_STRUCT.pack(
            self.version & 0xFF,
            self.message_id & 0xFF,
            self.sequence_number & 0xFF,
            self.response_code & 0xFF,
            len(self.payload),
        )
        return header + self.payload

    @classmethod
    def decode_header(cls, header_bytes: bytes) -> tuple[int, int, int, int, int]:
        if len(header_bytes) != HEADER_SIZE:
            raise ValueError(f"Expected {HEADER_SIZE}-byte DirCon header, got {len(header_bytes)}")
        return HEADER_STRUCT.unpack(header_bytes)

    @classmethod
    def decode(cls, raw: bytes) -> DirConPacket:
        if len(raw) < HEADER_SIZE:
            raise ValueError(f"Packet too short ({len(raw)} bytes)")
        version, msg_id, seq, resp_code, length = cls.decode_header(raw[:HEADER_SIZE])
        if len(raw) < HEADER_SIZE + length:
            raise ValueError(
                f"Incomplete packet: expected {HEADER_SIZE + length} bytes, got {len(raw)}"
            )
        return cls(
            version=version,
            message_id=msg_id,
            sequence_number=seq,
            response_code=resp_code,
            payload=raw[HEADER_SIZE : HEADER_SIZE + length],
        )


def uuid_to_bytes(uuid_str: str) -> bytes:
    """Convert a 4-char 16-bit hex UUID or full 128-bit UUID string to 16 big-endian bytes."""
    s = uuid_str.strip().lower()
    if s.startswith("0x"):
        s = s[2:]
    if len(s) == 4:
        s = f"0000{s}{BT_BASE_SUFFIX}"
    return UUID(s).bytes


def bytes_to_uuid(raw: bytes) -> str:
    """Convert 16 big-endian bytes to canonical lowercase 128-bit UUID string."""
    if len(raw) != UUID_SIZE:
        raise ValueError(f"Expected 16 UUID bytes, got {len(raw)}")
    return str(UUID(bytes=raw)).lower()


def uuid_to_mdns_token(uuid_str: str) -> str:
    """Format a UUID for the DirCon mDNS `ble-service-uuids` TXT record.

    Standard Bluetooth SIG 16-bit services are represented as 4-char uppercase hex
    (e.g. '1818', '180D', 'FC82'); vendor 128-bit services use full lowercase UUID.
    """
    u = str(UUID(bytes=uuid_to_bytes(uuid_str))).lower()
    if u.startswith("0000") and u.endswith(BT_BASE_SUFFIX):
        return u[4:8].upper()
    return u


def ble_properties_to_dircon(properties: Iterable[str]) -> int:
    """Map bleak GATT characteristic property names to the DirCon 1-byte bitmask."""
    mask = 0
    for prop in properties:
        p = prop.lower()
        if p == "read":
            mask |= int(DirConCharProperties.READ)
        elif p in ("write", "write-without-response", "signed-write"):
            mask |= int(DirConCharProperties.WRITE)
        elif p in ("notify", "indicate"):
            mask |= int(DirConCharProperties.NOTIFY)
    return mask


def build_discover_services_response(seq: int, service_uuids: Iterable[str]) -> DirConPacket:
    payload = b"".join(uuid_to_bytes(u) for u in service_uuids)
    return DirConPacket(
        version=DIRCON_VERSION,
        message_id=DirConMessageId.DISCOVER_SERVICES,
        sequence_number=seq,
        response_code=DirConResponseCode.SUCCESS,
        payload=payload,
    )


def build_discover_characteristics_response(
    seq: int,
    service_uuid: str,
    characteristics: Iterable[tuple[str, int]],
) -> DirConPacket:
    parts = [uuid_to_bytes(service_uuid)]
    for char_uuid, prop_mask in characteristics:
        parts.append(uuid_to_bytes(char_uuid))
        parts.append(bytes([prop_mask & 0xFF]))
    return DirConPacket(
        version=DIRCON_VERSION,
        message_id=DirConMessageId.DISCOVER_CHARACTERISTICS,
        sequence_number=seq,
        response_code=DirConResponseCode.SUCCESS,
        payload=b"".join(parts),
    )


def build_read_response(seq: int, char_uuid: str, value: bytes) -> DirConPacket:
    return DirConPacket(
        version=DIRCON_VERSION,
        message_id=DirConMessageId.READ_CHARACTERISTIC,
        sequence_number=seq,
        response_code=DirConResponseCode.SUCCESS,
        payload=uuid_to_bytes(char_uuid) + value,
    )


def build_write_response(seq: int, char_uuid: str, value: bytes) -> DirConPacket:
    return DirConPacket(
        version=DIRCON_VERSION,
        message_id=DirConMessageId.WRITE_CHARACTERISTIC,
        sequence_number=seq,
        response_code=DirConResponseCode.SUCCESS,
        payload=uuid_to_bytes(char_uuid) + value,
    )


def build_enable_notifications_response(seq: int, char_uuid: str) -> DirConPacket:
    return DirConPacket(
        version=DIRCON_VERSION,
        message_id=DirConMessageId.ENABLE_NOTIFICATIONS,
        sequence_number=seq,
        response_code=DirConResponseCode.SUCCESS,
        payload=uuid_to_bytes(char_uuid),
    )


def build_unsolicited_notification(char_uuid: str, value: bytes) -> DirConPacket:
    return DirConPacket(
        version=DIRCON_VERSION,
        message_id=DirConMessageId.UNSOLICITED_NOTIFICATION,
        sequence_number=0x00,
        response_code=DirConResponseCode.SUCCESS,
        payload=uuid_to_bytes(char_uuid) + value,
    )


def build_error_response(
    message_id: int,
    seq: int,
    response_code: DirConResponseCode,
) -> DirConPacket:
    return DirConPacket(
        version=DIRCON_VERSION,
        message_id=message_id,
        sequence_number=seq,
        response_code=response_code,
        payload=b"",
    )


def build_mdns_txt_properties(
    mac_address: str,
    serial_number: str,
    service_uuids: Iterable[str],
) -> dict[str, str]:
    """Build TXT record dict for `_wahoo-fitness-tnp._tcp.local.` advertisement."""
    normalized_mac = mac_address.strip().upper().replace(":", "-")
    tokens: list[str] = []
    seen: set[str] = set()
    for u in service_uuids:
        tok = uuid_to_mdns_token(u)
        if tok not in seen:
            seen.add(tok)
            tokens.append(tok)
    return {
        "mac-address": normalized_mac,
        "serial-number": serial_number,
        "ble-service-uuids": ",".join(tokens),
    }
