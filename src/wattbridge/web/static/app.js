const $ = (id) => document.getElementById(id);

const state = {
  status: null,
  scanRole: "trainer",
  scanSessionId: 0,
  scanAbort: null,
  scanFound: new Map(),
  scanTotalSeen: 0,
  logs: [],
  ws: null,
};

function esc(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function formatDuration(seconds) {
  if (seconds == null) return "—";
  const s = Math.floor(seconds);
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const rem = s % 60;
  if (h > 0) return `${h}h ${m}m`;
  if (m > 0) return `${m}m ${rem}s`;
  return `${rem}s`;
}

function formatAge(ageSec) {
  if (ageSec == null) return "—";
  if (ageSec < 1) return `${ageSec.toFixed(1)}s ago`;
  if (ageSec < 60) return `${Math.round(ageSec)}s ago`;
  return `${Math.round(ageSec / 60)}m ago`;
}

function renderRssi(rssi, bars, label) {
  const b = Number(bars || 0);
  const text = rssi != null ? `${rssi} dBm` : "n/a";
  return `
    <span class="rssi-widget" title="${esc(label || "")} signal">
      <span class="signal-bars bars-${b}" aria-hidden="true">
        <span></span><span></span><span></span><span></span>
      </span>
      <span>${esc(text)}</span>
    </span>
  `;
}

function renderBattery(level) {
  if (level == null) return "";
  const pct = Math.max(0, Math.min(100, Math.round(Number(level))));
  const cls = pct < 20 ? "bat-low" : pct <= 40 ? "bat-mid" : "bat-high";
  return `
    <span class="battery-widget ${cls}" title="Battery ${pct}%">
      <span class="battery-icon" aria-hidden="true">
        <span class="battery-fill" style="width:${pct}%"></span>
      </span>
      <span>${pct}%</span>
    </span>
  `;
}

function statusBadgeClass(status) {
  if (status === "connected") return "badge-ok";
  if (status === "connecting" || status === "searching") return "badge-warn";
  if (status === "disconnected") return "badge-err";
  return "badge-idle";
}

function shortServiceTag(svc) {
  const u = (svc.short_uuid || "").toUpperCase();
  if (u === "0X1826") return "FTMS";
  if (u === "0X1818") return "Power";
  if (u === "0X1816") return "Cadence";
  if (u === "0X180D") return "Heart Rate";
  if (u === "0XFC82") return "Virtual Shift";
  if (u === "0X180A") return "DevInfo";
  if (u === "0X180F") return "Battery";
  if ((svc.uuid || "").startsWith("6e40fec1")) return "Tacx FE-C";
  if ((svc.uuid || "").startsWith("fe031000")) return "Tacx Steering";
  return u || svc.label;
}

function toast(msg) {
  const el = $("toast");
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => {
    el.hidden = true;
  }, 2600);
}

function findDeviceByRole(status, role) {
  return (status?.hub?.devices || []).find((d) => d.role === role) || null;
}

function renderPipeline(status) {
  const p = status.pipeline;
  const setStep = (id, info) => {
    const el = $(id);
    el.className = `pipe-step level-${info.level}`;
    $(`${id}-sub`).textContent = info.summary;
  };
  setStep("pipe-sensors", p.sensors);
  setStep("pipe-bridge", p.bridge);
  setStep("pipe-zwift", p.zwift);
}

function renderTrainerTile(status) {
  const cfg = status.config.trainer;
  const dev = findDeviceByRole(status, "trainer");
  const tel = status.hub.telemetry || {};
  const tile = $("tile-trainer");
  const badge = $("trainer-status");
  const body = $("trainer-body");

  $("btn-reconnect-trainer").hidden = !cfg;
  $("btn-unpair-trainer").hidden = !cfg;
  $("btn-pair-trainer").textContent = cfg ? "Change Trainer" : "Pair Trainer";

  if (!cfg || !dev) {
    tile.classList.remove("is-connected");
    badge.className = "status-badge badge-idle";
    badge.textContent = "Unpaired";
    body.innerHTML = `<div class="empty-state">No trainer paired yet. Tap <strong>Pair Trainer</strong> to scan for your Neo 2T, KICKR, or FTMS trainer.</div>`;
    return;
  }

  tile.classList.toggle("is-connected", dev.status === "connected");
  badge.className = `status-badge ${statusBadgeClass(dev.status)}`;
  badge.textContent = dev.status.charAt(0).toUpperCase() + dev.status.slice(1);

  const watts = tel.power_watts != null ? tel.power_watts : "—";
  const rpm = tel.cadence_rpm != null ? Math.round(tel.cadence_rpm) : "—";
  const hasZvs = (dev.services || []).some((s) => s.short_uuid === "0xFC82");
  const dataStale = dev.last_data_age_s != null && dev.last_data_age_s > 5;

  const svcPills = (dev.services || [])
    .filter((s) => s.short_uuid !== "0x180A")
    .map((s) => {
      const check = s.subscribed ? " ✓" : "";
      return `<span class="svc-pill ${s.subscribed ? "subscribed" : ""}">${esc(shortServiceTag(s))}${check}</span>`;
    })
    .join("");

  const zvsBadge = tel.virtual_shifting_active
    ? `<span class="svc-pill zvs-live">⚡ Virtual Shifting Active</span>`
    : hasZvs
      ? `<span class="svc-pill">Virtual Shifting Ready</span>`
      : "";

  body.innerHTML = `
    <div class="dev-header-line">
      <div>
        <div class="dev-name">${esc(dev.name || cfg.name || "Smart Trainer")}</div>
        <div class="dev-mac">${esc(dev.address || cfg.address)}</div>
      </div>
      <div class="dev-meta-widgets">
        ${renderBattery(dev.battery_level)}
        ${renderRssi(dev.rssi, dev.signal_bars, dev.signal_label)}
      </div>
    </div>
    <div class="metrics-row">
      <div class="metric-box">
        <div class="metric-val watts">${esc(watts)}</div>
        <div class="metric-unit">Watts</div>
      </div>
      <div class="metric-box">
        <div class="metric-val cadence">${esc(rpm)}</div>
        <div class="metric-unit">RPM</div>
      </div>
    </div>
    <div class="kv-grid">
      <div class="kv-item"><span>Uptime</span><strong>${formatDuration(dev.uptime_s)}</strong></div>
      <div class="kv-item"><span>Last Data</span><strong class="${dataStale ? "stale" : ""}">${formatAge(dev.last_data_age_s)}</strong></div>
      <div class="kv-item"><span>Packet Rate</span><strong>${dev.notifications_per_sec ?? 0} pkt/s</strong></div>
      <div class="kv-item"><span>Reconnects</span><strong>${dev.reconnect_count ?? 0}</strong></div>
    </div>
    <div class="service-pills">${zvsBadge}${svcPills}</div>
    ${dev.last_error ? `<div class="error-banner">${esc(dev.last_error)}</div>` : ""}
  `;
}

