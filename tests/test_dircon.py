import asyncio
from typing import Any

from wattbridge.ble_hub import VirtualCharacteristic, VirtualService
from wattbridge.dircon_protocol import (
    DIRCON_VERSION,
    HEADER_SIZE,
    UUID_SIZE,
    DirConCharProperties,
    DirConMessageId,
    DirConPacket,
    DirConResponseCode,
    ble_properties_to_dircon,
    build_discover_characteristics_response,
    build_discover_services_response,
    build_mdns_txt_properties,
    bytes_to_uuid,
    uuid_to_bytes,
)
from wattbridge.dircon_server import DirConServer, default_broadcast_name


def test_default_broadcast_name() -> None:
    assert default_broadcast_name("C9:65:0D:ED:29:DE") == "WattBridge 29DE"
    assert default_broadcast_name("C9:65:0D:ED:29:DE", serial_number="07103") == "WattBridge 07103"
    assert default_broadcast_name("E1:D2:A2:F1:67:D0") == "WattBridge 67D0"


def test_ble_properties_mapping() -> None:
    assert ble_properties_to_dircon(["read"]) == DirConCharProperties.READ
    assert ble_properties_to_dircon(["write-without-response"]) == DirConCharProperties.WRITE
    assert ble_properties_to_dircon(["indicate"]) == DirConCharProperties.NOTIFY
    assert ble_properties_to_dircon(["read", "write", "notify"]) == 0x07


def test_packet_roundtrip_and_mdns_txt() -> None:
    pkt = build_discover_services_response(
        seq=7,
        service_uuids=[
            "00001818-0000-1000-8000-00805f9b34fb",
            "0000fc82-0000-1000-8000-00805f9b34fb",
            "6e40fec1-b5a3-f393-e0a9-e50e24dcca9e",
            "0000180d-0000-1000-8000-00805f9b34fb",
        ],
    )
    raw = pkt.encode()
    decoded = DirConPacket.decode(raw)
    assert decoded == pkt
    assert len(decoded.payload) == 4 * UUID_SIZE
    assert bytes_to_uuid(decoded.payload[:UUID_SIZE]) == "00001818-0000-1000-8000-00805f9b34fb"

    txt = build_mdns_txt_properties(
        mac_address="c9:65:0d:ed:29:de",
        serial_number="07103",
        service_uuids=[
            "00001818-0000-1000-8000-00805f9b34fb",
            "0000fc82-0000-1000-8000-00805f9b34fb",
            "6e40fec1-b5a3-f393-e0a9-e50e24dcca9e",
            "0000180d-0000-1000-8000-00805f9b34fb",
        ],
    )
    assert txt["mac-address"] == "C9-65-0D-ED-29-DE"
    assert txt["serial-number"] == "07103"
    assert txt["ble-service-uuids"] == "1818,FC82,6e40fec1-b5a3-f393-e0a9-e50e24dcca9e,180D"


def test_discover_characteristics_encoding() -> None:
    pkt = build_discover_characteristics_response(
        seq=3,
        service_uuid="fc82",
        characteristics=[
            ("00000002-19ca-4651-86e5-fa29dcdd09d1", DirConCharProperties.NOTIFY),
            ("00000003-19ca-4651-86e5-fa29dcdd09d1", DirConCharProperties.WRITE),
            ("00000004-19ca-4651-86e5-fa29dcdd09d1", DirConCharProperties.NOTIFY),
        ],
    )
    assert len(pkt.payload) == UUID_SIZE + 3 * (UUID_SIZE + 1)
    assert pkt.payload[UUID_SIZE + UUID_SIZE] == 0x04
    assert pkt.payload[UUID_SIZE + (UUID_SIZE + 1) + UUID_SIZE] == 0x02


