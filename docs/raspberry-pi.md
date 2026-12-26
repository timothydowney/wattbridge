# Running WattBridge 24/7 on a Raspberry Pi

Running WattBridge on a Raspberry Pi sitting near your smart trainer turns it into a **plug-and-forget pain cave appliance**:
* Always on, never sleeps, auto-starts on boot (`systemd`), and survives trainer power cycles or your watch leaving/returning day to day.
* Strong BLE signal right next to your trainer + optional wired Ethernet for rock-solid DirCon latency.
* Accessible from your phone at `http://wattbridge.local:8080` via Raspberry Pi's built-in `avahi-daemon`.

---

## Supported Models
Any Raspberry Pi with built-in Bluetooth (or a USB BLE dongle):
* **Raspberry Pi Zero 2 W** (tiny, Wi-Fi + BLE)
* **Raspberry Pi 3 B / 3 B+ / 4 / 5** (wired Ethernet + BLE — best option for rock-solid DirCon!)

---

## 1. Prepare Raspberry Pi OS
1. Use **Raspberry Pi Imager** to flash **Raspberry Pi OS Lite (64-bit)** onto an SD card.
2. In Imager's **OS Customization** settings:
   * **Hostname:** `wattbridge` *(this makes `http://wattbridge.local:8080` work automatically on phones/laptops)*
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
* Installs `python3-venv`, `bluez`, and `avahi-daemon`.
* Installs WattBridge into `/opt/wattbridge/.venv`.
* Stores your saved pairings in `/etc/wattbridge/wattbridge.json` (preserved across upgrades).
* Enables and starts `wattbridge.service` (`Restart=always`).
  *(Note: The systemd unit passes `--no-http-mdns` because Raspberry Pi's `avahi-daemon` already advertises `<hostname>.local` cleanly—preventing duplicate `.local` A-records!)*

---

## 3. Pair Your Gear Once From Your Phone
1. Open **`http://wattbridge.local:8080`** on your phone (same Wi-Fi network as the Pi and Apple TV).
2. Tap **Pair Trainer** → select your smart trainer (e.g., Tacx Neo 2T, Wahoo KICKR, etc.).
3. Enable **HR Broadcast** on your watch (or wear your chest strap) → tap **Pair Heart Rate** → select your HRM.
4. *(Optional)* Tap **⚙ Settings** to customize the broadcast name (e.g. `WattBridge 07103`).
5. Done! You can close the web page and leave the Pi running 24/7.
   * When your watch leaves the room or stops HR broadcast, WattBridge quietly transitions to `Searching` and automatically reconnects within seconds the next time you enable HR Broadcast.
   * When your trainer is power-cycled, WattBridge automatically reconnects and refreshes DirCon.

---

## 4. Useful Commands on the Pi
```bash
# Check service status
sudo systemctl status wattbridge

# Watch live logs
journalctl -u wattbridge -f

# Restart after editing config manually
sudo systemctl restart wattbridge

# Upgrade WattBridge to latest main
cd ~/wattbridge && git pull && sudo ./scripts/install-pi.sh
```

---

## 5. Multi-Trainer Households (Running a 2nd Bridge)
If you have two trainers in the same room (e.g. a Tacx Neo 2T and a Wahoo KICKR CORE), you can run a second `systemd` instance with its own config file, DirCon port (`36867`), and Web UI port (`8081`):
```bash
/opt/wattbridge/.venv/bin/wattbridge \
  --config /etc/wattbridge/trainer2.json \
  --dircon-port 36867 \
  --web-port 8081 \
  --no-http-mdns
```
Each bridge auto-names using its trainer's unique ID (`WattBridge 29DE`, `WattBridge 67D0`, etc.) so both Apple TVs can pair to the right bike without confusion.
