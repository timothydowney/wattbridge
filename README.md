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

## Quick Start

1. Create a virtual environment and install dependencies:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -e ".[dev]"
   ```

2. **BLE Recon Scanner** (inspect nearby cycling/Zwift devices):
   ```powershell
   .\.venv\Scripts\btbridge-scan.exe scan --save
   .\.venv\Scripts\btbridge-scan.exe inspect --save
   ```

3. **Option B DirCon Bridge Prototype** (exposes Neo 2T + optional Epix Pro to Zwift on Apple TV over LAN TCP `36866` using 0 Apple TV BLE slots):
   ```powershell
   # Trainer only (Tacx Neo 2T 07103)
   .\.venv\Scripts\btbridge-dircon.exe --trainer C9:65:0D:ED:29:DE --debug

   # Trainer + Epix Pro HR broadcast
   .\.venv\Scripts\btbridge-dircon.exe --trainer C9:65:0D:ED:29:DE --hrm 38:F9:F5:3E:78:88 --debug
   ```

## Planned Roadmap
1. **Milestone 1 (Now):** Lean CLI DirCon prototype (`btbridge-dircon`) verifying Neo 2T Virtual Shifting (`0xFC82`), Controllable resistance (`6e40fec1` / FTMS shim if needed), and Epix Pro HR (`0x180D`) with Zwift on Apple TV while Click v2 pairs natively to Apple TV's 2 BLE slots.
2. **Milestone 2:** Lightweight local **Web UI** (device scanner, select/persist devices to bridge, live connection & packet telemetry dashboard for troubleshooting).
3. **Milestone 3:** Tacx Alpine steering integration + Raspberry Pi `systemd` deployment.