class FakeBleHub:
    """In-memory mock of BleHub matching real Neo 2T + Epix Pro GATT tables."""

    def __init__(self) -> None:
        self.writes: list[tuple[str, bytes]] = []
        self.subscribers: dict[str, set[Any]] = {}

        fc82 = "0000fc82-0000-1000-8000-00805f9b34fb"
        hrs = "0000180d-0000-1000-8000-00805f9b34fb"
        dis = "0000180a-0000-1000-8000-00805f9b34fb"

        self._services: dict[str, VirtualService] = {
            dis: VirtualService(
                uuid=dis,
                device_id="trainer-0",
                characteristics=[
                    VirtualCharacteristic(
                        uuid="00002a29-0000-1000-8000-00805f9b34fb",
                        service_uuid=dis,
                        device_id="trainer-0",
                        properties=["read"],
                        dircon_properties=0x01,
                    )
                ],
            ),
            fc82: VirtualService(
                uuid=fc82,
                device_id="trainer-0",
                characteristics=[
                    VirtualCharacteristic(
                        uuid="00000002-19ca-4651-86e5-fa29dcdd09d1",
                        service_uuid=fc82,
                        device_id="trainer-0",
                        properties=["notify"],
                        dircon_properties=0x04,
                    ),
                    VirtualCharacteristic(
                        uuid="00000003-19ca-4651-86e5-fa29dcdd09d1",
                        service_uuid=fc82,
                        device_id="trainer-0",
                        properties=["write-without-response"],
                        dircon_properties=0x02,
                    ),
                    VirtualCharacteristic(
                        uuid="00000004-19ca-4651-86e5-fa29dcdd09d1",
                        service_uuid=fc82,
                        device_id="trainer-0",
                        properties=["indicate"],
                        dircon_properties=0x04,
                    ),
                ],
            ),
            hrs: VirtualService(
                uuid=hrs,
                device_id="hrm-1",
                characteristics=[
                    VirtualCharacteristic(
                        uuid="00002a37-0000-1000-8000-00805f9b34fb",
                        service_uuid=hrs,
                        device_id="hrm-1",
                        properties=["notify"],
                        dircon_properties=0x04,
                    )
                ],
            ),
        }

    def get_service_uuids(self) -> list[str]:
        return list(self._services.keys())

    def get_service(self, service_uuid: str) -> VirtualService | None:
        return self._services.get(service_uuid.lower())

    async def read_characteristic(self, char_uuid: str) -> bytes:
        if char_uuid == "00002a29-0000-1000-8000-00805f9b34fb":
            return b"Tacx"
        raise KeyError(char_uuid)

    async def write_characteristic(self, char_uuid: str, data: bytes) -> None:
        if char_uuid != "00000003-19ca-4651-86e5-fa29dcdd09d1":
            raise KeyError(char_uuid)
        self.writes.append((char_uuid, data))

    async def set_notification_subscription(self, char_uuid: str, cb: Any, enabled: bool) -> None:
        if char_uuid != "00002a37-0000-1000-8000-00805f9b34fb":
            raise KeyError(char_uuid)
        subs = self.subscribers.setdefault(char_uuid, set())
        if enabled:
            subs.add(cb)
        else:
            subs.discard(cb)

    async def remove_subscriber(self, cb: Any) -> None:
        for subs in self.subscribers.values():
            subs.discard(cb)

    async def emit_notify(self, char_uuid: str, value: bytes) -> None:
        for cb in list(self.subscribers.get(char_uuid, ())):
            await cb(char_uuid, value)


async def _read_packet(reader: asyncio.StreamReader) -> DirConPacket:
    header = await reader.readexactly(HEADER_SIZE)
    version, msg_id, seq, resp, length = DirConPacket.decode_header(header)
    payload = await reader.readexactly(length) if length else b""
    return DirConPacket(version, msg_id, seq, resp, payload)


def test_dircon_tcp_server_end_to_end() -> None:
    async def _run() -> None:
        hub = FakeBleHub()
        server = DirConServer(hub, bind_host="127.0.0.1", advertise_ip="127.0.0.1", port=0)  # type: ignore[arg-type]
        tcp_server = await asyncio.start_server(server._handle_client, "127.0.0.1", 0)
        port = tcp_server.sockets[0].getsockname()[1]

        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                # 1. Discover Services
                writer.write(DirConPacket(DIRCON_VERSION, DirConMessageId.DISCOVER_SERVICES, 1, 0).encode())
                await writer.drain()
                resp = await _read_packet(reader)
                assert resp.response_code == DirConResponseCode.SUCCESS
                assert resp.sequence_number == 1
                assert len(resp.payload) == 3 * UUID_SIZE

                # 2. Discover Characteristics (0xFC82)
                writer.write(
                    DirConPacket(
                        DIRCON_VERSION,
                        DirConMessageId.DISCOVER_CHARACTERISTICS,
                        2,
                        0,
                        uuid_to_bytes("fc82"),
                    ).encode()
                )
                await writer.drain()
                resp = await _read_packet(reader)
                assert resp.response_code == DirConResponseCode.SUCCESS
                assert len(resp.payload) == UUID_SIZE + 3 * (UUID_SIZE + 1)

                # 3. Read Characteristic (Manufacturer Name 0x2A29)
                writer.write(
                    DirConPacket(
                        DIRCON_VERSION,
                        DirConMessageId.READ_CHARACTERISTIC,
                        3,
                        0,
                        uuid_to_bytes("2a29"),
                    ).encode()
                )
                await writer.drain()
                resp = await _read_packet(reader)
                assert resp.response_code == DirConResponseCode.SUCCESS
                assert resp.payload[UUID_SIZE:] == b"Tacx"

                # 4. Write Characteristic (Zwift 00000003)
                zvs_rx = "00000003-19ca-4651-86e5-fa29dcdd09d1"
                writer.write(
                    DirConPacket(
                        DIRCON_VERSION,
                        DirConMessageId.WRITE_CHARACTERISTIC,
                        4,
                        0,
                        uuid_to_bytes(zvs_rx) + b"RideOn",
                    ).encode()
                )
                await writer.drain()
                resp = await _read_packet(reader)
                assert resp.response_code == DirConResponseCode.SUCCESS
                assert resp.payload[UUID_SIZE:] == b"RideOn"
                assert hub.writes == [(zvs_rx, b"RideOn")]

                # 5. Enable Notifications (Heart Rate 0x2A37) & receive 0x06 push
                hr_char = "00002a37-0000-1000-8000-00805f9b34fb"
                writer.write(
                    DirConPacket(
                        DIRCON_VERSION,
                        DirConMessageId.ENABLE_NOTIFICATIONS,
                        5,
                        0,
                        uuid_to_bytes(hr_char) + b"\x01",
                    ).encode()
                )
                await writer.drain()
                resp = await _read_packet(reader)
                assert resp.response_code == DirConResponseCode.SUCCESS
                assert bytes_to_uuid(resp.payload) == hr_char

                await hub.emit_notify(hr_char, bytes([0x00, 142]))
                push = await _read_packet(reader)
                assert push.message_id == DirConMessageId.UNSOLICITED_NOTIFICATION
                assert push.sequence_number == 0
                assert bytes_to_uuid(push.payload[:UUID_SIZE]) == hr_char
                assert push.payload[UUID_SIZE:] == bytes([0x00, 142])

                # 6. Unknown service returns SERVICE_NOT_FOUND
                writer.write(
                    DirConPacket(
                        DIRCON_VERSION,
                        DirConMessageId.DISCOVER_CHARACTERISTICS,
                        6,
                        0,
                        uuid_to_bytes("1826"),
                    ).encode()
                )
                await writer.drain()
                resp = await _read_packet(reader)
                assert resp.response_code == DirConResponseCode.SERVICE_NOT_FOUND

                # 7. Verify live server diagnostics snapshot tracks connected client
                snap = server.status_snapshot()
                assert snap["client_count"] == 1
                client_info = snap["clients"][0]
                assert client_info["peer_ip"] == "127.0.0.1"
                assert client_info["rx_packets"] == 6
                assert client_info["tx_packets"] >= 7  # 6 responses + 1 push notify
                assert client_info["subscribed_count"] == 1
                assert client_info["last_write_char"] == zvs_rx
            finally:
                writer.close()
                await writer.wait_closed()
        finally:
            tcp_server.close()
            await tcp_server.wait_closed()

    asyncio.run(_run())


