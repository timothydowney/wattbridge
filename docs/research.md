# WattBridge — Bluetooth / DirCon Bridging Research for Zwift on Apple TV

*Last updated: 2026-12-26*

## 1. Problem Statement

**Goal:** Connect four indoor cycling devices reliably to **Zwift on Apple TV** with **Virtual Shifting** enabled (and ideally **Tacx Alpine steering** too), without relying on the Zwift Companion phone app (which is unstable and laggy over phone Wi-Fi).

### Apple TV Hard Constraint
* Apple TV (tvOS) allows a maximum of **3 simultaneous BLE peripheral connections** system-wide.
* **1 slot** is permanently reserved for the Siri Remote.
* **Only 2 BLE slots** remain available for Zwift.

---

## 2. Target Device Inventory & Protocol Research

Depending on how Zwift Click v2 pairs, this setup requires **4 to 5 BLE links**:

| Device | Expected BLE Links | Known GATT Services / Protocols | Notes & Bridging Implications |
| :--- | :---: | :--- | :--- |
| **Tacx Neo 2T** | 1 | • **FTMS** (`0x1826`) — Power, Cadence, Resistance/Sim control<br>• **Cycling Power Service (CPS)** (`0x1818`)<br>• **Cycling Speed & Cadence (CSCS)** (`0x1816`)<br>• **Tacx FE-C over BLE** (`6E40FEC1-B5A3-F393-E0A9-E50E24DCCA9E`, RX/TX `...FEC2`/`...FEC3`) — Road Feel & Alpine grade sync<br>• **Zwift Virtual Shifting (ZVS)** (`0xFC82` and/or legacy `00000001-19ca-4651-86e5-fa29dcdd09d1`) | Must proxy **all** trainer services transparently so Virtual Shifting, Road Feel, and Neo 2T → Alpine incline simulation continue working natively. |
| **Garmin Epix Pro Gen 2** | 1 | • **Heart Rate Service (HRS)** (`0x180D`), Heart Rate Measurement (`0x2A37`), Body Sensor Location (`0x2A38`) | Standard Bluetooth SIG profile, unencrypted, trivial to aggregate alongside trainer services. |
| **Tacx Alpine** | 1 (Steering only) | • **Incline/Decline:** Driven directly by Tacx Neo 2T (no extra Zwift channel needed).<br>• **Steering:** Separate BLE peripheral paired under Zwift's *Controls* tile. Exact GATT service UUID **TBD via scan** (likely Elite Sterzo-style `347b0001-7635-408b-8918-8ff3949ce592` or Garmin/Zwift proprietary service). | Lowest priority for v1, nice-to-have later. Note: Zwift allows only one active steering axis at a time, though Alpine handlebar steering can coexist with Click v2 shifting/menu buttons. |
| **Zwift Click v2** (pair of controllers) | 1 or 2 *(verify via scan)* | • **Zwift Race Controller Service** (`00000001-19ca-4651-86e5-fa29dcdd09d1` / `0xFC82`)<br>• **Manufacturer Data:** Company ID `0x094A` + device type byte (`0x02`=Play R, `0x03`=Play L, `0x07`/`0x08`=Ride L/R, `0x09`=Click, etc.) | Original Zwift Play used 2 independent BLE links with an ECDH (P-256) + HKDF + AES-CCM handshake (`RideOn`). Newer hardware (Zwift Ride `Zwift SF2` / Click v2) moved toward simplified/unencrypted protocols. Scanning our real Click v2 pods will confirm exact slot count and UUIDs. |

### Why "Everything in One Single BLE Peripheral" Is Tricky
1. **FTMS + HRS + Sterzo-style Steering on one peripheral** is well-proven (Wahoo KICKR Bridge, JetBlack Victory, Homewind, DIY ESP32 hubs).
2. **Adding Zwift Controller emulation onto that *same* BLE peripheral** risks a pairing-scanner collision: Zwift identifies controllers via Manufacturer Data (`0x094A`) and shares the `0xFC82` / `00000001-...` service UUID space with trainer virtual shifting.
3. Because Apple TV gives us **2 BLE slots** *plus* **LAN DirCon**, we don't need to force everything into a single colliding BLE peripheral.

