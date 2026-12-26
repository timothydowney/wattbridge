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

2. **Start WattBridge (DirCon + Mobile-Friendly Web UI):**
   ```powershell
   wattbridge
   ```
   Open **`http://wattbridge.local:8080`** (or the printed LAN IP) from your phone or laptop to:
   * Scan nearby BLE devices with live **RSSI signal strength** and battery levels
   * Pair your **Smart Trainer** and **Heart Rate Monitor** (saved automatically to `wattbridge.json`)
   * Monitor live **Watts, RPM, BPM, Virtual Shifting, and Apple TV DirCon status**
   * *(Optional)* Connect a **Meross Wi-Fi LED light strip** for live **Power or Heart Rate zone lighting** over your local LAN (zero cloud calls during rides, automatic warm-white idle dimming, pre-ride state capture + one-click Revert, and DHCP IP auto-rediscovery)

3. Open **Zwift on Apple TV** and pair your `WattBridge ...` device (shown with a Wi-Fi/network icon) for Power, Resistance, Cadence, and Heart Rate—then pair your controllers natively over Apple TV Bluetooth.

### Standalone CLIs (Headless / Recon)
```powershell
# Scan or inspect BLE GATT tables
wattbridge-scan scan
wattbridge-scan inspect --save

# Run DirCon bridge without Web UI
wattbridge-dircon --trainer AA:BB:CC:DD:EE:FF --hrm 11:22:33:44:55:66
wattbridge-dircon --config wattbridge.json --debug
```

*(Windows note: WattBridge automatically prevents Windows idle sleep while running—use `--allow-sleep` to disable—though closing a laptop lid may still sleep depending on your Windows lid-close power setting. Allow inbound TCP `36866`, TCP `8080`, and mDNS UDP `5353` on Private networks when prompted by Windows Firewall.)*

## Always-On Raspberry Pi Deployment

For a plug-and-forget 24/7 pain cave bridge that sits next to your trainer and auto-reconnects across power cycles and watch absences, see **[docs/raspberry-pi.md](docs/raspberry-pi.md)** (includes a turnkey `scripts/install-pi.sh` + `systemd` service).

## Roadmap

1. **Milestone 1 (Complete):** BLE GATT scanner (`wattbridge-scan`) + DirCon bridge (`wattbridge-dircon`) verified live on Apple TV with Tacx Neo 2T (including Virtual Shifting `0xFC82`), Garmin Epix Pro Gen 2 HR (`0x180D`), and Zwift Click v2.
2. **Milestone 2 (Complete):** Persisted config (`wattbridge.json`), live telemetry decoders, and mobile-friendly Zwift-style pairing & troubleshooting **Web UI** (`wattbridge`, accessible via `http://wattbridge.local:8080`).
3. **Milestone 3 (Complete):** Windows sleep prevention (`power.py`), 24/7 BLE reconnect hardening, BLE battery levels (`0x180F`), and turnkey **Raspberry Pi** `systemd` deployment (`docs/raspberry-pi.md`).
4. **Milestone 4 (Complete — v1):** Local LAN **Meross Wi-Fi Zone Lighting** driven by live Power (FTP) or Heart Rate zones with pre-ride state capture/revert, warm-white idle ambient, and automatic DHCP IP rediscovery.
5. **Research Backlog:**
   * Smoother zone-light transitions (longer power smoothing / zone hysteresis / hardware transition tuning — HR zones currently feel smoother than power zones due to strip responsiveness).
   * Controller masquerading / sensor fusion (combining Zwift Click v2 buttons with Tacx Alpine physical handlebar steering).

See [docs/research.md](docs/research.md) for full protocol notes, real GATT dumps, and architecture comparisons.

## License

MIT License — see [LICENSE](LICENSE).