function renderHrmTile(status) {
  const cfg = status.config.hrm;
  const dev = findDeviceByRole(status, "hrm");
  const tel = status.hub.telemetry || {};
  const tile = $("tile-hrm");
  const badge = $("hrm-status");
  const body = $("hrm-body");

  $("btn-reconnect-hrm").hidden = !cfg;
  $("btn-unpair-hrm").hidden = !cfg;
  $("btn-pair-hrm").textContent = cfg ? "Change HRM" : "Pair Heart Rate";

  if (!cfg || !dev) {
    tile.classList.remove("is-connected");
    badge.className = "status-badge badge-idle";
    badge.textContent = "Unpaired";
    body.innerHTML = `<div class="empty-state">Optional. Enable HR Broadcast on your watch or wear your chest strap, then tap <strong>Pair Heart Rate</strong>.</div>`;
    return;
  }

  tile.classList.toggle("is-connected", dev.status === "connected");
  badge.className = `status-badge ${statusBadgeClass(dev.status)}`;
  badge.textContent = dev.status.charAt(0).toUpperCase() + dev.status.slice(1);

  const bpm = tel.heart_rate_bpm != null ? tel.heart_rate_bpm : "—";
  const dataStale = dev.last_data_age_s != null && dev.last_data_age_s > 5;
  const svcPills = (dev.services || [])
    .map((s) => `<span class="svc-pill ${s.subscribed ? "subscribed" : ""}">${esc(shortServiceTag(s))}${s.subscribed ? " ✓" : ""}</span>`)
    .join("");

  body.innerHTML = `
    <div class="dev-header-line">
      <div>
        <div class="dev-name">${esc(dev.name || cfg.name || "Heart Rate Monitor")}</div>
        <div class="dev-mac">${esc(dev.address || cfg.address)}</div>
      </div>
      <div class="dev-meta-widgets">
        ${renderBattery(dev.battery_level)}
        ${renderRssi(dev.rssi, dev.signal_bars, dev.signal_label)}
      </div>
    </div>
    <div class="metrics-row">
      <div class="metric-box">
        <div class="metric-val hr">${esc(bpm)}</div>
        <div class="metric-unit">BPM</div>
      </div>
    </div>
    <div class="kv-grid">
      <div class="kv-item"><span>Uptime</span><strong>${formatDuration(dev.uptime_s)}</strong></div>
      <div class="kv-item"><span>Last Data</span><strong class="${dataStale ? "stale" : ""}">${formatAge(dev.last_data_age_s)}</strong></div>
      <div class="kv-item"><span>Packet Rate</span><strong>${dev.notifications_per_sec ?? 0} pkt/s</strong></div>
      <div class="kv-item"><span>Reconnects</span><strong>${dev.reconnect_count ?? 0}</strong></div>
    </div>
    <div class="service-pills">${svcPills}</div>
    ${dev.last_error ? `<div class="error-banner">${esc(dev.last_error)}</div>` : ""}
  `;
}