---

## 3. Candidate Architectures

### Option B (Primary Plan): DirCon (Direct Connect over LAN) Bridge

**Summary:** Connect to the Neo 2T and Garmin Epix Pro (and optionally Alpine) via BLE from our bridge, and expose them to Apple TV over the local network using **Wahoo Direct Connect (DirCon)**—leaving **both** Apple TV BLE slots completely free for Zwift Click v2 (and Alpine if a slot remains).

```text
[Tacx Neo 2T]   ──BLE──┐
                       ├──► [Python DirCon Bridge] ──TCP:36866 (LAN)──► [Apple TV / Zwift]
[Garmin Epix 2] ──BLE──┤      (Windows now, Pi later)                    (0 BLE slots used!)
[Tacx Alpine*]  ──BLE──┘
                                                                        Apple TV BLE Slots:
[Zwift Click v2] ───────────────────Direct BLE────────────────────────► Slot 1 (and Slot 2 if dual-pod)
```

#### Technical Details of DirCon
* **Discovery:** mDNS (`UDP 5353`) advertising service type `_wahoo-fitness-tnp._tcp.local`.
* **mDNS TXT Record:** Includes device metadata (`mac-address`, `serial-number`) and `ble-service-uuids` (comma-separated list of exposed GATT services, e.g., `1826,1818,1816,180D,FC82,...`).
* **Transport:** Persistent TCP connection on port **`36866`**.
* **Wire Protocol:** Binary framed **"BLE GATT over TCP"**—supports Discover Services, Discover Characteristics, Read, Write, Enable Notifications/Indications, and Unsolicited Notifications.
* **Why Zwift Supports It Natively:** This is the exact protocol used by Wahoo KICKR v6 / Move, JetBlack Victory (which bridges HRM `0x180D` over Wi-Fi/DirCon to Apple TV), and open-source ESP32 bridges like `JuergenLeber/SHIFTR` (which targets Tacx Neo 2T virtual shifting).

#### Pros
* **Zero Apple TV BLE slots** consumed by Trainer + Heart Rate (+ possibly Alpine steering if Zwift accepts its steering UUID over DirCon).
* **Virtual Shifting works transparently:** Proxies the Neo 2T's raw GATT services/characteristics without needing to decode proprietary virtual shifting or Road Feel packets.
* **Click v2 pairs natively to Apple TV:** Works whether Click v2 uses 1 BLE slot or 2 BLE slots—no controller reverse-engineering or emulation required.
* **Cross-platform dev → prod:** Only requires BLE **Central** (client) + TCP/mDNS. Runs identically in Python on **Windows** today for development and deploys cleanly onto a **Raspberry Pi** (ideally over wired Ethernet) later.
* **No 31-byte BLE advertising limit:** `ble-service-uuids` in mDNS TXT can list as many services as needed.
* **Reliable compared to Zwift Companion:** Dedicated daemon + persistent local TCP socket (no iOS/Android background throttling or Companion relay layer).

#### Cons / Requirements
* Bridge host and Apple TV must be on the **same local subnet** (mDNS UDP `5353` must not be blocked by AP client isolation / guest VLANs).
* Firewall on Windows must permit inbound TCP `36866` and mDNS UDP `5353` on Private networks.

---

### Option A (Backup Plan): Pure BLE Multiplexing Bridge

**Summary:** Run a Raspberry Pi (Linux BlueZ) or ESP32 (NimBLE) acting simultaneously as a **BLE Central** (connected to Neo 2T + Epix Pro + optionally Alpine) and a **BLE Peripheral** (advertising a single combined GATT server to Apple TV Slot 1).

