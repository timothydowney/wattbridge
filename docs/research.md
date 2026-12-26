# Bluetooth / DirCon Bridging Research for Zwift on Apple TV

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

## 5. Open Questions to Resolve in Step 1 (Hardware BLE Scan)

Before implementing the DirCon server, we will run `btbridge.scanner` near the awake devices to record real GATT dumps into `docs/device-scans/` and answer:

1. **Tacx Neo 2T:** What exact GATT services and characteristics does it expose on current firmware? Specifically:
   * Does it advertise `0xFC82`, `00000001-19ca-4651-86e5-fa29dcdd09d1`, or both for Zwift Virtual Shifting?
   * Are `6E40FEC1-...` (Tacx FE-C) and `0x1826` (FTMS) both present?
2. **Zwift Click v2:** Does it advertise as **1** unified BLE device or **2** independent Left/Right BLE devices? What Manufacturer Data (`0x094A`) and Service UUIDs does it advertise?
3. **Garmin Epix Pro Gen 2:** Confirm standard HRS (`0x180D` / `0x2A37`) advertisement name and behavior in HR Broadcast mode.
4. **Tacx Alpine:** When put into pairing mode (hold Auto button until blue LEDs flash), what exact Service & Characteristic UUIDs does it expose for steering? (Determines whether it can also be proxied over DirCon!)

---

## 6. Reference Ecosystem Projects

* **`JuergenLeber/SHIFTR`** — Open-source ESP32 BLE-to-DirCon bridge targeting Tacx trainers and Zwift Virtual Shifting.
* **`qdomyos-zwift` (QZ)** — Multi-protocol fitness bridge supporting FTMS, DirCon, and virtual shifting.
* **Makinolo's Zwift Play / Ride Protocol Writeups** & **`ajchellew/zwiftplay`** — Community reverse-engineering of Zwift's `00000001-19ca-4651-86e5-fa29dcdd09d1` service, `0x094A` manufacturer data, and ECDH/AES-CCM vs. unencrypted `Zwift SF2` protocols.
* **`SwiftControl` / `BikeControl`** — Community controller bridge for Zwift Play/Click/Ride.