function renderDirConTile(status) {
  const dc = status.dircon;
  const tile = $("tile-dircon");
  const badge = $("dircon-status");
  const body = $("dircon-body");
  const clients = dc.clients || [];

  tile.classList.toggle("is-connected", clients.length > 0);
  if (!dc.running) {
    badge.className = "status-badge badge-err";
    badge.textContent = "Stopped";
  } else if (clients.length > 0) {
    badge.className = "status-badge badge-ok";
    badge.textContent = "Zwift Connected";
  } else {
    badge.className = "status-badge badge-warn";
    badge.textContent = "Waiting for Zwift";
  }

  let clientHtml = `<div class="empty-state">Open Zwift on Apple TV and pair <strong>${esc(dc.device_name)}</strong> (Wi-Fi icon). Pair your Zwift Click v2 pods directly to Apple TV BLE.</div>`;
  if (clients.length > 0) {
    const c = clients[0];
    const lastWrite = c.last_write_label
      ? `${c.last_write_label.split(" ")[0]} (${formatAge(c.last_write_age_s)})`
      : "—";
    clientHtml = `
      <div class="kv-grid">
        <div class="kv-item"><span>Client IP</span><strong>${esc(c.peer_ip)}</strong></div>
        <div class="kv-item"><span>Session</span><strong>${formatDuration(c.uptime_s)}</strong></div>
        <div class="kv-item"><span>TX Stream</span><strong>${c.tx_packets_per_sec} pkt/s</strong></div>
        <div class="kv-item"><span>Subscribed</span><strong>${c.subscribed_count} chars</strong></div>
        <div class="kv-item"><span>Total TX / RX</span><strong>${c.tx_packets} / ${c.rx_packets}</strong></div>
        <div class="kv-item"><span>Last Write</span><strong>${esc(lastWrite)}</strong></div>
      </div>
    `;
  }

  body.innerHTML = `
    <div class="dev-header-line">
      <div>
        <div class="dev-name">${esc(dc.device_name)}</div>
        <div class="dev-mac">${esc(dc.advertise_ip)}:${esc(dc.port)}</div>
      </div>
      <span class="svc-pill">${esc(status.urls.mdns.replace("http://", ""))}</span>
    </div>
    ${clientHtml}
  `;
}

function renderExtrasTile(status) {
  const extras = status.config.extras || [];
  const devices = (status.hub.devices || []).filter((d) => d.role.startsWith("extra"));
  $("extras-count").textContent = `${extras.length} paired`;
  const body = $("extras-body");

  if (extras.length === 0) {
    body.innerHTML = `<div class="empty-state">No extra accessories paired. Pair Zwift Click v2 directly to Apple TV's 2 free BLE slots.</div>`;
    return;
  }

  body.innerHTML = extras
    .map((cfg) => {
      const dev = devices.find((d) => (d.address || "").toLowerCase() === cfg.address.toLowerCase());
      const st = dev ? dev.status : "disconnected";
      return `
        <div class="extra-row">
          <div>
            <div class="dev-name">${esc(dev?.name || cfg.name || cfg.address)}</div>
            <div class="dev-mac">${esc(cfg.address)} · <span class="${statusBadgeClass(st)}">${esc(st)}</span></div>
          </div>
          <div style="display:flex;align-items:center;gap:8px;">
            ${renderBattery(dev?.battery_level)}
            ${renderRssi(dev?.rssi ?? cfg.last_rssi, dev?.signal_bars ?? 0, dev?.signal_label ?? "")}
            <button class="btn btn-danger-ghost btn-sm" type="button" data-remove-extra="${esc(cfg.address)}">Remove</button>
          </div>
        </div>
      `;
    })
    .join("");

  body.querySelectorAll("[data-remove-extra]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const addr = btn.getAttribute("data-remove-extra");
      await apiFetch(`/api/devices/extra?address=${encodeURIComponent(addr)}`, { method: "DELETE" });
      toast("Removed accessory");
    });
  });
}

function renderDiagnostics(status) {
  $("toggle-debug").checked = Boolean(status.debug);
  const lc = status.lifecycle || {};
  $("btn-stop-server").hidden = !lc.can_stop;
  const txt = status.dircon.mdns_txt || {};
  $("mdns-box").innerHTML = `
    <div><strong>mDNS Service:</strong> ${esc(status.dircon.device_name)}._wahoo-fitness-tnp._tcp.local.</div>
    <div><strong>Phone URLs:</strong> <code>${esc(status.urls.mdns)}</code> · <code>${esc(status.urls.ip)}</code></div>
    <div><strong>mac-address:</strong> ${esc(txt["mac-address"] || "—")} &nbsp;|&nbsp; <strong>serial:</strong> ${esc(txt["serial-number"] || "—")}</div>
    <div><strong>ble-service-uuids:</strong> ${esc(txt["ble-service-uuids"] || "(none yet)")}</div>
  `;
}