```text
[Tacx Neo 2T]   ──BLE──┐
                       ├──► [Raspberry Pi / ESP32] ──BLE (Slot 1)──► [Apple TV / Zwift]
[Garmin Epix 2] ──BLE──┘     (Central + Peripheral)
                                                                      Apple TV BLE Slot 2:
[Zwift Click v2] ──────────────────Direct BLE───────────────────────► Slot 2*
```

*\*If Click v2 requires 2 independent BLE slots, Option A would ALSO have to intercept both Click v2 pods and emulate a single unified controller (e.g., `Zwift SF2` / Zwift Ride) on a second virtual BLE peripheral.*

#### Pros
* Zero dependency on home LAN, Wi-Fi, mDNS, or router configuration—pure local Bluetooth to Apple TV.

#### Cons / Why We Deferred It
* **Not viable on Windows:** Windows WinRT (`GattServiceProvider` / `bless`) restricts BLE advertising payloads (custom service lists, manufacturer data), lacks reliable peripheral support across many adapters, and has flaky FTMS Indication handling. Must be developed directly on **Linux (Raspberry Pi / BlueZ)** or **ESP32 (NimBLE)**.
* **BLE radio contention:** Running Central + Peripheral simultaneously on a Raspberry Pi's single onboard BT chip can cause micro-stutters; best practice is adding a second USB BLE dongle (one radio for Central, one for Peripheral).
* **31-byte advertising constraint:** Requires careful primary advertisement + scan response packing so tvOS/Zwift discovers all bundled services.
* **Tighter Apple TV slot math** if Click v2 uses 2 BLE connections.

---

## 4. Platform & Language Choice

| Phase | Hardware | Language & Stack | Rationale |
| :--- | :--- | :--- | :--- |
| **Phase 1: Recon & Prototype (Now)** | Windows PC | **Python 3.10+** (`bleak`, `zeroconf`, `asyncio`) | Fast iteration, clean cross-platform BLE Central + TCP/mDNS, zero rewrite to move to Pi. |
| **Phase 2: Permanent Deployment** | Raspberry Pi (wired Ethernet preferred) | Same **Python** service (`systemd`) — or optional rewrite to **Rust** (`bluer`) / **ESP32 C++** (NimBLE + W5500/WT32-ETH01) | Pi is already on hand; ESP32 is an optional future upgrade if an instant-boot microcontroller appliance is wanted. |

---

## 5. Hardware BLE Scan Findings (2026-12-26)

Saved raw dumps:
* `docs/device-scans/scan_20261226_123208.json`
* `docs/device-scans/gatt_inspect_20261226_123409.json`

### Confirmed Hardware Inventory & GATT Tables

1. **Tacx Neo 2T (`Tacx Neo 2T 07103`, `C9:65:0D:ED:29:DE`)**
   * **Device Info (`0x180A`):** Manufacturer `Tacx`, Model `T2875`, Serial `07103`, HW `1`, FW `2.7.0`.
   * **Important Surprise:** Does **NOT** expose FTMS (`0x1826`)! Instead exposes:
     * **CSCS (`0x1816`)**: `0x2A5B` (notify), `0x2A5C` (`0x0700`), `0x2A5D` (`0x0c`), `0x2A55` (write/indicate).
     * **CPS (`0x1818`)**: `0x2A63` (notify), `0x2A65` (`0x2c000100`), `0x2A5D` (`0x0c`), `0x2A64` (notify), `0x2A66` (write/indicate).
     * **Tacx FE-C over BLE (`6e40fec1-b5a3-f393-e0a9-e50e24dcca9e`)**: `6e40fec2` (notify), `6e40fec3` (write / write-without-response) — carries controllable resistance, grade, Road Feel, and Alpine incline sync.
     * **Zwift Virtual Shifting (`0xFC82`)**: `00000002-19ca-4651-86e5-fa29dcdd09d1` (notify), `00000003-...` (write-without-response), `00000004-...` (indicate). Advertises `service_data[0xFC82] = 0x01`.
     * Proprietary / utility services: `0xFE59` (Nordic DFU), `cf285001-...`, `fe03a000-...`, `fa1c030e-...`.
   * **Note:** Two Wahoo `KICKR CORE` trainers (`70A9`, `54AD`) are also in radio range—our bridge must explicitly bind by target MAC address (`C9:65:0D:ED:29:DE`).

