# btbridge

A DIY Bluetooth / DirCon bridge to aggregate multiple indoor cycling devices so they work reliably with **Zwift on Apple TV** (bypassing Apple TV's 2-slot BLE app limit without relying on the Zwift Companion app).

## Target Hardware Setup

* **Smart Trainer:** Tacx Neo 2T (Power, Cadence, Controllable Resistance, Road Feel, Zwift Virtual Shifting)
* **Gradient / Steering:** Tacx Alpine (incline driven by Neo 2T; steering is a separate BLE channel)
* **Heart Rate:** Garmin Epix Pro Gen 2 (BLE Heart Rate broadcast)
* **Virtual Shifting / Controls:** Zwift Click v2 (pair of controllers)
* **Zwift Host:** Apple TV (2 available BLE app slots + native LAN DirCon support)
* **Bridge Host:** Windows PC for initial discovery/prototyping → Raspberry Pi (Linux) for permanent deployment

## Project Documentation

* [docs/research.md](docs/research.md) — Protocol research, Apple TV BLE limits, **Option B (DirCon — primary plan)** vs. **Option A (Pure BLE — backup plan)**, and open hardware questions.
* `docs/device-scans/` — Saved BLE advertisement and GATT inspection dumps from real hardware.

## Quick Start (BLE Recon Scanner)

1. Create a virtual environment and install dependencies:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -e .
   ```

2. Wake up your cycling devices (Neo 2T powered on, Epix Pro broadcasting HR, Click v2 awake, Alpine powered/pairing mode) and run:
   ```powershell
   # Quick scan of nearby cycling/Zwift BLE devices
   python -m btbridge.scanner scan

   # Scan + interactively pick devices to inspect full GATT services/characteristics
   python -m btbridge.scanner inspect

   # Or auto-inspect matching devices and save JSON dump to docs/device-scans/
   python -m btbridge.scanner inspect --match Tacx --match NEO --match Alpine --match Epix --match Zwift --save
   ```