function renderLightsTile(status) {
  const l = status.lights;
  if (!l) return;

  const tile = $("tile-lights");
  const badge = $("lights-status");
  const body = $("lights-body");
  const btnProbe = $("btn-probe-lights");
  const btnTest = $("btn-test-lights");
  const btnRevert = $("btn-revert-lights");
  const btnCfg = $("btn-config-lights");

  btnCfg.textContent = l.configured ? "Light Settings" : "Configure Lights";
  btnProbe.hidden = !l.configured;
  btnTest.hidden = !l.configured;
  btnRevert.hidden = !(l.configured && l.has_saved_state);

  if (!l.configured) {
    tile.classList.remove("is-connected");
    badge.className = "status-badge badge-idle";
    badge.textContent = "Unpaired";
    body.innerHTML = `<div class="empty-state">Optional. Enter your Meross strip IP (e.g. <code>192.168.50.117</code>) and fetch your local key once to drive room lighting from live Power or Heart Rate zones.</div>`;
    return;
  }

  tile.classList.toggle("is-connected", Boolean(l.connected));
  if (l.last_error && !l.connected) {
    badge.className = "status-badge badge-err";
    badge.textContent = "Unreachable";
  } else if (l.connected) {
    badge.className = "status-badge badge-ok";
    badge.textContent =
      l.phase === "active" && l.zone_name
        ? `Connected · ${l.zone_name}`
        : l.phase === "idle_ambient"
          ? "Connected · Idle"
          : "Connected";
  } else {
    badge.className = "status-badge badge-warn";
    badge.textContent = "Not Verified";
  }

  const swatchColor = l.color_hex || "var(--surface-2)";
  const swatchGlow = l.color_hex ? `box-shadow: 0 0 12px ${l.color_hex}88;` : "";
  const previewTitle =
    l.phase === "active"
      ? `${l.zone_name || "Active"} · ${l.metric_label || ""}`
      : l.phase === "idle_ambient"
        ? `Idle Ambient · Warm White (${l.idle_brightness}%)`
        : l.phase === "reverted"
          ? l.metric_label || "Reverted to saved state"
          : l.enabled
            ? `Ready — waiting for ${l.mode === "hr" ? "heart rate" : "pedaling"}`
            : "Zone lighting paused";

  const stripTitle = l.strip_model ? `Meross ${l.strip_model.toUpperCase()}` : "Meross Light Strip";
  const addrLine = l.mac_address ? `${l.host} · ${l.mac_address.toUpperCase()}` : l.host;
  const targetMeta = l.mode === "hr" ? `Max HR ${l.max_hr} BPM` : `FTP ${l.ftp} W (${l.power_smoothing_s ?? 5}s avg)`;
  const styleTag = l.color_style === "gradient" ? "Gradient" : "Zones";
  const fadeTag = (l.transition_s ?? 1) > 0 ? `${l.transition_s ?? 1}s fade` : "Instant";
  const autoIpPill =
    l.device_uuid || l.mac_address
      ? `<span class="svc-pill subscribed" title="Will automatically locate strip on LAN if DHCP IP changes">Auto-IP ✓</span>`
      : "";

  body.innerHTML = `
    <div class="dev-header-line">
      <div>
        <div class="dev-name">${esc(stripTitle)}</div>
        <div class="dev-mac">${esc(addrLine)}</div>
      </div>
      <div class="dev-meta-widgets">
        ${autoIpPill}
        <span class="svc-pill ${l.has_key ? "subscribed" : ""}">${l.has_key ? "Local Key ✓" : "No Key"}</span>
      </div>
    </div>
    <div class="lights-controls-bar">
      <label class="toggle">
        <input type="checkbox" id="inline-light-enabled" ${l.enabled ? "checked" : ""} />
        <span>Auto Zone Lights</span>
      </label>
      <div class="segmented" role="group" aria-label="Zone lighting source">
        <button class="seg-btn ${l.mode === "power" ? "active" : ""}" type="button" data-light-mode="power">⚡ Power</button>
        <button class="seg-btn ${l.mode === "hr" ? "active" : ""}" type="button" data-light-mode="hr">❤️ Heart Rate</button>
      </div>
    </div>
    <div class="zone-preview-bar">
      <span class="zone-swatch" style="background:${esc(swatchColor)};${swatchGlow}"></span>
      <div>
        <div class="zone-preview-title">${esc(previewTitle)}</div>
        <div class="zone-preview-sub">${esc(targetMeta)} · ${esc(styleTag)} (${esc(fadeTag)}) · Ride ${l.brightness}% / Idle ${l.idle_brightness}%</div>
      </div>
    </div>
    <div class="kv-grid">
      <div class="kv-item"><span>Saved Pre-Ride</span><strong>${esc(l.saved_state_summary || "Not captured yet")}</strong></div>
      <div class="kv-item"><span>Idle After</span><strong>${l.idle_timeout_s}s</strong></div>
    </div>
    ${l.last_error ? `<div class="error-banner">${esc(l.last_error)}</div>` : ""}
  `;

  const toggleEl = $("inline-light-enabled");
  if (toggleEl) {
    toggleEl.addEventListener("change", async (e) => {
      try {
        await apiFetch("/api/lights", {
          method: "PUT",
          body: JSON.stringify({ enabled: e.target.checked }),
        });
        toast(e.target.checked ? "Zone lighting enabled" : "Zone lighting paused");
      } catch (err) {
        toast(`Error: ${err.message}`);
      }
    });
  }

  body.querySelectorAll("[data-light-mode]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const mode = btn.getAttribute("data-light-mode");
      if (mode === l.mode) return;
      try {
        await apiFetch("/api/lights", {
          method: "PUT",
          body: JSON.stringify({ mode }),
        });
        toast(mode === "hr" ? "Switched lights to Heart Rate zones" : "Switched lights to Power zones");
      } catch (err) {
        toast(`Error: ${err.message}`);
      }
    });
  });
}

