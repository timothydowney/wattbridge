"""DirCon (_wahoo-fitness-tnp._tcp) TCP server + mDNS advertiser + lean CLI.

Usage examples:
    wattbridge-dircon --trainer C9:65:0D:ED:29:DE
    wattbridge-dircon --trainer C9:65:0D:ED:29:DE --hrm 38:F9:F5:3E:78:88
    wattbridge-dircon --trainer C9:65:0D:ED:29:DE --name "WattBridge 07103" --debug
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import socket
import sys
from typing import Any

from zeroconf import IPVersion
from zeroconf.asyncio import AsyncServiceInfo, AsyncZeroconf

from wattbridge.ble_hub import BleHub, TargetDeviceConfig
from wattbridge.dircon_protocol import (
    DIRCON_DEFAULT_PORT,
    DIRCON_MDNS_SERVICE_TYPE,
    DIRCON_VERSION,
    HEADER_SIZE,
    UUID_SIZE,
    DirConMessageId,
    DirConPacket,
    DirConResponseCode,
    build_discover_characteristics_response,
    build_discover_services_response,
    build_enable_notifications_response,
    build_error_response,
    build_mdns_txt_properties,
    build_read_response,
    build_unsolicited_notification,
    build_write_response,
    bytes_to_uuid,
)

logger = logging.getLogger(__name__)


def detect_lan_ipv4() -> str:
    """Best-effort detection of the primary outbound LAN IPv4 address.

    Avoids virtual adapters (WSL/Hyper-V/loopback) by opening a non-transmitting UDP
    socket toward a routable IP and reading the OS-selected source IP.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return str(sock.getsockname()[0])
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


def default_broadcast_name(
    trainer_mac: str,
    *,
    serial_number: str | None = None,
    prefix: str = "WattBridge",
) -> str:
    """Build a trainer-agnostic, multi-trainer-safe broadcast name like 'WattBridge 29DE'."""
    if serial_number and serial_number.strip():
        suffix = serial_number.strip()[-5:]
    else:
        hex_only = "".join(ch for ch in trainer_mac.upper() if ch in "0123456789ABCDEF")
        suffix = hex_only[-4:] if len(hex_only) >= 4 else (hex_only or "0001")
    return f"{prefix} {suffix}"


