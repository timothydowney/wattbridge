"""BLE device scanner and GATT inspector for cycling / Zwift hardware recon.

Usage examples:
    python -m wattbridge.scanner scan
    python -m wattbridge.scanner scan --all --timeout 12 --save
    python -m wattbridge.scanner inspect
    python -m wattbridge.scanner inspect --match Tacx --match Epix --match Zwift --match Alpine --save
    python -m wattbridge.scanner inspect --address AA:BB:CC:DD:EE:FF --save
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Standard Bluetooth SIG Base UUID suffix for 16-bit UUID expansion.
BT_BASE_SUFFIX = "-0000-1000-8000-00805f9b34fb"

KNOWN_SERVICES: dict[str, str] = {
    "00001800-0000-1000-8000-00805f9b34fb": "Generic Access (0x1800)",
    "00001801-0000-1000-8000-00805f9b34fb": "Generic Attribute (0x1801)",
    "0000180a-0000-1000-8000-00805f9b34fb": "Device Information (0x180A)",
    "0000180d-0000-1000-8000-00805f9b34fb": "Heart Rate Service (0x180D)",
    "0000180f-0000-1000-8000-00805f9b34fb": "Battery Service (0x180F)",
    "00001816-0000-1000-8000-00805f9b34fb": "Cycling Speed & Cadence (0x1816)",
    "00001818-0000-1000-8000-00805f9b34fb": "Cycling Power Service (0x1818)",
    "00001826-0000-1000-8000-00805f9b34fb": "Fitness Machine Service / FTMS (0x1826)",
    "0000fc82-0000-1000-8000-00805f9b34fb": "Zwift Service / Virtual Shifting (0xFC82)",
    "0000fe1f-0000-1000-8000-00805f9b34fb": "Garmin Proprietary Service (0xFE1F)",
    "0000fe59-0000-1000-8000-00805f9b34fb": "Nordic Secure DFU (0xFE59)",
    "00000001-19ca-4651-86e5-fa29dcdd09d1": "Zwift Proprietary RC1 / Virtual Shifting",
    "6e40fec1-b5a3-f393-e0a9-e50e24dcca9e": "Tacx FE-C over BLE",
    "fe031000-17d0-470a-8798-4ad3e1c1f35b": "Garmin/Tacx Steering & Control Service",
    "fe03a000-17d0-470a-8798-4ad3e1c1f35b": "Garmin/Tacx Accessory Service",
    "6a4e2800-667b-11e3-949a-0800200c9a66": "Garmin Connect Multi-Link",
    "347b0001-7635-408b-8918-8ff3949ce592": "Elite Sterzo Steering Service",
    "a026ee01-0a7d-4ab3-97fa-f1500f9feb8b": "Wahoo Trainer Proprietary",
}

KNOWN_CHARACTERISTICS: dict[str, str] = {
    # Device Information (0x180A)
    "00002a29-0000-1000-8000-00805f9b34fb": "Manufacturer Name String (0x2A29)",
    "00002a24-0000-1000-8000-00805f9b34fb": "Model Number String (0x2A24)",
    "00002a25-0000-1000-8000-00805f9b34fb": "Serial Number String (0x2A25)",
    "00002a27-0000-1000-8000-00805f9b34fb": "Hardware Revision String (0x2A27)",
    "00002a26-0000-1000-8000-00805f9b34fb": "Firmware Revision String (0x2A26)",
    "00002a28-0000-1000-8000-00805f9b34fb": "Software Revision String (0x2A28)",
    # Battery (0x180F)
    "00002a19-0000-1000-8000-00805f9b34fb": "Battery Level (0x2A19)",
    # Heart Rate (0x180D)
    "00002a37-0000-1000-8000-00805f9b34fb": "Heart Rate Measurement (0x2A37)",
    "00002a38-0000-1000-8000-00805f9b34fb": "Body Sensor Location (0x2A38)",
    "00002a39-0000-1000-8000-00805f9b34fb": "Heart Rate Control Point (0x2A39)",
    # Cycling Speed & Cadence (0x1816)
    "00002a5b-0000-1000-8000-00805f9b34fb": "CSC Measurement (0x2A5B)",
    "00002a5c-0000-1000-8000-00805f9b34fb": "CSC Feature (0x2A5C)",
    "00002a5d-0000-1000-8000-00805f9b34fb": "Sensor Location (0x2A5D)",
    # Cycling Power (0x1818)
    "00002a63-0000-1000-8000-00805f9b34fb": "Cycling Power Measurement (0x2A63)",
    "00002a65-0000-1000-8000-00805f9b34fb": "Cycling Power Feature (0x2A65)",
    "00002a66-0000-1000-8000-00805f9b34fb": "Cycling Power Control Point (0x2A66)",
    # FTMS (0x1826)
    "00002acc-0000-1000-8000-00805f9b34fb": "Fitness Machine Feature (0x2ACC)",
    "00002ad2-0000-1000-8000-00805f9b34fb": "Indoor Bike Data (0x2AD2)",
    "00002ad3-0000-1000-8000-00805f9b34fb": "Training Status (0x2AD3)",
    "00002ad6-0000-1000-8000-00805f9b34fb": "Supported Resistance Level Range (0x2AD6)",
    "00002ad8-0000-1000-8000-00805f9b34fb": "Supported Power Range (0x2AD8)",
    "00002ad9-0000-1000-8000-00805f9b34fb": "Fitness Machine Control Point (0x2AD9)",
    "00002ada-0000-1000-8000-00805f9b34fb": "Fitness Machine Status (0x2ADA)",
    # Tacx FE-C over BLE
    "6e40fec2-b5a3-f393-e0a9-e50e24dcca9e": "Tacx FE-C RX / Notify",
    "6e40fec3-b5a3-f393-e0a9-e50e24dcca9e": "Tacx FE-C TX / Write",
    # Zwift Proprietary
    "00000002-19ca-4651-86e5-fa29dcdd09d1": "Zwift Async / Measurement (Notify)",
    "00000003-19ca-4651-86e5-fa29dcdd09d1": "Zwift Sync RX / Control Point (Write)",
    "00000004-19ca-4651-86e5-fa29dcdd09d1": "Zwift Sync TX (Indicate)",
    # Sterzo Steering
    "347b0030-7635-408b-8918-8ff3949ce592": "Sterzo Steering Angle (Notify)",
    "347b0031-7635-408b-8918-8ff3949ce592": "Sterzo Challenge / Control (Write)",
    "347b0032-7635-408b-8918-8ff3949ce592": "Sterzo Challenge Response (Indicate)",
}

# Safe, read-only metadata/feature characteristics to sample during GATT inspection.
SAFE_READ_CHARS: set[str] = {
    "00002a00-0000-1000-8000-00805f9b34fb",  # Device Name
    "00002a29-0000-1000-8000-00805f9b34fb",  # Manufacturer Name
    "00002a24-0000-1000-8000-00805f9b34fb",  # Model Number
    "00002a25-0000-1000-8000-00805f9b34fb",  # Serial Number
    "00002a27-0000-1000-8000-00805f9b34fb",  # Hardware Revision
    "00002a26-0000-1000-8000-00805f9b34fb",  # Firmware Revision
    "00002a28-0000-1000-8000-00805f9b34fb",  # Software Revision
    "00002a19-0000-1000-8000-00805f9b34fb",  # Battery Level
    "00002a38-0000-1000-8000-00805f9b34fb",  # Body Sensor Location
    "00002a5c-0000-1000-8000-00805f9b34fb",  # CSC Feature
    "00002a5d-0000-1000-8000-00805f9b34fb",  # Sensor Location
    "00002a65-0000-1000-8000-00805f9b34fb",  # Cycling Power Feature
    "00002acc-0000-1000-8000-00805f9b34fb",  # FTMS Feature
    "00002ad6-0000-1000-8000-00805f9b34fb",  # Supported Resistance Range
    "00002ad8-0000-1000-8000-00805f9b34fb",  # Supported Power Range
}

UTF8_STRING_CHARS: set[str] = {
    "00002a00-0000-1000-8000-00805f9b34fb",
    "00002a29-0000-1000-8000-00805f9b34fb",
    "00002a24-0000-1000-8000-00805f9b34fb",
    "00002a25-0000-1000-8000-00805f9b34fb",
    "00002a27-0000-1000-8000-00805f9b34fb",
    "00002a26-0000-1000-8000-00805f9b34fb",
    "00002a28-0000-1000-8000-00805f9b34fb",
}

KNOWN_MANUFACTURERS: dict[int, str] = {
    0x004C: "Apple",
    0x0059: "Nordic Semiconductor",
    0x0087: "Garmin",
    0x0006: "Microsoft",
    0x0075: "Samsung",
    0x00E0: "Google",
    0x0157: "Anhui Huami",
    0x026B: "Wahoo Fitness",
    0x0660: "Tacx",
    0x094A: "Zwift",
}

ZWIFT_DEVICE_TYPES: dict[int, str] = {
    0x02: "Zwift Play (Right)",
    0x03: "Zwift Play (Left)",
    0x07: "Zwift Ride (Left / Primary)",
    0x08: "Zwift Ride (Right)",
    0x09: "Zwift Click (v1)",
    0x0A: "Zwift Click v2 (Side A / 0x0A)",
    0x0B: "Zwift Click v2 (Side B / 0x0B)",
}

CYCLING_SERVICE_UUIDS: set[str] = {
    "0000180d-0000-1000-8000-00805f9b34fb",  # HRS
    "00001816-0000-1000-8000-00805f9b34fb",  # CSCS
    "00001818-0000-1000-8000-00805f9b34fb",  # CPS
    "00001826-0000-1000-8000-00805f9b34fb",  # FTMS
    "0000fc82-0000-1000-8000-00805f9b34fb",  # Zwift 0xFC82
    "00000001-19ca-4651-86e5-fa29dcdd09d1",  # Zwift RC1/ZVS
    "6e40fec1-b5a3-f393-e0a9-e50e24dcca9e",  # Tacx FE-C
    "347b0001-7635-408b-8918-8ff3949ce592",  # Sterzo Steering
}

INTERESTING_NAME_KEYWORDS: tuple[str, ...] = (
    "tacx",
    "neo",
    "alpine",
    "garmin",
    "epix",
    "zwift",
    "click",
    "play",
    "sf2",
    "sterzo",
    "kickr",
    "hrm",
)


def normalize_uuid(uuid: str) -> str:
    """Normalize a 16-bit or 128-bit UUID string to lowercase 128-bit form."""
    u = uuid.strip().lower()
    if len(u) == 4:
        return f"0000{u}{BT_BASE_SUFFIX}"
    return u


def short_uuid(uuid: str) -> str:
    """Return 4-char hex for Bluetooth SIG base UUIDs, otherwise full UUID."""
    u = normalize_uuid(uuid)
    if u.startswith("0000") and u.endswith(BT_BASE_SUFFIX):
        return f"0x{u[4:8].upper()}"
    return u


def describe_service(uuid: str) -> str:
    u = normalize_uuid(uuid)
    return KNOWN_SERVICES.get(u, short_uuid(u))


def describe_characteristic(uuid: str) -> str:
    u = normalize_uuid(uuid)
    return KNOWN_CHARACTERISTICS.get(u, short_uuid(u))


def decode_manufacturer_data(mfg_data: dict[int, bytes]) -> list[dict[str, Any]]:
    """Decode raw manufacturer data dict into structured, human-readable records."""
    decoded: list[dict[str, Any]] = []
    for company_id, payload in sorted(mfg_data.items()):
        entry: dict[str, Any] = {
            "company_id": f"0x{company_id:04X}",
            "company_name": KNOWN_MANUFACTURERS.get(company_id, "Unknown"),
            "hex": payload.hex(),
        }
        if company_id == 0x094A and len(payload) >= 1:
            device_type = payload[0]
            entry["zwift_device_type"] = ZWIFT_DEVICE_TYPES.get(
                device_type, f"Unknown (0x{device_type:02X})"
            )
            if len(payload) >= 3:
                entry["zwift_short_id"] = payload[1:3].hex()
        decoded.append(entry)
    return decoded


def is_interesting_device(record: dict[str, Any]) -> bool:
    """Return True if a scanned device looks like cycling/Zwift/Garmin/Tacx gear."""
    name = (record.get("name") or "").lower()
    if any(kw in name for kw in INTERESTING_NAME_KEYWORDS):
        return True
    for svc in record.get("service_uuids", []):
        if normalize_uuid(svc) in CYCLING_SERVICE_UUIDS:
            return True
    for mfg in record.get("manufacturer_data", []):
        if mfg.get("company_id") in ("0x094A", "0x0087", "0x0660", "0x026B"):
            return True
    return False


def _import_bleak() -> tuple[Any, Any]:
    try:
        from bleak import BleakClient, BleakScanner
    except ImportError:
        print(
            "Error: 'bleak' is not installed.\n"
            "Install dependencies first:\n"
            "  python -m venv .venv\n"
            "  .\\.venv\\Scripts\\Activate.ps1\n"
            "  pip install -e .",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
    return BleakScanner, BleakClient


async def run_scan(timeout: float) -> list[dict[str, Any]]:
    """Scan for nearby BLE devices and return structured advertisement records."""
    BleakScanner, _ = _import_bleak()
    discovered = await BleakScanner.discover(timeout=timeout, return_adv=True)

    records: list[dict[str, Any]] = []
    for address, (device, adv) in discovered.items():
        service_uuids = [normalize_uuid(u) for u in (adv.service_uuids or [])]
        mfg_decoded = decode_manufacturer_data(adv.manufacturer_data or {})
        name = adv.local_name or device.name or ""
        record: dict[str, Any] = {
            "address": address,
            "name": name,
            "rssi": adv.rssi,
            "tx_power": adv.tx_power,
            "service_uuids": service_uuids,
            "service_labels": [describe_service(u) for u in service_uuids],
            "manufacturer_data": mfg_decoded,
            "service_data": {
                normalize_uuid(k): v.hex() for k, v in (adv.service_data or {}).items()
            },
        }
        record["interesting"] = is_interesting_device(record)
        records.append(record)

    # Sort interesting devices first, then strongest RSSI.
    records.sort(
        key=lambda r: (
            0 if r["interesting"] else 1,
            -(r["rssi"] if r["rssi"] is not None else -999),
            r["name"].lower(),
        )
    )
    return records


def print_scan_results(records: list[dict[str, Any]], show_all: bool) -> list[dict[str, Any]]:
    """Print discovered devices in a readable table and return the displayed slice."""
    displayed = records if show_all else [r for r in records if r["interesting"]]
    hidden_count = len(records) - len(displayed)

    if not displayed:
        print("No matching cycling/Zwift BLE devices found.")
        if hidden_count > 0:
            print(f"({hidden_count} other BLE devices were seen; re-run with --all to show them.)")
        return displayed

    hidden_note = f" ({hidden_count} other BLE devices hidden; use --all)" if hidden_count else ""
    print(f"\nFound {len(displayed)} device(s){hidden_note}:\n")
    for idx, rec in enumerate(displayed, start=1):
        star = "*" if rec["interesting"] else " "
        name = rec["name"] or "<unnamed>"
        rssi = f"{rec['rssi']} dBm" if rec["rssi"] is not None else "n/a"
        print(f" [{idx:>2}]{star} {name:<28}  {rec['address']}  RSSI: {rssi}")
        if rec["service_labels"]:
            print(f"       Services: {', '.join(rec['service_labels'])}")
        if rec["manufacturer_data"]:
            mfg_parts = []
            for m in rec["manufacturer_data"]:
                desc = f"{m['company_name']} ({m['company_id']}): {m['hex']}"
                if "zwift_device_type" in m:
                    desc += f" [{m['zwift_device_type']}]"
                mfg_parts.append(desc)
            print(f"       Mfg Data: {'; '.join(mfg_parts)}")
    print()
    return displayed


async def inspect_device(
    address: str,
    adv_record: dict[str, Any] | None = None,
    connect_timeout: float = 15.0,
) -> dict[str, Any]:
    """Connect to a BLE peripheral and dump its full GATT service/characteristic table."""
    _, BleakClient = _import_bleak()

    report: dict[str, Any] = {
        "address": address,
        "name": adv_record.get("name", "") if adv_record else "",
        "advertisement": adv_record,
        "inspected_at": datetime.now(timezone.utc).isoformat(),
        "connected": False,
        "error": None,
        "services": [],
    }

    try:
        async with BleakClient(address, timeout=connect_timeout) as client:
            report["connected"] = True
            for service in client.services:
                svc_uuid = normalize_uuid(service.uuid)
                svc_entry: dict[str, Any] = {
                    "uuid": svc_uuid,
                    "short_uuid": short_uuid(svc_uuid),
                    "label": describe_service(svc_uuid),
                    "handle": service.handle,
                    "characteristics": [],
                }
                for char in service.characteristics:
                    char_uuid = normalize_uuid(char.uuid)
                    char_entry: dict[str, Any] = {
                        "uuid": char_uuid,
                        "short_uuid": short_uuid(char_uuid),
                        "label": describe_characteristic(char_uuid),
                        "handle": char.handle,
                        "properties": list(char.properties),
                        "descriptors": [
                            {
                                "uuid": normalize_uuid(d.uuid),
                                "short_uuid": short_uuid(d.uuid),
                                "handle": d.handle,
                            }
                            for d in char.descriptors
                        ],
                    }

                    if char_uuid in SAFE_READ_CHARS and "read" in char.properties:
                        try:
                            raw = bytes(await client.read_gatt_char(char))
                            char_entry["value_hex"] = raw.hex()
                            if char_uuid in UTF8_STRING_CHARS:
                                char_entry["value_text"] = raw.decode("utf-8", errors="replace").strip("\x00")
                            elif char_uuid == "00002a19-0000-1000-8000-00805f9b34fb" and len(raw) >= 1:
                                char_entry["value_decoded"] = f"{raw[0]}%"
                        except Exception as exc:
                            char_entry["read_error"] = str(exc)

                    svc_entry["characteristics"].append(char_entry)
                report["services"].append(svc_entry)
    except Exception as exc:
        report["error"] = str(exc)

    return report


def print_gatt_report(report: dict[str, Any]) -> None:
    """Pretty-print a device GATT inspection report."""
    title = report["name"] or "<unnamed>"
    print("=" * 72)
    print(f"DEVICE: {title} ({report['address']})")
    print("=" * 72)

    if not report["connected"]:
        print(f"  FAILED TO CONNECT: {report['error']}\n")
        return

    for svc in report["services"]:
        print(f"\n  Service: {svc['label']}")
        print(f"    UUID:   {svc['uuid']} (handle {svc['handle']})")
        for ch in svc["characteristics"]:
            props = ", ".join(ch["properties"])
            print(f"    ├─ Char: {ch['label']}")
            print(f"    │    UUID:  {ch['uuid']} (handle {ch['handle']}) [{props}]")
            if "value_text" in ch:
                print(f"    │    Value: \"{ch['value_text']}\" (0x{ch['value_hex']})")
            elif "value_decoded" in ch:
                print(f"    │    Value: {ch['value_decoded']} (0x{ch['value_hex']})")
            elif "value_hex" in ch:
                print(f"    │    Value: 0x{ch['value_hex']}")
            elif "read_error" in ch:
                print(f"    │    Read error: {ch['read_error']}")
            if ch["descriptors"]:
                desc_str = ", ".join(f"{d['short_uuid']}(h={d['handle']})" for d in ch["descriptors"])
                print(f"    │    Desc:  {desc_str}")
    print()


def default_scans_dir() -> Path:
    """Return docs/device-scans relative to repo root if present, else ./device-scans."""
    repo_candidate = Path(__file__).resolve().parents[2] / "docs" / "device-scans"
    if repo_candidate.parent.exists():
        return repo_candidate
    return Path.cwd() / "device-scans"


def save_json(payload: dict[str, Any], prefix: str, output_dir: Path | None) -> Path:
    target_dir = output_dir or default_scans_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = target_dir / f"{prefix}_{ts}.json"
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return out_path


def select_interactive(displayed: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Prompt the user to choose numbered devices to inspect."""
    if not displayed:
        return []
    raw = input("Enter device numbers to inspect (e.g. 1,2,4 or 'all', empty to cancel): ").strip()
    if not raw:
        return []
    if raw.lower() == "all":
        return displayed

    chosen: list[dict[str, Any]] = []
    seen: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            idx = int(part)
        except ValueError:
            print(f"Ignoring invalid selection: {part!r}")
            continue
        if 1 <= idx <= len(displayed) and idx not in seen:
            seen.add(idx)
            chosen.append(displayed[idx - 1])
        else:
            print(f"Ignoring out-of-range selection: {idx}")
    return chosen


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wattbridge-scan",
        description="Scan and inspect BLE cycling / Zwift / Tacx / Garmin devices.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    scan_p = sub.add_parser("scan", help="Scan for nearby BLE devices and decode cycling/Zwift ads.")
    scan_p.add_argument("--timeout", type=float, default=10.0, help="Scan duration in seconds (default: 10).")
    scan_p.add_argument("--all", action="store_true", help="Show all nearby BLE devices, not just cycling/Zwift gear.")
    scan_p.add_argument("--save", action="store_true", help="Save scan results JSON into docs/device-scans/.")
    scan_p.add_argument("--out-dir", type=Path, default=None, help="Custom output directory for --save.")

    insp_p = sub.add_parser("inspect", help="Connect to devices and dump full GATT services & characteristics.")
    insp_p.add_argument("--timeout", type=float, default=10.0, help="Initial scan duration in seconds (default: 10).")
    insp_p.add_argument(
        "--connect-timeout",
        type=float,
        default=15.0,
        help="Per-device BLE connect timeout in seconds.",
    )
    insp_p.add_argument("--address", action="append", default=[], help="Exact BLE address to inspect (repeatable).")
    insp_p.add_argument(
        "--match",
        action="append",
        default=[],
        help="Case-insensitive name substring to auto-inspect (repeatable).",
    )
    insp_p.add_argument("--all", action="store_true", help="Show all BLE devices when selecting interactively.")
    insp_p.add_argument("--save", action="store_true", help="Save full GATT inspection JSON into docs/device-scans/.")
    insp_p.add_argument("--out-dir", type=Path, default=None, help="Custom output directory for --save.")

    return parser