function renderAll(status) {
  state.status = status;
  $("broadcast-pill").textContent = `${status.dircon.device_name} · ${status.dircon.advertise_ip}:${status.dircon.port}`;
  renderPipeline(status);
  renderTrainerTile(status);
  renderHrmTile(status);
  renderDirConTile(status);
  renderExtrasTile(status);
  renderLightsTile(status);
  renderDiagnostics(status);
}

function appendLogs(entries) {
  if (!entries || entries.length === 0) return;
  const seen = new Set(state.logs.map((e) => e.seq));
  for (const e of entries) {
    if (!seen.has(e.seq)) state.logs.push(e);
  }
  if (state.logs.length > 200) {
    state.logs = state.logs.slice(-200);
  }
  const box = $("log-box");
  const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 24;
  box.innerHTML = state.logs
    .map((e) => {
      const t = (e.ts || "").slice(11, 19);
      return `<div class="log-line lvl-${esc(e.level)}">${esc(t)} [${esc(e.level)}] ${esc(e.message)}</div>`;
    })
    .join("");
  if (atBottom) box.scrollTop = box.scrollHeight;
}

async function apiFetch(url, options = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  const text = await res.text();
  let data = {};
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      if (!res.ok) {
        throw new Error(`Server error (${res.status}): ${text.slice(0, 120)}`);
      }
      throw new Error(`Invalid server response (${res.status})`);
    }
  }
  if (!res.ok) {
    throw new Error(data.error || `Request failed (${res.status})`);
  }
  if (data.hub && data.dircon) {
    renderAll(data);
  }
  return data;
}

// BLE Scan Modal (continuous scanning while open)
function closeScanModal() {
  state.scanSessionId += 1;
  if (state.scanAbort) {
    state.scanAbort.abort();
    state.scanAbort = null;
  }
  $("scan-status").hidden = true;
  $("scan-modal").hidden = true;
}

async function openScanModal(role) {
  state.scanRole = role;
  const titles = {
    trainer: "Pair Smart Trainer",
    hrm: "Pair Heart Rate Monitor",
    extra: "Add BLE Accessory",
  };
  $("scan-modal-title").textContent = titles[role] || "Scan BLE Devices";
  $("scan-show-all").checked = false;
  $("scan-modal").hidden = false;
  startContinuousScan();
}

function renderScanList() {
  const role = state.scanRole;
  const now = Date.now();
  // Drop entries not seen for >25s so sleeping devices eventually clear out.
  for (const [k, item] of state.scanFound.entries()) {
    if (now - item._seenAt > 25000) {
      state.scanFound.delete(k);
    }
  }

  const devs = Array.from(state.scanFound.values()).sort((a, b) => {
    if (a.role_match !== b.role_match) return a.role_match ? -1 : 1;
    const ra = a.rssi ?? -999;
    const rb = b.rssi ?? -999;
    if (ra !== rb) return rb - ra;
    return (a.name || "").localeCompare(b.name || "");
  });

  if (devs.length === 0) {
    const roleHint =
      role === "hrm"
        ? "Enable HR Broadcast on your watch or put on your chest strap."
        : role === "trainer"
          ? "Make sure your smart trainer is powered on or spin the cranks."
          : "Wake up your BLE accessory or put it into pairing mode.";
    $("scan-list").innerHTML = `<div class="empty-state">Listening for matching devices… ${roleHint} (${state.scanTotalSeen} other BLE devices seen; enable <strong>Show all BLE devices</strong> if needed.)</div>`;
    return;
  }

  $("scan-list").innerHTML = devs
    .map((d) => {
      const labels = (d.service_labels || [])
        .map((l) => `<span class="svc-pill">${esc(l)}</span>`)
        .join("");
      const pairedTag = d.already_paired ? `<span class="svc-pill subscribed">Currently Paired</span>` : "";
      return `
        <button class="scan-item" type="button" data-addr="${esc(d.address)}" data-name="${esc(d.name || "")}" data-rssi="${esc(d.rssi ?? "")}">
          <div class="scan-item-top">
            <div>
              <div class="dev-name">${esc(d.name || "<unnamed>")}</div>
              <div class="dev-mac">${esc(d.address)}</div>
            </div>
            ${renderRssi(d.rssi, d.signal_bars, d.signal_label)}
          </div>
          <div class="service-pills">${pairedTag}${labels}</div>
        </button>
      `;
    })
    .join("");

  $("scan-list").querySelectorAll(".scan-item").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const address = btn.getAttribute("data-addr");
      const name = btn.getAttribute("data-name");
      const rssiRaw = btn.getAttribute("data-rssi");
      const last_rssi = rssiRaw !== "" ? Number(rssiRaw) : null;
      closeScanModal();
      try {
        await apiFetch(`/api/devices/${encodeURIComponent(role)}`, {
          method: "PUT",
          body: JSON.stringify({ address, name, last_rssi }),
        });
        toast(`Paired ${name || address}`);
      } catch (err) {
        toast(`Error: ${err.message}`);
      }
    });
  });
}