2. **Zwift Click v2 — Confirmed TWO Independent BLE Peripherals!**
   * **Pod A (`C0:4A:0E:F6:E1:C9`):** Name `Zwift Click`, Serial `0A-C04A0EF6E1C9`, HW `B.0`, FW `1.1.0`, Battery `90%`, Mfg `0x094A: 0ae1c9` (type `0x0A`), `service_data[0xFC82] = 0x00`.
   * **Pod B (`F4:C4:59:2D:D5:F7`):** Name `Zwift Click`, Serial `0B-34C4592DD5F7`, HW `B.0`, FW `1.1.0`, Battery `90%`, Mfg `0x094A: 0bd5f7` (type `0x0B`), `service_data[0xFC82] = 0x02`.
   * Both expose `0xFC82` (`00000002`, `00000003`, `00000004`, plus `00000100`, `00000101`, `00000102`), `0x180A`, and `0x180F`.
   * **Architecture Impact:** Because Click v2 occupies **both** of Apple TV's 2 BLE slots all by itself, **Option B (DirCon)** is decisively superior to Option A—it moves Neo 2T + Epix Pro off Apple TV BLE completely (0 slots) so both Click v2 pods pair natively to Apple TV with zero controller emulation required.

3. **Garmin Epix Pro Gen 2 (`EPIX PRO -`, `38:F9:F5:3E:78:88`)**
   * Confirmed advertising standard `Heart Rate Service (0x180D)` in scan #1 (when HR Broadcast is enabled). Full GATT dump pending next time HR broadcast is active.

4. **Tacx Alpine (`Alpine 44255`, `DC:9D:7B:E2:CC:5D`)**
   * Full GATT dump captured in `docs/device-scans/gatt_inspect_20261226_125953.json`:
     * **Device Info (`0x180A`):** Manufacturer `GARMIN`, Model `4561`, Serial `3514608863`, HW `0`, FW `7.11`.
     * **BLE Advertisement:** Advertises 16-bit tag `0xFE1F` and Mfg Data `Garmin (0x0087): 11d101dfac7cd1`.
     * **GATT Services:**
       * `fe031000-17d0-470a-8798-4ad3e1c1f35b` (Garmin/Tacx Steering & Control: `fe031001` read, `fe031002/06/07/08` notify, `fe03100f` write/indicate)
       * `fe03a000-17d0-470a-8798-4ad3e1c1f35b` (Garmin/Tacx Accessory Service: `fe03a001` read, `fe03a003` notify, `fe03a00f` write/indicate)
       * `6a4e2800-667b-11e3-949a-0800200c9a66` (Garmin Connect Multi-Link)

### Live Apple TV Test #1 Results (2026-12-26) — SUCCESS!
* **Bridge:** `btbridge-dircon --trainer C9:65:0D:ED:29:DE` running on Windows (`192.168.50.124:36866`).
* **Result:**
  * Apple TV Zwift (`192.168.50.137`) discovered **`Tacx Neo 2T Bridge`** with the Wi-Fi/DirCon icon immediately—**no FTMS (`0x1826`) shim needed!**
  * Zwift ran the full `0xFC82` `RideOn` handshake, subscribed to `0x2A5B` (CSC), `0x2A63` (Power), `00000002` & `00000004` (Zwift Virtual Shifting / Control), and streamed with **zero noticeable lag**.
  * **Both Zwift Click v2 pods** paired directly to Apple TV and **Virtual Shifting worked**.
  * Attempting to also pair **Alpine** via direct BLE triggered Apple TV's **2-device limit exceeded** error—confirming Click v2 consumes both of Apple TV's 2 BLE slots.