async def async_main(args: argparse.Namespace) -> int:
    if args.command == "scan":
        print(f"Scanning for BLE devices for {args.timeout:.1f}s...")
        records = await run_scan(args.timeout)
        print_scan_results(records, show_all=args.all)
        if args.save:
            path = save_json(
                {
                    "scanned_at": datetime.now(timezone.utc).isoformat(),
                    "timeout_s": args.timeout,
                    "devices": records,
                },
                prefix="scan",
                output_dir=args.out_dir,
            )
            print(f"Saved scan JSON to: {path}")
        return 0

    if args.command == "inspect":
        targets: list[tuple[str, dict[str, Any] | None]] = []

        if args.address and not args.match:
            targets = [(addr, None) for addr in args.address]
        else:
            print(f"Scanning for BLE devices for {args.timeout:.1f}s...")
            records = await run_scan(args.timeout)
            by_addr = {r["address"].lower(): r for r in records}

            if args.address or args.match:
                seen_addrs: set[str] = set()
                for addr in args.address:
                    key = addr.lower()
                    if key not in seen_addrs:
                        seen_addrs.add(key)
                        targets.append((addr, by_addr.get(key)))
                patterns = [m.lower() for m in args.match]
                for rec in records:
                    name_l = (rec["name"] or "").lower()
                    if any(p in name_l for p in patterns):
                        key = rec["address"].lower()
                        if key not in seen_addrs:
                            seen_addrs.add(key)
                            targets.append((rec["address"], rec))
                if not targets:
                    print("No discovered devices matched your --match/--address filters.")
                    print_scan_results(records, show_all=True)
                    return 1
            else:
                displayed = print_scan_results(records, show_all=args.all)
                chosen = select_interactive(displayed)
                targets = [(rec["address"], rec) for rec in chosen]

        if not targets:
            print("No devices selected.")
            return 0

        reports: list[dict[str, Any]] = []
        for addr, adv_rec in targets:
            label = (adv_rec.get("name") if adv_rec else "") or addr
            print(f"Connecting to {label} ({addr})...")
            rep = await inspect_device(addr, adv_record=adv_rec, connect_timeout=args.connect_timeout)
            print_gatt_report(rep)
            reports.append(rep)

        if args.save:
            path = save_json(
                {
                    "inspected_at": datetime.now(timezone.utc).isoformat(),
                    "devices": reports,
                },
                prefix="gatt_inspect",
                output_dir=args.out_dir,
            )
            print(f"Saved GATT inspection JSON to: {path}")
        return 0

    return 1


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        exit_code = asyncio.run(async_main(args))
    except KeyboardInterrupt:
        print("\nInterrupted.")
        exit_code = 130
    raise SystemExit(exit_code)


if __name__ == "__main__":
    main()