async function startContinuousScan() {
  state.scanSessionId += 1;
  const sessionId = state.scanSessionId;
  if (state.scanAbort) {
    state.scanAbort.abort();
  }
  state.scanFound = new Map();
  state.scanTotalSeen = 0;

  const role = state.scanRole;
  const includeAll = $("scan-show-all").checked;
  const roleLabel = role === "hrm" ? "heart rate monitors" : role === "trainer" ? "smart trainers" : "BLE devices";

  $("scan-status").hidden = false;
  $("scan-status-text").textContent = `Scanning continuously for ${roleLabel}… wake up your device or press pairing buttons.`;
  renderScanList();

  let sweep = 0;
  while (state.scanSessionId === sessionId && !$("scan-modal").hidden) {
    sweep += 1;
    const ctrl = new AbortController();
    state.scanAbort = ctrl;
    try {
      const res = await fetch("/api/scan", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ role, timeout: 4.0, include_all: includeAll }),
        signal: ctrl.signal,
      });
      if (state.scanSessionId !== sessionId) break;
      const data = await res.json();
      if (!res.ok) {
        throw new Error(data.error || `Scan failed (${res.status})`);
      }
      state.scanTotalSeen = data.total_seen || 0;
      const now = Date.now();
      for (const dev of data.devices || []) {
        state.scanFound.set(dev.address.toLowerCase(), { ...dev, _seenAt: now });
      }
      $("scan-status-text").textContent = `Scanning continuously for ${roleLabel} (sweep #${sweep}, ${state.scanFound.size} found)…`;
      renderScanList();
    } catch (err) {
      if (err.name === "AbortError" || state.scanSessionId !== sessionId) break;
      $("scan-status-text").textContent = `Scan retry after error: ${err.message}`;
    }
    if (state.scanSessionId !== sessionId) break;
    await new Promise((r) => setTimeout(r, 400));
  }
}

function openLightsModal() {
  const l = state.status?.lights || {};
  $("light-enabled").checked = Boolean(l.enabled);
  $("light-host").value = l.host || "";
  $("light-key").value = "";
  $("light-key-badge").hidden = !l.has_key;
  $("light-key").placeholder = l.has_key
    ? "Key saved (leave blank to keep)"
    : "Paste key or fetch once below";
  $("light-key-hint").textContent = l.has_key
    ? "Local signing key is saved in wattbridge.json. Leave blank unless replacing it."
    : "Stored locally in wattbridge.json; never sent to the cloud during rides.";
  $("light-mode").value = l.mode || "power";
  $("light-color-style").value = l.color_style || "zones";
  $("light-ftp").value = l.ftp || 220;
  $("light-max-hr").value = l.max_hr || 185;
  $("light-transition").value = l.transition_s ?? 1.0;
  $("light-power-smoothing").value = l.power_smoothing_s ?? 5.0;
  $("light-brightness").value = l.brightness || 80;
  $("light-idle-brightness").value = l.idle_brightness || 20;
  $("light-idle-timeout").value = l.idle_timeout_s || 120;
  $("meross-password").value = "";
  $("meross-mfa").value = "";
  $("btn-fetch-meross-key").textContent = l.has_key ? "Re-fetch Local Key" : "Fetch Local Key";
  const statusEl = $("light-fetch-status");
  if (l.has_key && l.connected) {
    statusEl.className = "ok-banner";
    statusEl.textContent = `✓ Key saved & connected to ${(l.strip_model || "Meross strip").toUpperCase()} (${l.host})`;
    statusEl.hidden = false;
  } else {
    statusEl.hidden = true;
  }
  $("meross-fetch-drawer").open = !l.has_key;
  $("lights-modal").hidden = false;
}

// Settings Modal
function openSettingsModal() {
  const cfg = state.status?.config || {};
  const g = state.status?.gpio_leds || {};
  const pins = g.pins || {};
  $("set-device-name").value = cfg.device_name || "";
  $("set-serial").value = cfg.serial_number || "";
  $("set-mdns-host").value = cfg.mdns_host || "wattbridge";
  $("set-dircon-port").value = cfg.dircon_port || 36866;
  $("set-all-services").checked = Boolean(cfg.include_all_services);
  $("gpio-enabled").checked = Boolean(g.enabled);
  $("gpio-server-pin").value = pins.server ?? 17;
  $("gpio-trainer-pin").value = pins.trainer ?? 27;
  $("gpio-hrm-pin").value = pins.hrm ?? 22;
  $("gpio-zwift-pin").value = pins.zwift ?? 23;
  const gBanner = $("gpio-status-banner");
  if (g.enabled && g.available) {
    gBanner.className = "ok-banner";
    gBanner.textContent = "✓ GPIO hardware active on this Raspberry Pi";
    gBanner.hidden = false;
  } else if (g.enabled && g.last_error) {
    gBanner.className = "warn-banner";
    gBanner.textContent = g.last_error;
    gBanner.hidden = false;
  } else {
    gBanner.hidden = true;
  }
  $("settings-modal").hidden = false;
}

// WebSocket with auto-reconnect
function connectWs() {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(`${proto}//${location.host}/ws`);
  state.ws = ws;

  ws.addEventListener("open", () => {
    $("ws-pill").classList.add("online");
    $("ws-label").textContent = "Live";
  });

  ws.addEventListener("message", (ev) => {
    try {
      const msg = JSON.parse(ev.data);
      if (msg.type === "status") renderAll(msg.data);
      else if (msg.type === "logs") appendLogs(msg.data);
    } catch {
      // Ignore malformed frames
    }
  });

  ws.addEventListener("close", () => {
    $("ws-pill").classList.remove("online");
    $("ws-label").textContent = "Reconnecting";
    setTimeout(connectWs, 2000);
  });
}