* **Implementation Gotcha Fixed:** Wahoo's `_wahoo-fitness-tnp._tcp.local.` service type is 17 bytes (> RFC 6335's 15-byte limit); `zeroconf` requires `strict=False` on `async_register_service` (and unregister + re-register on TXT updates).

### Live Apple TV Test #2 Results (2026-12-26) — Core Goal 100% Proven!
* **Unified Bridge (`Neo 2T + Epix Pro + Alpine` on TCP `36866`):**
  * **Garmin Epix Pro Heart Rate (`0x180D` / `0x2A37`) over DirCon:** ✅ **Confirmed working live!** Zwift discovered `0x180D`, enabled `0x2A37`, and displayed live HR under `Tacx Neo 2T Bridge` (Wi-Fi icon) using **0 Apple TV BLE slots**.
  * **Tacx Neo 2T + Virtual Shifting (`0xFC82`) over DirCon:** ✅ **Confirmed working live with zero lag.**
  * **Zwift Click v2 (both pods):** ✅ **Paired natively to Apple TV's 2 BLE slots** (virtual shifting + steering buttons working).
  * **Tacx Alpine Steering (`fe031000-...`) over DirCon:** ❌ Not selectable in Zwift's *Controls* tile.
    * *Standalone Alpine DirCon (`36867`):* Ignored completely by Zwift (Zwift's DirCon mDNS scanner only connects to devices advertising a trainer service).
    * *Merged onto Neo 2T DirCon (`36866`):* Zwift *did* discover `fe031000`, read `fe031001`, and subscribe to `fe031002`, `fe031008` (live steering angle bytes `004afe`..`0082ff`), and `fe03100f`—yet still did not surface `Tacx Neo 2T Bridge` in the *Controls* tile (nor did adding `347b0001` Sterzo / `a026ee0d` KICKR Bike to mDNS TXT alone).
    * *Note:* Alpine **incline/decline gradient simulation** still works automatically through the Neo 2T—only handlebar steering is omitted (while Click v2 provides button steering + virtual shifting).

### Agreed Production Architecture (Option B — DirCon)
* **Over LAN DirCon (0 Apple TV BLE slots):** Primary Smart Trainer (any FTMS / CPS / Tacx FE-C / Zwift Virtual Shifting `0xFC82` trainer) + Heart Rate Monitor (`0x180D`) + optional accessories.
* **Over Native Apple TV BLE (2 of 2 slots):** Both Zwift Click v2 pods (`0x0A` & `0x0B`).

### Open-Source & Product Design Notes (Think Ahead)
* **Project Name & License:** **WattBridge** (`https://github.com/timothydowney/wattbridge`), **MIT License**.
* **Trainer-Agnostic Naming & Multi-Trainer Households:**
  * Avoid hardcoding trainer model names (e.g., `"Neo 2T"`) so older Wahoo KICKRs, Tacx, Elite, Saris, etc. work naturally.
  * Default mDNS broadcast name: `WattBridge <ShortID>` (using the primary trainer's serial snippet or last 4 MAC hex characters, e.g., `WattBridge 07103` or `WattBridge 70A9`), with a user-editable custom name override in config/UI so multi-trainer pain caves can distinguish devices cleanly.
  * Support multiple independent bridge instances on the same LAN (distinct TCP ports `36866+`, distinct mDNS names/MACs, strict MAC binding).
* **Web UI Pairing & Troubleshooting Vision:**
  * Zwift-inspired tile layout: **Trainer**, **Heart Rate**, **Accessories**, plus a **DirCon Output / Apple TV Client** status panel.
  * Clicking a tile launches a live BLE scan showing device name, MAC, decoded service badges (`FTMS`, `CPS`, `FE-C`, `ZVS`, `HR`), and **RSSI signal strength** (dBm + signal bars) to aid Raspberry Pi placement and RF troubleshooting.
  * Once saved to config, tiles show live confirmation (`Connected` / `Connecting` / `Disconnected`, RSSI, proxied services, live packet/HR/power heartbeat, last error, and quick reconnect/rescan controls).

### Research Backlog (Deferred for Later)
1. **Zwift Controller Masquerading + Alpine Steering Sensor Fusion:**
   * Investigate whether the bridge (on Raspberry Pi BlueZ / ESP32 NimBLE) can act as a BLE peripheral masquerading as a Zwift controller (e.g., unified unencrypted `Zwift SF2` / Zwift Ride, or proxied Click v2) while **combining inputs**:
     * **Virtual shifting & menu buttons** read from the real **Zwift Click v2** pods (`0xFC82`), AND
     * **Physical handlebar steering** read from the **Tacx Alpine** (`fe031008`) — injected into the emulated controller's steering channel!
   * *Why it's compelling:* Would deliver real Alpine handlebar steering + all Click v2 buttons simultaneously inside Zwift while consuming only **1** Apple TV BLE slot (or potentially 0 if a DirCon control path works).
2. **Sterzo / KICKR Bike Virtual Steering Service over DirCon:**
   * Test whether returning `347b0001-...` (Elite Sterzo) or `a026ee0d-...` (Wahoo KICKR Bike) inside the TCP `0x01 Discover Services` response (not just mDNS TXT) surfaces steering in Zwift's *Controls* tile over DirCon.
3. **Zone Lighting Transition Smoothness (Meross & Future Backends):**
   * **Verified Live (2026-12-26):** Meross `MSL320CPR` accepts direct local LAN HTTP POSTs at `http://<ip>/config` (`Appliance.System.All`, `Appliance.Control.Light`, `Appliance.Control.ToggleX`) signed with MD5 using the account's local signing `key` (fetched once via `v1/Auth/signIn`, then 100% local LAN with ARP + `/24` UUID/MAC IP auto-rediscovery).
   * **Observed Behavior:** Heart rate zones feel noticeably smoother than power zones; rapid power fluctuations highlight the strip's hardware transition responsiveness.
   * **Future Pass Ideas:** Configurable power averaging window (e.g., 5s–10s), zone boundary hysteresis (dwell time / ±% deadband before switching zones), and testing additional local lighting backends (e.g., WLED / Hue) that support smooth software crossfades.

### Planned UX & Architecture Notes
* **Lean prototype first:** CLI-only (`btbridge-dircon`) while validating Zwift Apple TV discovery, resistance control, and Virtual Shifting.
* **Web UI (next phase):** `BleHub.status_snapshot()` is already structured as a JSON-ready status model so we can layer a small local web UI on top later (trigger BLE scans, select/save which devices to bridge, and display live connection status + notification counts for easy troubleshooting when running headless on the Raspberry Pi).

---

## 6. Reference Ecosystem Projects

* **`JuergenLeber/SHIFTR`** — Open-source ESP32 BLE-to-DirCon bridge targeting Tacx trainers and Zwift Virtual Shifting.
* **`qdomyos-zwift` (QZ)** — Multi-protocol fitness bridge supporting FTMS, DirCon, and virtual shifting.
* **Makinolo's Zwift Play / Ride Protocol Writeups** & **`ajchellew/zwiftplay`** — Community reverse-engineering of Zwift's `00000001-19ca-4651-86e5-fa29dcdd09d1` service, `0x094A` manufacturer data, and ECDH/AES-CCM vs. unencrypted `Zwift SF2` protocols.
* **`SwiftControl` / `BikeControl`** — Community controller bridge for Zwift Play/Click/Ride.