class DirConServer:
    """Async TCP + mDNS Wahoo Direct Connect server backed by a BleHub."""

    def __init__(
        self,
        hub: BleHub,
        *,
        device_name: str = "WattBridge",
        mac_address: str = "00:00:00:00:00:01",
        serial_number: str = "0001",
        bind_host: str = "0.0.0.0",
        advertise_ip: str | None = None,
        port: int = DIRCON_DEFAULT_PORT,
    ) -> None:
        self.hub = hub
        self.device_name = device_name
        self.mac_address = mac_address
        self.serial_number = serial_number
        self.bind_host = bind_host
        self.advertise_ip = advertise_ip or detect_lan_ipv4()
        self.port = port

        self._server: asyncio.AbstractServer | None = None
        self._aiozc: AsyncZeroconf | None = None
        self._service_info: AsyncServiceInfo | None = None
        self._clients: set[asyncio.StreamWriter] = set()
        self.extra_mdns_uuids: list[str] = []

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._handle_client,
            host=self.bind_host,
            port=self.port,
        )
        logger.info("DirCon TCP server listening on %s:%d", self.bind_host, self.port)

        self._aiozc = AsyncZeroconf(ip_version=IPVersion.V4Only)
        await self.refresh_mdns()

    async def stop(self) -> None:
        if self._aiozc is not None:
            if self._service_info is not None:
                try:
                    await self._aiozc.async_unregister_service(self._service_info)
                except Exception:
                    logger.debug("Ignoring mDNS unregister error", exc_info=True)
            await self._aiozc.async_close()
            self._aiozc = None
            self._service_info = None

        for writer in list(self._clients):
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
        self._clients.clear()

        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def refresh_mdns(self) -> None:
        """Register or update the `_wahoo-fitness-tnp._tcp.local.` mDNS advertisement."""
        if self._aiozc is None:
            return
        service_uuids = self.hub.get_service_uuids() + list(self.extra_mdns_uuids)
        txt = build_mdns_txt_properties(
            mac_address=self.mac_address,
            serial_number=self.serial_number,
            service_uuids=service_uuids,
        )
        safe_host = self.device_name.lower().replace(" ", "-")
        info = AsyncServiceInfo(
            type_=DIRCON_MDNS_SERVICE_TYPE,
            name=f"{self.device_name}.{DIRCON_MDNS_SERVICE_TYPE}",
            addresses=[socket.inet_aton(self.advertise_ip)],
            port=self.port,
            properties=txt,
            server=f"{safe_host}.local.",
        )

        if self._service_info is not None:
            # zeroconf's async_update_service enforces strict 15-byte service type length,
            # so re-register with strict=False whenever TXT records change.
            try:
                await self._aiozc.async_unregister_service(self._service_info)
            except Exception:
                logger.debug("Ignoring mDNS unregister error during refresh", exc_info=True)
        await self._aiozc.async_register_service(info, strict=False)
        logger.info(
            "mDNS registered: %s at %s:%d TXT=%s",
            info.name,
            self.advertise_ip,
            self.port,
            txt,
        )
        self._service_info = info

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        peer = writer.get_extra_info("peername")
        logger.info("DirCon client connected: %s", peer)
        self._clients.add(writer)
        send_lock = asyncio.Lock()

        async def _send_packet(pkt: DirConPacket) -> None:
            async with send_lock:
                if writer.is_closing():
                    return
                writer.write(pkt.encode())
                await writer.drain()

        async def _on_ble_notify(char_uuid: str, value: bytes) -> None:
            pkt = build_unsolicited_notification(char_uuid, value)
            logger.debug("-> TX Notify %s (%d bytes): %s", char_uuid, len(value), value.hex())
            try:
                await _send_packet(pkt)
            except Exception:
                logger.debug("Failed sending notify to %s", peer, exc_info=True)

        try:
            while True:
                try:
                    header = await reader.readexactly(HEADER_SIZE)
                except asyncio.IncompleteReadError:
                    break

                version, msg_id, seq, resp_code, length = DirConPacket.decode_header(header)
                payload = await reader.readexactly(length) if length > 0 else b""
                req = DirConPacket(version, msg_id, seq, resp_code, payload)

                logger.debug(
                    "<- RX DirCon v=%d id=0x%02X seq=%d resp=0x%02X len=%d payload=%s",
                    req.version,
                    req.message_id,
                    req.sequence_number,
                    req.response_code,
                    len(req.payload),
                    req.payload.hex(),
                )

                response = await self._dispatch_request(req, _on_ble_notify)
                if response is not None:
                    logger.debug(
                        "-> TX DirCon id=0x%02X seq=%d resp=0x%02X len=%d",
                        response.message_id,
                        response.sequence_number,
                        response.response_code,
                        len(response.payload),
                    )
                    await _send_packet(response)
        except ConnectionResetError:
            pass
        except Exception as exc:
            logger.warning("DirCon client error (%s): %s", peer, exc)
        finally:
            await self.hub.remove_subscriber(_on_ble_notify)
            self._clients.discard(writer)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            logger.info("DirCon client disconnected: %s", peer)

    async def _dispatch_request(
        self,
        req: DirConPacket,
        notify_cb: Any,
    ) -> DirConPacket | None:
        if req.version != DIRCON_VERSION:
            return build_error_response(
                req.message_id,
                req.sequence_number,
                DirConResponseCode.UNKNOWN_PROTOCOL,
            )

        try:
            if req.message_id == DirConMessageId.DISCOVER_SERVICES:
                uuids = self.hub.get_service_uuids()
                logger.info("Discover Services -> returning %d service(s)", len(uuids))
                return build_discover_services_response(req.sequence_number, uuids)

            if req.message_id == DirConMessageId.DISCOVER_CHARACTERISTICS:
                if len(req.payload) < UUID_SIZE:
                    return build_error_response(
                        req.message_id, req.sequence_number, DirConResponseCode.UNEXPECTED_ERROR
                    )
                svc_uuid = bytes_to_uuid(req.payload[:UUID_SIZE])
                vsvc = self.hub.get_service(svc_uuid)
                if vsvc is None:
                    return build_error_response(
                        req.message_id, req.sequence_number, DirConResponseCode.SERVICE_NOT_FOUND
                    )
                chars = [(c.uuid, c.dircon_properties) for c in vsvc.characteristics]
                logger.info("Discover Characteristics(%s) -> %d char(s)", svc_uuid, len(chars))
                return build_discover_characteristics_response(req.sequence_number, svc_uuid, chars)

            if req.message_id == DirConMessageId.READ_CHARACTERISTIC:
                if len(req.payload) < UUID_SIZE:
                    return build_error_response(
                        req.message_id, req.sequence_number, DirConResponseCode.UNEXPECTED_ERROR
                    )
                char_uuid = bytes_to_uuid(req.payload[:UUID_SIZE])
                try:
                    value = await self.hub.read_characteristic(char_uuid)
                except KeyError:
                    return build_error_response(
                        req.message_id, req.sequence_number, DirConResponseCode.CHARACTERISTIC_NOT_FOUND
                    )
                return build_read_response(req.sequence_number, char_uuid, value)

            if req.message_id == DirConMessageId.WRITE_CHARACTERISTIC:
                if len(req.payload) < UUID_SIZE:
                    return build_error_response(
                        req.message_id, req.sequence_number, DirConResponseCode.UNEXPECTED_ERROR
                    )
                char_uuid = bytes_to_uuid(req.payload[:UUID_SIZE])
                data = req.payload[UUID_SIZE:]
                try:
                    await self.hub.write_characteristic(char_uuid, data)
                except KeyError:
                    return build_error_response(
                        req.message_id, req.sequence_number, DirConResponseCode.CHARACTERISTIC_NOT_FOUND
                    )
                except Exception as exc:
                    logger.warning("Write failed on %s: %s", char_uuid, exc)
                    return build_error_response(
                        req.message_id, req.sequence_number, DirConResponseCode.WRITE_FAILED
                    )
                return build_write_response(req.sequence_number, char_uuid, data)

            if req.message_id == DirConMessageId.ENABLE_NOTIFICATIONS:
                if len(req.payload) < UUID_SIZE + 1:
                    return build_error_response(
                        req.message_id, req.sequence_number, DirConResponseCode.UNEXPECTED_ERROR
                    )
                char_uuid = bytes_to_uuid(req.payload[:UUID_SIZE])
                enabled = req.payload[UUID_SIZE] != 0
                try:
                    await self.hub.set_notification_subscription(char_uuid, notify_cb, enabled)
                except KeyError:
                    return build_error_response(
                        req.message_id, req.sequence_number, DirConResponseCode.CHARACTERISTIC_NOT_FOUND
                    )
                except PermissionError:
                    return build_error_response(
                        req.message_id, req.sequence_number, DirConResponseCode.OPERATION_NOT_SUPPORTED
                    )
                logger.info(
                    "%s notifications on %s",
                    "Enabled" if enabled else "Disabled",
                    char_uuid,
                )
                return build_enable_notifications_response(req.sequence_number, char_uuid)

            return build_error_response(
                req.message_id, req.sequence_number, DirConResponseCode.UNKNOWN_MESSAGE_TYPE
            )
        except Exception as exc:
            logger.exception("Unhandled DirCon error for msg 0x%02X: %s", req.message_id, exc)
            return build_error_response(
                req.message_id, req.sequence_number, DirConResponseCode.UNEXPECTED_ERROR
            )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wattbridge-dircon",
        description="BLE-to-DirCon (_wahoo-fitness-tnp._tcp) bridge for Zwift on Apple TV.",
    )
    parser.add_argument(
        "--trainer",
        required=True,
        help="BLE MAC address of primary smart trainer (find via `wattbridge-scan scan`).",
    )
    parser.add_argument(
        "--hrm",
        default=None,
        help="Optional BLE MAC address of Heart Rate Monitor.",
    )
    parser.add_argument(
        "--extra",
        action="append",
        default=[],
        help="Optional additional BLE MAC address(es) to bridge.",
    )
    parser.add_argument(
        "--name",
        default=None,
        help="mDNS device name shown in Zwift (default: 'WattBridge <serial or last 4 MAC>').",
    )
    parser.add_argument(
        "--serial",
        default=None,
        help="Optional serial number reported in mDNS TXT (defaults to last 4 hex chars of trainer MAC).",
    )
    parser.add_argument(
        "--ip",
        default=None,
        help="LAN IPv4 address to advertise via mDNS (auto-detected if omitted).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DIRCON_DEFAULT_PORT,
        help=f"DirCon TCP port (default: {DIRCON_DEFAULT_PORT}).",
    )
    parser.add_argument(
        "--extra-mdns-uuid",
        action="append",
        default=[],
        help="Additional UUID(s) to include in mDNS ble-service-uuids TXT (e.g. FE1F for Alpine).",
    )
    parser.add_argument(
        "--all-services",
        action="store_true",
        help="Expose vendor-proprietary GATT services in addition to standard fitness/Zwift services.",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable verbose wire-level DirCon packet logging.",
    )
    return parser