// Event Listeners
document.querySelectorAll("[data-scan-role]").forEach((btn) => {
  btn.addEventListener("click", () => openScanModal(btn.getAttribute("data-scan-role")));
});

$("btn-close-scan").addEventListener("click", closeScanModal);
$("btn-rescan").addEventListener("click", startContinuousScan);
$("scan-show-all").addEventListener("change", startContinuousScan);

$("btn-reconnect-trainer").addEventListener("click", async () => {
  await apiFetch("/api/devices/trainer/reconnect", { method: "POST" });
  toast("Reconnecting trainer…");
});
$("btn-unpair-trainer").addEventListener("click", async () => {
  await apiFetch("/api/devices/trainer", { method: "DELETE" });
  toast("Unpaired trainer");
});
$("btn-reconnect-hrm").addEventListener("click", async () => {
  await apiFetch("/api/devices/hrm/reconnect", { method: "POST" });
  toast("Reconnecting heart rate monitor…");
});
$("btn-unpair-hrm").addEventListener("click", async () => {
  await apiFetch("/api/devices/hrm", { method: "DELETE" });
  toast("Unpaired heart rate monitor");
});

$("btn-refresh-mdns").addEventListener("click", async () => {
  await apiFetch("/api/dircon/refresh", { method: "POST" });
  toast("Re-announced mDNS on LAN");
});

$("btn-copy-url").addEventListener("click", async () => {
  const url = state.status?.urls?.mdns || location.href;
  try {
    await navigator.clipboard.writeText(url);
    toast(`Copied ${url}`);
  } catch {
    toast(url);
  }
});

$("btn-settings").addEventListener("click", openSettingsModal);
$("btn-close-settings").addEventListener("click", () => ($("settings-modal").hidden = true));
$("btn-cancel-settings").addEventListener("click", () => ($("settings-modal").hidden = true));

$("btn-config-lights").addEventListener("click", openLightsModal);
$("btn-close-lights").addEventListener("click", () => ($("lights-modal").hidden = true));
$("btn-cancel-lights").addEventListener("click", () => ($("lights-modal").hidden = true));

$("btn-fetch-meross-key").addEventListener("click", async () => {
  const btn = $("btn-fetch-meross-key");
  const statusEl = $("light-fetch-status");
  const email = $("meross-email").value.trim();
  const password = $("meross-password").value;
  const mfa_code = $("meross-mfa").value.trim();
  const host = $("light-host").value.trim();
  if (!email || !password) {
    statusEl.className = "error-banner";
    statusEl.textContent = "Enter your Meross email and password first.";
    statusEl.hidden = false;
    return;
  }
  btn.disabled = true;
  btn.textContent = "Connecting to Meross…";
  statusEl.hidden = true;
  try {
    const res = await apiFetch("/api/lights/fetch-key", {
      method: "POST",
      body: JSON.stringify({ email, password, mfa_code, host }),
    });
    $("meross-password").value = "";
    $("meross-mfa").value = "";
    $("light-key-badge").hidden = false;
    $("light-key").placeholder = "Key saved (leave blank to keep)";
    $("light-key-hint").textContent = "Local signing key is saved in wattbridge.json. Leave blank unless replacing it.";
    if (res.status) renderAll(res.status);
    if (res.connected && res.strip_summary) {
      statusEl.className = "ok-banner";
      statusEl.textContent = `✓ Key saved & connected to ${res.strip_summary}`;
      toast(`Connected to ${res.strip_summary}`);
    } else if (res.probe_error) {
      statusEl.className = "warn-banner";
      statusEl.textContent = `✓ Key saved, but could not reach strip: ${res.probe_error}`;
      toast("Key saved — check strip IP address");
    } else {
      statusEl.className = "ok-banner";
      statusEl.textContent = "✓ Local key saved! Enter your strip IP above and click Save Lights.";
      toast("Meross local key saved!");
    }
    statusEl.hidden = false;
    btn.textContent = "✓ Key Saved";
  } catch (err) {
    statusEl.className = "error-banner";
    statusEl.textContent = `Fetch failed: ${err.message}`;
    statusEl.hidden = false;
    btn.textContent = "Fetch Local Key";
    toast(`Fetch failed: ${err.message}`);
  } finally {
    btn.disabled = false;
  }
});

