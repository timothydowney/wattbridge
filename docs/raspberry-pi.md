# Running WattBridge 24/7 on a Raspberry Pi

Running WattBridge on a Raspberry Pi sitting near your smart trainer turns it into a **plug-and-forget pain cave appliance**:
* Always on, never sleeps, auto-starts on boot (`systemd`), and survives trainer power cycles or your watch leaving/returning day to day.
* Strong BLE signal right next to your trainer + optional wired Ethernet for rock-solid DirCon latency.
* Accessible from your phone at `http://wattbridge.local:8080` via Raspberry Pi's built-in `avahi-daemon`.
* Pure Python — no cross-compilation needed (all dependencies ship prebuilt ARM wheels on PyPI).

---

## Supported Models
Any Raspberry Pi with built-in Bluetooth (or a USB BLE dongle):
* **Raspberry Pi Zero 2 W** (tiny, Wi-Fi + BLE)
* **Raspberry Pi 3 B / 3 B+ / 4 / 5** (wired Ethernet + BLE — best option for rock-solid DirCon!)

---

## 1. Prepare Raspberry Pi OS
If your Pi has an older OS (Buster / Bullseye), a **fresh flash** is much faster and cleaner than upgrading in place—it gives you Python 3.11+ and modern BlueZ 5.66+ out of the box.

1. Use **Raspberry Pi Imager** to flash **Raspberry Pi OS Lite (64-bit, Bookworm or newer)** onto an SD card.
2. In Imager's **OS Customization** settings:
   * **Hostname:** `wattbridge` *(makes `http://wattbridge.local:8080` work automatically on phones/laptops)*
   * **Enable SSH** (password or SSH key)
   * **Wi-Fi credentials** (if not using wired Ethernet)
3. Boot the Pi near your trainer and SSH in:
   ```bash
   ssh <your-user>@wattbridge.local
   ```

---

## 2. Install WattBridge as a 24/7 Service
```bash
sudo apt-get update && sudo apt-get install -y git
git clone https://github.com/timothydowney/wattbridge.git
cd wattbridge
sudo ./scripts/install-pi.sh
```

What `install-pi.sh` does:
* Verifies Python 3.10+ and installs `python3-venv`, `bluez`, and `avahi-daemon`.
* Installs WattBridge into `/opt/wattbridge/.venv`.
* Stores your saved pairings (and optional Meross light config/key) in `/etc/wattbridge/wattbridge.json` (preserved across upgrades).
* Installs `/usr/local/bin/wattbridge-update` for one-command future upgrades.
* Enables and restarts `wattbridge.service` (`Restart=always`).
  *(Note: The systemd unit passes `--no-http-mdns` because Raspberry Pi's `avahi-daemon` already advertises `<hostname>.local` cleanly—preventing duplicate `.local` A-records!)*

---

## 3. Migrate Existing Config (Optional)
If you already paired your trainer, HRM, and Meross light strip on Windows or macOS, you can copy `wattbridge.json` straight to the Pi so you don't have to re-pair or re-fetch your Meross key:

```powershell
# From your Windows / macOS machine:
scp wattbridge.json <your-user>@wattbridge.local:/tmp/wattbridge.json
```

Then on the Pi:
```bash
sudo mv /tmp/wattbridge.json /etc/wattbridge/wattbridge.json
sudo chown $USER:bluetooth /etc/wattbridge/wattbridge.json
sudo systemctl restart wattbridge
```

---

## 4. Pair Your Gear Once From Your Phone
If starting fresh:
1. Open **`http://wattbridge.local:8080`** on your phone (same Wi-Fi network as the Pi and Apple TV).
2. Tap **Pair Trainer** → select your smart trainer (e.g., Tacx Neo 2T, Wahoo KICKR, etc.).
3. Enable **HR Broadcast** on your watch (or wear your chest strap) → tap **Pair Heart Rate** → select your HRM.
4. *(Optional)* Configure **Zone Lighting** for your Meross Wi-Fi LED strip (local LAN HTTP + `/proc/net/arp` DHCP IP auto-rediscovery work natively on Raspberry Pi).
5. *(Optional)* Tap **⚙ Settings** to customize the broadcast name (e.g. `WattBridge 07103`).
6. Done! Close the web page and leave the Pi running 24/7:
   * When your watch leaves the room or stops HR broadcast, WattBridge quietly transitions to `Searching` and automatically reconnects within seconds the next time you enable HR Broadcast.
   * When your trainer is power-cycled, WattBridge automatically reconnects and refreshes DirCon.

---

## 5. Useful Commands on the Pi
```bash
# Upgrade WattBridge to latest main (preserves /etc/wattbridge/wattbridge.json)
sudo wattbridge-update

# Check service status
sudo systemctl status wattbridge

# Watch live logs
journalctl -u wattbridge -f

# Restart after editing config manually
sudo systemctl restart wattbridge
```

---

## 6. Multi-Trainer Households (Running a 2nd Bridge)
If you have two trainers in the same room (e.g. a Tacx Neo 2T and a Wahoo KICKR CORE), you can run a second `systemd` instance with its own config file, DirCon port (`36867`), and Web UI port (`8081`):
```bash
/opt/wattbridge/.venv/bin/wattbridge \
  --config /etc/wattbridge/trainer2.json \
  --dircon-port 36867 \
  --web-port 8081 \
  --no-http-mdns
```
Each bridge auto-names using its trainer's unique ID (`WattBridge 29DE`, `WattBridge 67D0`, etc.) so both Apple TVs can pair to the right bike without confusion.

---

## 7. Optional: 4-LED GPIO Status Panel
Add 4 breadboard LEDs to your Raspberry Pi so you can glance down and see **Server**, **Trainer**, **HRM**, and **Zwift** status without opening your phone.

![WattBridge 4-LED GPIO Wiring Diagram](gpio-wiring.svg)

### Parts Needed
* **4× 5mm LEDs:** Green (Server), Yellow (Trainer), Red (HRM), Blue (Zwift)
* **4× 330 Ω Resistors** *(safe on 3.3V Pi GPIO; optional 220 Ω for Blue if you want it brighter)*
* **5× Female-to-Male Dupont Wires** + 400-point breadboard

### Default Pinout (40-Pin Header — Pi Zero 2 W / Pi 3 / Pi 4 / Pi 5)
| Indicator | Color | BCM GPIO | Physical Pin | Solid ON | Slow Blink | Off |
|---|---|---|---|---|---|---|
| **Server** | Green | `GPIO 17` | Pin **11** | Running | — | Stopped |
| **Trainer** | Yellow | `GPIO 27` | Pin **13** | Connected | Searching / Connecting | Unpaired |
| **HRM** | Red | `GPIO 22` | Pin **15** | Connected | Waiting for watch | Unpaired |
| **Zwift** | Blue | `GPIO 23` | Pin **16** | Paired | Ready / Waiting | DirCon stopped |
| **Ground** | *(rail)* | `GND` | Pin **9** (or 14) | — | — | — |

### Enable & Test
1. Open **⚙ Bridge Settings** in the Web UI (`http://wattbridge.local:8080`).
2. Expand **Raspberry Pi GPIO Status LEDs (4-LED Panel)**, check **Enable 4-LED GPIO status indicators**, and tap **Run Blink Test** to watch all 4 LEDs chase in sequence and flash together.
3. Tap **Save & Apply** — LEDs will automatically track live status and turn off cleanly when WattBridge stops.