async def run_bridge(args: argparse.Namespace) -> None:
    targets: list[TargetDeviceConfig] = [
        TargetDeviceConfig(role="trainer", address=args.trainer, required=True),
    ]
    if args.hrm:
        targets.append(TargetDeviceConfig(role="hrm", address=args.hrm, required=False))
    for idx, extra_addr in enumerate(args.extra):
        targets.append(TargetDeviceConfig(role=f"extra{idx + 1}", address=extra_addr, required=False))

    server_ref: list[DirConServer] = []

    async def _on_gatt_changed() -> None:
        if server_ref:
            await server_ref[0].refresh_mdns()

    hex_only = "".join(ch for ch in args.trainer.upper() if ch in "0123456789ABCDEF")
    serial_number = args.serial or (hex_only[-4:] if len(hex_only) >= 4 else "0001")
    device_name = args.name or default_broadcast_name(
        args.trainer, serial_number=args.serial
    )

    hub = BleHub(
        targets,
        include_all_services=args.all_services,
        on_gatt_changed=_on_gatt_changed,
    )
    server = DirConServer(
        hub,
        device_name=device_name,
        mac_address=args.trainer,
        serial_number=serial_number,
        advertise_ip=args.ip,
        port=args.port,
    )
    server.extra_mdns_uuids = list(args.extra_mdns_uuid)
    server_ref.append(server)

    print("Starting WattBridge DirCon server...")
    print(f"  Trainer MAC:   {args.trainer}")
    if args.hrm:
        print(f"  HRM MAC:       {args.hrm}")
    for extra_addr in args.extra:
        print(f"  Extra MAC:     {extra_addr}")
    print(f"  Advertise IP:  {server.advertise_ip}:{server.port}")
    print(f"  mDNS Name:     {device_name}")
    print("Connecting to trainer via BLE...")

    await hub.start(wait_for_required_s=20.0)
    await server.start()

    print("\nDirCon bridge is LIVE! Open Zwift on Apple TV to test pairing.")
    print("  Tip: If Apple TV doesn't see it, ensure Windows Firewall allows TCP", args.port, "and UDP 5353 on Private networks.")
    print("  Press Ctrl+C to stop.\n")

    try:
        while True:
            await asyncio.sleep(3600)
    finally:
        await server.stop()
        await hub.stop()


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    if args.debug:
        logging.getLogger("wattbridge").setLevel(logging.DEBUG)
    try:
        asyncio.run(run_bridge(args))
    except KeyboardInterrupt:
        print("\nStopped.")
        sys.exit(0)


if __name__ == "__main__":
    main()