$("btn-probe-lights").addEventListener("click", async () => {
  const btn = $("btn-probe-lights");
  btn.disabled = true;
  btn.textContent = "Checking…";
  try {
    const res = await apiFetch("/api/lights/probe", { method: "POST" });
    if (res.status) renderAll(res.status);
    const l = res.status?.lights;
    toast(l?.host ? `Connected to strip at ${l.host}` : "Strip connected");
  } catch (err) {
    toast(`Strip unreachable: ${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "Reconnect";
  }
});

$("lights-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const payload = {
    enabled: $("light-enabled").checked,
    host: $("light-host").value.trim(),
    mode: $("light-mode").value,
    color_style: $("light-color-style").value,
    ftp: Number($("light-ftp").value) || 220,
    max_hr: Number($("light-max-hr").value) || 185,
    transition_s: Number($("light-transition").value),
    power_smoothing_s: Number($("light-power-smoothing").value) || 5.0,
    brightness: Number($("light-brightness").value) || 80,
    idle_brightness: Number($("light-idle-brightness").value) || 20,
    idle_timeout_s: Number($("light-idle-timeout").value) || 120,
  };
  const keyVal = $("light-key").value.trim();
  if (keyVal) payload.key = keyVal;
  try {
    await apiFetch("/api/lights", {
      method: "PUT",
      body: JSON.stringify(payload),
    });
    $("lights-modal").hidden = true;
    toast("Zone lighting settings saved");
  } catch (err) {
    toast(`Error: ${err.message}`);
  }
});

$("btn-test-lights").addEventListener("click", async () => {
  const btn = $("btn-test-lights");
  btn.disabled = true;
  btn.textContent = "Testing…";
  try {
    await apiFetch("/api/lights/test", { method: "POST" });
    toast("Strip test complete (restored previous state)");
  } catch (err) {
    toast(`Test failed: ${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "Test Strip";
  }
});

$("btn-revert-lights").addEventListener("click", async () => {
  try {
    await apiFetch("/api/lights/revert", { method: "POST" });
    toast("Reverted light strip to pre-ride state");
  } catch (err) {
    toast(`Revert failed: ${err.message}`);
  }
});
$("settings-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await apiFetch("/api/settings", {
      method: "PUT",
      body: JSON.stringify({
        device_name: $("set-device-name").value,
        serial_number: $("set-serial").value,
        mdns_host: $("set-mdns-host").value,
        dircon_port: Number($("set-dircon-port").value) || 36866,
        include_all_services: $("set-all-services").checked,
      }),
    });
    await apiFetch("/api/gpio", {
      method: "PUT",
      body: JSON.stringify({
        enabled: $("gpio-enabled").checked,
        server_pin: Number($("gpio-server-pin").value) || 17,
        trainer_pin: Number($("gpio-trainer-pin").value) || 27,
        hrm_pin: Number($("gpio-hrm-pin").value) || 22,
        zwift_pin: Number($("gpio-zwift-pin").value) || 23,
      }),
    });
    $("settings-modal").hidden = true;
    toast("Settings saved & applied");
  } catch (err) {
    toast(`Error: ${err.message}`);
  }
});

$("btn-gpio-test").addEventListener("click", async () => {
  const btn = $("btn-gpio-test");
  btn.disabled = true;
  btn.textContent = "Blinking…";
  try {
    // Save current GPIO settings first so Blink Test reflects what's in the form.
    await apiFetch("/api/gpio", {
      method: "PUT",
      body: JSON.stringify({
        enabled: $("gpio-enabled").checked,
        server_pin: Number($("gpio-server-pin").value) || 17,
        trainer_pin: Number($("gpio-trainer-pin").value) || 27,
        hrm_pin: Number($("gpio-hrm-pin").value) || 22,
        zwift_pin: Number($("gpio-zwift-pin").value) || 23,
      }),
    });
    await apiFetch("/api/gpio/test", { method: "POST" });
    toast("GPIO blink test complete!");
  } catch (err) {
    toast(`Blink test failed: ${err.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "Run Blink Test";
  }
});

$("toggle-debug").addEventListener("change", async (e) => {
  await apiFetch("/api/debug", {
    method: "POST",
    body: JSON.stringify({ enabled: e.target.checked }),
  });
  toast(e.target.checked ? "Debug logging ON" : "Debug logging OFF");
});

$("btn-copy-diag").addEventListener("click", async () => {
  try {
    const diag = await apiFetch("/api/diagnostics");
    await navigator.clipboard.writeText(JSON.stringify(diag, null, 2));
    toast("Copied diagnostics JSON");
  } catch (err) {
    toast(`Copy failed: ${err.message}`);
  }
});

$("btn-restart-server").addEventListener("click", async () => {
  if (!window.confirm("Restart WattBridge? Sensors and Zwift will briefly disconnect and reconnect.")) {
    return;
  }
  const btn = $("btn-restart-server");
  btn.disabled = true;
  try {
    await apiFetch("/api/server/restart", { method: "POST" });
    toast("Restarting WattBridge… UI will reconnect automatically");
  } catch (err) {
    toast(`Restart failed: ${err.message}`);
  } finally {
    setTimeout(() => {
      btn.disabled = false;
    }, 3000);
  }
});

$("btn-stop-server").addEventListener("click", async () => {
  if (!window.confirm("Stop WattBridge server? You will need to start it again from the terminal.")) {
    return;
  }
  try {
    await apiFetch("/api/server/stop", { method: "POST" });
    toast("Stopping WattBridge server…");
  } catch (err) {
    toast(`Stop failed: ${err.message}`);
  }
});

// Close modals on backdrop tap
$("scan-modal").addEventListener("click", (e) => {
  if (e.target === $("scan-modal")) closeScanModal();
});
$("settings-modal").addEventListener("click", (e) => {
  if (e.target === $("settings-modal")) $("settings-modal").hidden = true;
});
$("lights-modal").addEventListener("click", (e) => {
  if (e.target === $("lights-modal")) $("lights-modal").hidden = true;
});

// Boot
apiFetch("/api/status").catch(() => {});
connectWs();
