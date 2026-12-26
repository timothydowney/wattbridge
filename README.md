# WattBridge

An open-source **BLE-to-DirCon** indoor cycling sensor bridge that aggregates smart trainers and heart rate monitors over your local network—bypassing **Apple TV's 2-slot Bluetooth limit** without relying on the Zwift Companion phone app.

## Why WattBridge?

Apple TV allows only **2 direct BLE connections** for apps (the 3rd slot is reserved for the Siri Remote). Modern indoor cycling setups easily exceed that:
* Smart Trainer (Power, Cadence, Controllable Resistance, Virtual Shifting)
* Heart Rate Monitor (watch or chest strap)
* Virtual Shifting Controllers (e.g., Zwift Click v2 or Zwift Play, which consume **2 BLE slots** on their own)

**WattBridge** connects to your trainer and HRM over BLE (from a Raspberry Pi, Linux box, or Windows PC) and exposes them to Zwift on Apple TV as a single native **Direct Connect (DirCon / `_wahoo-fitness-tnp._tcp`)** LAN device—consuming **0 Apple TV BLE slots** and leaving both slots completely free for your handlebar controllers.

* Works with **any BLE smart trainer** (Tacx FE-C, FTMS, Cycling Power, Zwift Virtual Shifting `0xFC82`)—including older KICKR, Tacx, Elite, and Saris trainers.
* **Zero Companion app lag**—uses a direct, persistent local TCP connection (`36866`).
* **Multi-trainer household friendly**—auto-generates unique broadcast names (`WattBridge <ShortID>`) or custom names with configurable ports.

## Quick Start

1. Create a virtual environment and install WattBridge:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -e ".[dev]"
   ```

2. **Scan nearby cycling BLE devices** to find your trainer and HRM addresses:
   ```powershell
   wattbridge-scan scan
   # Optional: full GATT inspection saved to docs/device-scans/
   wattbridge-scan inspect --save
   ```

3. **Run the DirCon Bridge:**
   ```powershell
   # Trainer only (advertises as "WattBridge <last-4-MAC>" by default)
   wattbridge-dircon --trainer AA:BB:CC:DD:EE:FF

   # Trainer + Heart Rate Monitor with custom broadcast name
   wattbridge-dircon --trainer AA:BB:CC:DD:EE:FF --hrm 11:22:33:44:55:66 --name "WattBridge 07103" --debug
   ```

4. Open **Zwift on Apple TV** and pair your `WattBridge ...` device (shown with a Wi-Fi/network icon) for Power, Resistance, Cadence, and Heart Rate—then pair your controllers natively over Apple TV Bluetooth.

*(Windows note: Allow inbound TCP `36866` and mDNS UDP `5353` on Private networks when prompted by Windows Firewall.)*

## Roadmap

1. **Milestone 1 (Complete):** BLE GATT scanner (`wattbridge-scan`) + DirCon bridge prototype (`wattbridge-dircon`) verified live on Apple TV with Tacx Neo 2T (including Virtual Shifting `0xFC82`), Garmin Epix Pro Gen 2 HR (`0x180D`), and Zwift Click v2.
2. **Milestone 2 (Next):** Lightweight local **Web UI** inspired by Zwift's pairing screen—live BLE scanning with RSSI signal strength, device selection persisted to config, and real-time connection & telemetry troubleshooting.
3. **Milestone 3:** Turnkey **Raspberry Pi** deployment (`systemd` service) + multi-trainer profile support.
4. **Research Backlog:** Controller masquerading / sensor fusion (combining Zwift Click v2 buttons with Tacx Alpine physical handlebar steering).

See [docs/research.md](docs/research.md) for full protocol notes, real GATT dumps, and architecture comparisons.

## License

MIT License — see [LICENSE](LICENSE).