def test_ble_hub_dynamic_targets_and_rssi_snapshot() -> None:
    from wattbridge.ble_hub import BleHub, TargetDeviceConfig

    async def _run() -> None:
        hub = BleHub(
            [TargetDeviceConfig(role="trainer", address="C9:65:0D:ED:29:DE", display_name="Tacx Neo 2T", last_rssi=-80)]
        )
        snap = hub.status_snapshot()
        assert len(snap["devices"]) == 1
        assert snap["devices"][0]["rssi"] == -80
        assert snap["devices"][0]["name"] == "Tacx Neo 2T"

        # Hot-add HRM and preserve trainer
        await hub.set_targets(
            [
                TargetDeviceConfig(role="trainer", address="C9:65:0D:ED:29:DE", display_name="Tacx Neo 2T"),
                TargetDeviceConfig(role="hrm", address="38:F9:F5:3E:78:88", display_name="EPIX PRO -", last_rssi=-55),
            ]
        )
        hub.update_rssi("C9:65:0D:ED:29:DE", -74)
        snap2 = hub.status_snapshot()
        assert [d["role"] for d in snap2["devices"]] == ["trainer", "hrm"]
        assert snap2["devices"][0]["rssi"] == -74
        assert snap2["devices"][1]["rssi"] == -55

        # Hot-remove HRM
        await hub.set_targets(
            [TargetDeviceConfig(role="trainer", address="C9:65:0D:ED:29:DE", display_name="Tacx Neo 2T")]
        )
        assert [d["role"] for d in hub.status_snapshot()["devices"]] == ["trainer"]

    asyncio.run(_run())


def test_refresh_mdns_uses_cooperating_responders_and_serializes() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    class _FakeAsyncZeroconf:
        async def async_unregister_service(self, info: Any) -> None:
            calls.append(("unregister", {"name": info.name}))
            await asyncio.sleep(0.01)

        async def async_register_service(self, info: Any, **kwargs: Any) -> None:
            calls.append(("register", {"name": info.name, **kwargs}))
            await asyncio.sleep(0.01)

    async def _run() -> None:
        hub = FakeBleHub()
        server = DirConServer(
            hub,  # type: ignore[arg-type]
            device_name="WattBridge 29DE",
            mac_address="C9:65:0D:ED:29:DE",
            serial_number="29DE",
            advertise_ip="127.0.0.1",
            port=36866,
        )
        server._aiozc = _FakeAsyncZeroconf()  # type: ignore[assignment]
        await asyncio.gather(server.refresh_mdns(), server.refresh_mdns())

        # Calls must be strictly serialized (register, unregister, register) and pass cooperating_responders=True.
        assert [c[0] for c in calls] == ["register", "unregister", "register"]
        for action, meta in calls:
            if action == "register":
                assert meta["cooperating_responders"] is True
                assert meta["strict"] is False

    asyncio.run(_run())
