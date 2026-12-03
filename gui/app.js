/* Dragonfly Mission Control — Interactive 3D Hexapod + Insecta 0.4.8-dev Console */
(() => {
  "use strict";

  const STORAGE_KEY = "dragonfly_mc_state_v1";
  const BOARD_COLORS = ["#eab308", "#eab308", "#3b82f6", "#3b82f6", "#d97706", "#d97706"];
  const BOARD_LABELS = ["Bd 1-2 · ID 120", "Bd 1-2 · ID 120", "Bd 3-4 · ID 121", "Bd 3-4 · ID 121", "Bd 5-6 · ID 122", "Bd 5-6 · ID 122"];

  let serverState = null;
  let undoStack = [];
  let camYaw = 0.58;
  let camPitch = 0.36;
  let camZoom = 1.0;
  let dragging = false;
  let lastMouse = { x: 0, y: 0 };

  const $ = (id) => document.getElementById(id);

  async function api(path, body = null) {
    const opts = body !== null
      ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }
      : { method: "GET" };
    const res = await fetch(path, opts);
    const data = await res.json();
    if (!res.ok || data.ok === false) {
      console.error("API error:", path, data);
      showToast(data.error || `Request failed (${res.status})`);
    }
    return data;
  }

  function showToast(msg) {
    const hud = $("hudText");
    if (!hud) return;
    const span = document.createElement("span");
    span.style.color = "#ff8a88";
    span.textContent = `! ${msg}`;
    hud.appendChild(span);
    setTimeout(() => span.remove(), 4000);
  }

  // -------------------------------------------------------------------------
  // Seam 1: State Serialization (autosave, undo, export/import)
  // -------------------------------------------------------------------------
  function getUiState() {
    return {
      v: 1,
      pose: serverState ? { ...serverState.pose } : { surge: 0, sway: 0, heave: 0, roll: 0, pitch: 0, yaw: 0 },
      tuning: serverState ? { ...serverState.tuning } : { vel_limit: 50, accel: 50, gain: 50, response: 50, rpm_gain: 0, travel: 50 },
      tactile: serverState ? { ...serverState.tactile } : { rpm: 0, throttle: 0, bumps: [0, 0, 0, 0] },
    };
  }

  function pushUndo() {
    undoStack.push(getUiState());
    if (undoStack.length > 30) undoStack.shift();
  }

  function autosave() {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(getUiState()));
    } catch (_) {}
  }

  async function restoreState(snap) {
    if (!snap || snap.v !== 1) return;
    if (snap.pose) await api("/api/pose", snap.pose);
    if (snap.tuning) await api("/api/tuning", snap.tuning);
    if (snap.tactile) await api("/api/tactile", snap.tactile);
  }

  // -------------------------------------------------------------------------
  // Seam 2: Centralized Action Registry + Keyboard Shortcuts
  // -------------------------------------------------------------------------
  const ACTIONS = [
    { id: "estop", label: "Software E-Stop (Disarm + 5x Stop)", keys: ["Space", "Escape"], globalInInput: true, run: () => {
      if ($("helpModal").classList.contains("open")) {
        $("helpModal").classList.remove("open");
        return;
      }
      api("/api/power", { action: "estop" });
    }},
    { id: "park", label: "Smooth park platform (P2)", keys: ["p"], run: () => api("/api/power", { action: "park" }) },
    { id: "zero", label: "Zero 6-DOF pose & stop waves", keys: ["z"], run: () => zeroPose() },
    { id: "undo", label: "Undo last pose/tuning change", keys: ["Mod+z"], run: () => {
      const prev = undoStack.pop();
      if (prev) restoreState(prev);
    }},
    { id: "help", label: "Toggle keyboard shortcuts", keys: ["?"], run: () => $("helpModal").classList.toggle("open") },
    { id: "tab1", label: "Tab 1: Pose & Waves", keys: ["1"], run: () => switchTab("pose") },
    { id: "tab2", label: "Tab 2: Insecta Tuning", keys: ["2"], run: () => switchTab("tuning") },
    { id: "tab3", label: "Tab 3: Calibrate & Spin", keys: ["3"], run: () => switchTab("calibrate") },
    { id: "tab4", label: "Tab 4: Transport & FlyPT", keys: ["4"], run: () => switchTab("transport") },
    { id: "tab5", label: "Tab 5: Wire & Config", keys: ["5"], run: () => switchTab("console") },
  ];

  function renderShortcutsModal() {
    const list = $("shortcutList");
    list.innerHTML = ACTIONS.map((a) =>
      `<div>${a.label}</div><div>${a.keys.map((k) => `<span class="kbd">${k}</span>`).join(" ")}</div>`
    ).join("");
  }

  window.addEventListener("keydown", (e) => {
    const inInput = ["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName || "");
    const mod = e.metaKey || e.ctrlKey;
    for (const a of ACTIONS) {
      if (inInput && !a.globalInInput) continue;
      for (const k of a.keys) {
        if (k === "Mod+z" && mod && e.key.toLowerCase() === "z") {
          e.preventDefault();
          a.run();
          return;
        }
        if (k === "Space" && e.code === "Space" && !inInput) {
          e.preventDefault();
          a.run();
          return;
        }
        if (k === "Escape" && e.key === "Escape") {
          e.preventDefault();
          a.run();
          return;
        }
        if (!mod && e.key === k) {
          e.preventDefault();
          a.run();
          return;
        }
      }
    }
  });

  // Pause wave generator if user switches away from browser tab
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden" && serverState?.wave?.mode !== "off") {
      api("/api/wave", { mode: "off" });
    }
  });

  // -------------------------------------------------------------------------
  // Build Dynamic Control Grids
  // -------------------------------------------------------------------------
  const POSE_DEFS = [
    { key: "surge", label: "Surge (Fore/Aft)", min: -100, max: 100, unit: "mm" },
    { key: "sway", label: "Sway (Left/Right)", min: -100, max: 100, unit: "mm" },
    { key: "heave", label: "Heave (Up/Down)", min: -120, max: 120, unit: "mm" },
    { key: "roll", label: "Roll", min: -14, max: 14, unit: "deg" },
    { key: "pitch", label: "Pitch", min: -14, max: 14, unit: "deg" },
    { key: "yaw", label: "Yaw", min: -16, max: 16, unit: "deg" },
  ];

  const TUNE_DEFS = [
    { key: "vel_limit", label: "Vel Limit", min: 10, max: 100, unit: "%" },
    { key: "accel", label: "Acceleration", min: 10, max: 100, unit: "%" },
    { key: "gain", label: "Gain (Stiffness)", min: 10, max: 100, unit: "%" },
    { key: "response", label: "Response", min: 10, max: 100, unit: "%" },
    { key: "rpm_gain", label: "RPM Vib Gain", min: 0, max: 100, unit: "%" },
    { key: "travel", label: "Travel Scale", min: 10, max: 100, unit: "%" },
  ];

  function buildControls() {
    // 6-Axis Live Telemetry Cards
    $("axesGrid").innerHTML = Array.from({ length: 6 }, (_, i) => `
      <div class="axis-card">
        <div class="axis-top">
          <span class="axis-name" style="color:${BOARD_COLORS[i]}">Axis ${i + 1}</span>
          <span class="axis-val" id="axU16_${i}">32767</span>
        </div>
        <div class="bar-track"><div class="bar-fill" id="axBar_${i}" style="background:${BOARD_COLORS[i]}"></div></div>
        <div class="axis-meta">
          <span id="axMm_${i}">1025.0 mm</span>
          <span>${BOARD_LABELS[i]}</span>
        </div>
      </div>
    `).join("");

    // 6-DOF Pose Sliders
    $("poseSliders").innerHTML = POSE_DEFS.map((d) => `
      <div class="control-row">
        <div class="control-head">
          <label for="pose_${d.key}">${d.label}</label>
          <span class="readout" id="valPose_${d.key}">0 ${d.unit}</span>
        </div>
        <input type="range" id="pose_${d.key}" min="${d.min}" max="${d.max}" step="0.5" value="0">
      </div>
    `).join("");

    for (const d of POSE_DEFS) {
      const el = $(`pose_${d.key}`);
      el.addEventListener("pointerdown", () => pushUndo());
      el.addEventListener("input", () => {
        const val = parseFloat(el.value);
        $(`valPose_${d.key}`).textContent = `${val.toFixed(1)} ${d.unit}`;
        api("/api/pose", { [d.key]: val });
        autosave();
      });
    }

    // Individual Axis Override Sliders
    $("axisSliders").innerHTML = Array.from({ length: 6 }, (_, i) => `
      <div class="control-row">
        <div class="control-head">
          <label for="rawAx_${i}">Axis ${i + 1} (${BOARD_LABELS[i].split(" ")[1]})</label>
          <span class="readout" id="valRawAx_${i}">32767</span>
        </div>
        <input type="range" id="rawAx_${i}" min="0" max="65535" step="64" value="32767">
      </div>
    `).join("");

    for (let i = 0; i < 6; i++) {
      const el = $(`rawAx_${i}`);
      el.addEventListener("input", () => {
        const vals = Array.from({ length: 6 }, (_, j) => parseInt($(`rawAx_${j}`).value, 10));
        $(`valRawAx_${i}`).textContent = vals[i];
        api("/api/axes", { axes_u16: vals });
      });
    }

    // Tuning Sliders
    $("tuningSliders").innerHTML = TUNE_DEFS.map((d) => `
      <div class="control-row">
        <div class="control-head">
          <label for="tune_${d.key}">${d.label}</label>
          <span class="readout" id="valTune_${d.key}">50%</span>
        </div>
        <input type="range" id="tune_${d.key}" min="${d.min}" max="${d.max}" value="50">
      </div>
    `).join("");

    for (const d of TUNE_DEFS) {
      const el = $(`tune_${d.key}`);
      el.addEventListener("pointerdown", () => pushUndo());
      el.addEventListener("change", () => {
        const val = parseInt(el.value, 10);
        $(`valTune_${d.key}`).textContent = `${val}${d.unit}`;
        api("/api/tuning", { [d.key]: val });
        autosave();
      });
      el.addEventListener("input", () => {
        $(`valTune_${d.key}`).textContent = `${el.value}${d.unit}`;
      });
    }
  }

  function zeroPose() {
    pushUndo();
    api("/api/wave", { mode: "off" });
    api("/api/pose", { surge: 0, sway: 0, heave: 0, roll: 0, pitch: 0, yaw: 0 });
  }

  function switchTab(name) {
    document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === name));
    document.querySelectorAll(".tab-pane").forEach((p) => p.classList.toggle("active", p.id === `tab-${name}`));
  }

  // -------------------------------------------------------------------------
  // 3D Stewart Platform Renderer (Zero-Dependency Canvas Projection)
  // -------------------------------------------------------------------------
  function project3D(pt, w, h) {
    const [x, y, z] = pt;
    const zShift = z - 430; // center vertically around mid-height of rig
    const cy = Math.cos(camYaw), sy = Math.sin(camYaw);
    const cp = Math.cos(camPitch), sp = Math.sin(camPitch);

    const x1 = x * cy - y * sy;
    const y1 = x * sy + y * cy;
    // Positive camPitch orbits camera above the rig looking downward
    const y2 = y1 * cp + zShift * sp;
    const z2 = -y1 * sp + zShift * cp;

    const fov = Math.min(w, h) * 1.48 * camZoom;
    const dist = 3000 + y2;
    const scale = fov / Math.max(500, dist);
    return [w * 0.5 + x1 * scale, h * 0.55 - z2 * scale, dist];
  }

  function drawHexapod(state) {
    const canvas = $("hexCanvas");
    if (!canvas || !state?.ik) return;
    const ctx = canvas.getContext("2d");
    const dpr = window.devicePixelRatio || 1;
    const rect = canvas.getBoundingClientRect();
    if (canvas.width !== Math.round(rect.width * dpr) || canvas.height !== Math.round(rect.height * dpr)) {
      canvas.width = Math.round(rect.width * dpr);
      canvas.height = Math.round(rect.height * dpr);
    }
    ctx.save();
    ctx.scale(dpr, dpr);
    const w = rect.width;
    const h = rect.height;
    ctx.clearRect(0, 0, w, h);

    // Subtle floor grid
    ctx.strokeStyle = "rgba(255,255,255,0.045)";
    ctx.lineWidth = 1;
    for (let g = -900; g <= 900; g += 225) {
      const a = project3D([g, -900, 0], w, h);
      const b = project3D([g, 900, 0], w, h);
      ctx.beginPath(); ctx.moveTo(a[0], a[1]); ctx.lineTo(b[0], b[1]); ctx.stroke();
      const c = project3D([-900, g, 0], w, h);
      const d = project3D([900, g, 0], w, h);
      ctx.beginPath(); ctx.moveTo(c[0], c[1]); ctx.lineTo(d[0], d[1]); ctx.stroke();
    }

    const base = state.ik.base_world;
    const plat = state.ik.plat_world;
    const center = project3D([0, 0, 0], w, h);

    // Draw Y-frame base arms (3 arms from center to paired anchors)
    const armMids = [
      [(base[0][0] + base[1][0]) / 2, (base[0][1] + base[1][1]) / 2, 0],
      [(base[2][0] + base[3][0]) / 2, (base[2][1] + base[3][1]) / 2, 0],
      [(base[4][0] + base[5][0]) / 2, (base[4][1] + base[5][1]) / 2, 0],
    ];
    ctx.strokeStyle = "#2b3240";
    ctx.lineWidth = 10;
    ctx.lineCap = "round";
    for (const m of armMids) {
      const mp = project3D(m, w, h);
      ctx.beginPath(); ctx.moveTo(center[0], center[1]); ctx.lineTo(mp[0], mp[1]); ctx.stroke();
    }

    // Central triangle hub aligned to Base.png arms (+90 deg Front/Power Socket, -30 deg RR, -150 deg RL)
    const hubPts = [
      project3D([0, 175, 18], w, h),
      project3D([152, -88, 18], w, h),
      project3D([-152, -88, 18], w, h),
    ];
    ctx.fillStyle = "#161a22";
    ctx.strokeStyle = state.power_state === "LIFTED" ? "#f59e0b" : "#3a4252";
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(hubPts[0][0], hubPts[0][1]);
    ctx.lineTo(hubPts[1][0], hubPts[1][1]);
    ctx.lineTo(hubPts[2][0], hubPts[2][1]);
    ctx.closePath();
    ctx.fill();
    ctx.stroke();

    // Depth-sort 6 actuators
    const segs = base.map((b, i) => {
      const p = plat[i];
      const bp = project3D(b, w, h);
      const pp = project3D(p, w, h);
      return { i, bp, pp, depth: (bp[2] + pp[2]) * 0.5 };
    }).sort((a, b) => b.depth - a.depth);

    for (const s of segs) {
      // Lower shroud tube (60% of length)
      const mx = s.bp[0] + (s.pp[0] - s.bp[0]) * 0.58;
      const my = s.bp[1] + (s.pp[1] - s.bp[1]) * 0.58;
      ctx.strokeStyle = "#1e232c";
      ctx.lineWidth = 9;
      ctx.lineCap = "round";
      ctx.beginPath(); ctx.moveTo(s.bp[0], s.bp[1]); ctx.lineTo(mx, my); ctx.stroke();

      // Inner chrome ballscrew rod
      ctx.strokeStyle = "#cfd6e4";
      ctx.lineWidth = 3.2;
      ctx.beginPath(); ctx.moveTo(mx, my); ctx.lineTo(s.pp[0], s.pp[1]); ctx.stroke();

      // Board-color collar & red CNC U-joint dots
      ctx.strokeStyle = BOARD_COLORS[s.i];
      ctx.lineWidth = 4;
      ctx.beginPath(); ctx.moveTo(mx - (s.pp[0] - s.bp[0]) * 0.06, my - (s.pp[1] - s.bp[1]) * 0.06); ctx.lineTo(mx, my); ctx.stroke();

      ctx.fillStyle = "#e53935";
      ctx.beginPath(); ctx.arc(s.bp[0], s.bp[1], 4.2, 0, Math.PI * 2); ctx.fill();
      ctx.beginPath(); ctx.arc(s.pp[0], s.pp[1], 4.2, 0, Math.PI * 2); ctx.fill();

      // Axis number tag
      ctx.fillStyle = BOARD_COLORS[s.i];
      ctx.font = "bold 11px ui-monospace, Menlo, monospace";
      ctx.fillText(`A${s.i + 1}`, s.bp[0] + 7, s.bp[1] + 4);
    }

    // Upper platform polygon
    const pProj = plat.map((p) => project3D(p, w, h));
    ctx.fillStyle = state.power_state === "ESTOPPED"
      ? "rgba(229, 57, 53, 0.2)"
      : "rgba(32, 38, 49, 0.78)";
    ctx.strokeStyle = state.power_state === "LIFTED" ? "#e5e7eb" : "#5a6478";
    ctx.lineWidth = 2;
    ctx.beginPath();
    pProj.forEach((pt, idx) => idx === 0 ? ctx.moveTo(pt[0], pt[1]) : ctx.lineTo(pt[0], pt[1]));
    ctx.closePath();
    ctx.fill();
    ctx.stroke();

    // Forward nose indicator (+Y = Forward / Dash / Power Socket arm, per Base.png & Platform.png)
    const noseZ = plat.reduce((acc, p) => acc + p[2], 0) / 6;
    const noseA = project3D([0, 0, noseZ], w, h);
    const noseB = project3D([0, 280, noseZ], w, h);
    ctx.strokeStyle = "#e53935";
    ctx.lineWidth = 2.4;
    ctx.beginPath(); ctx.moveTo(noseA[0], noseA[1]); ctx.lineTo(noseB[0], noseB[1]); ctx.stroke();
    ctx.fillStyle = "#ff8a88";
    ctx.font = "bold 10px ui-monospace, Menlo, monospace";
    ctx.fillText("FWD (+Y)", noseB[0] + 6, noseB[1] + 3);

    ctx.restore();
  }

  function drawSpinDial(spinData) {
    const c = $("spinDial");
    if (!c) return;
    const ctx = c.getContext("2d");
    const w = c.width, h = c.height, cx = w / 2, cy = h / 2, r = 50;
    ctx.clearRect(0, 0, w, h);

    ctx.strokeStyle = "#262c38";
    ctx.lineWidth = 8;
    ctx.beginPath(); ctx.arc(cx, cy, r, 0, Math.PI * 2); ctx.stroke();

    const cpr = spinData?.cpr || 4096;
    const cnt = spinData?.shadow_count || 0;
    const angle = ((cnt % cpr) / cpr) * Math.PI * 2 - Math.PI / 2;

    ctx.strokeStyle = spinData?.status === "live" ? "#10b981" : "#64748b";
    ctx.lineWidth = 4;
    ctx.beginPath();
    ctx.moveTo(cx, cy);
    ctx.lineTo(cx + Math.cos(angle) * (r - 6), cy + Math.sin(angle) * (r - 6));
    ctx.stroke();

    ctx.fillStyle = "#e53935";
    ctx.beginPath(); ctx.arc(cx, cy, 4, 0, Math.PI * 2); ctx.fill();

    ctx.fillStyle = "#9ca3af";
    ctx.font = "10px ui-monospace, Menlo, monospace";
    ctx.textAlign = "center";
    ctx.fillText(spinData?.status === "live" ? "LIVE" : "IDLE", cx, h - 6);
  }

  // -------------------------------------------------------------------------
  // Render Live State from SSE
  // -------------------------------------------------------------------------
  function renderState(s) {
    serverState = s;

    // Top status pills
    const pTr = $("pillTransport");
    pTr.className = "pill pill-btn " + (s.transport === "sim" ? "warn" : "ok");
    $("pillTransportText").textContent = s.transport === "udp"
      ? `OUT: UDP ${s.udp_target_ip}:${s.udp_port} ▾`
      : s.transport === "cdc"
        ? `OUT: USB (${s.cdc_port.split("/").pop()}) ▾`
        : "OUT: SIM (NO RIG) ▾";

    const pArm = $("btnArm");
    if (s.transport === "sim") {
      pArm.className = "pill pill-btn";
      $("btnArmText").textContent = "SAFE (SIM)";
    } else if (s.armed) {
      pArm.className = "pill pill-btn armed";
      $("btnArmText").textContent = "ARMED · LIVE";
    } else {
      pArm.className = "pill pill-btn warn";
      $("btnArmText").textContent = "DISARMED (CLICK TO ARM)";
    }

    const pPow = $("pillPower");
    pPow.className = "pill " + (s.power_state === "LIFTED" ? "ok" : s.power_state === "ESTOPPED" ? "danger" : "warn");
    const powLabel = {
      LIFTED: "RIG: LIFTED (P3)",
      PARKED: "RIG: PARKED (P2)",
      PAUSED: "RIG: PAUSED (P1)",
      ESTOPPED: "RIG: E-STOPPED",
    }[s.power_state] || `RIG: ${s.power_state}`;
    $("pillPowerText").textContent = powLabel;

    // Lock single-axis bench controls on real hardware unless Detached Bench Mode is enabled
    const hwLocked = s.transport !== "sim" && !s.detached_bench_mode;
    $("chkBenchMode").checked = Boolean(s.detached_bench_mode);
    $("axisSliders").classList.toggle("bench-locked", hwLocked);
    for (let i = 0; i < 6; i++) {
      const rEl = $(`rawAx_${i}`);
      if (rEl) rEl.disabled = hwLocked;
    }
    const sweepBtn = document.querySelector('.wave-btn[data-wave="axis_sweep"]');
    if (sweepBtn) sweepBtn.disabled = hwLocked;
    $("btnSendX").disabled = hwLocked;

    // Sync stream, proxy forward, slew limit
    $("chkStream").checked = Boolean(s.streaming);
    $("chkPxForward").checked = Boolean(s.proxy?.forward);
    if (s.max_slew_u16_per_sec && document.activeElement !== $("slewLimit")) {
      const sv = Math.round(s.max_slew_u16_per_sec);
      $("slewLimit").value = sv;
      const mms = Math.round((sv / 65535) * 512.7);
      $("valSlewLimit").textContent = `${sv.toLocaleString()} u16/s (~${mms} mm/s)`;
    }

    // 3D viewport + HUD
    drawHexapod(s);
    $("clampBanner").classList.toggle("active", Boolean(s.ik?.clamped));
    $("hudPose").textContent =
      `Surge ${s.pose.surge.toFixed(0)} · Sway ${s.pose.sway.toFixed(0)} · Heave ${s.pose.heave.toFixed(0)} mm | ` +
      `Roll ${s.pose.roll.toFixed(1)} · Pitch ${s.pose.pitch.toFixed(1)} · Yaw ${s.pose.yaw.toFixed(1)} deg`;

    // 6-Axis telemetry cards
    for (let i = 0; i < 6; i++) {
      const u16 = s.axes_u16[i] ?? 32767;
      const pct = (u16 / 65535) * 100;
      $(`axU16_${i}`).textContent = `${u16} (${pct.toFixed(0)}%)`;
      $(`axBar_${i}`).style.width = `${pct.toFixed(1)}%`;
      $(`axMm_${i}`).textContent = `${(s.ik.lengths_mm[i] ?? 1025).toFixed(1)} mm`;
      const rawEl = $(`rawAx_${i}`);
      if (document.activeElement !== rawEl) {
        rawEl.value = u16;
        $(`valRawAx_${i}`).textContent = u16;
      }
    }

    // Pose sliders (sync if driven by wave/proxy/zero)
    for (const d of POSE_DEFS) {
      const el = $(`pose_${d.key}`);
      if (document.activeElement !== el) {
        el.value = s.pose[d.key];
        $(`valPose_${d.key}`).textContent = `${Number(s.pose[d.key]).toFixed(1)} ${d.unit}`;
      }
    }

    // Wave active buttons
    document.querySelectorAll(".wave-btn").forEach((b) => {
      b.classList.toggle("btn-primary", b.dataset.wave === s.wave.mode);
    });

    // Tuning sliders
    for (const d of TUNE_DEFS) {
      const el = $(`tune_${d.key}`);
      if (document.activeElement !== el) {
        el.value = s.tuning[d.key];
        $(`valTune_${d.key}`).textContent = `${s.tuning[d.key]}${d.unit}`;
      }
    }

    // Spin monitor
    const sp = s.spin?.data || {};
    drawSpinDial(sp);
    $("spCount").textContent = sp.shadow_count !== undefined ? sp.shadow_count : "—";
    $("spRevs").textContent = sp.revs !== undefined ? `${sp.revs} rev` : "—";
    $("spIdx").textContent = sp.index_found !== undefined ? (sp.index_found ? "YES" : "no") : "—";
    $("spErr").textContent = sp.vbus !== undefined ? `${sp.enc_err} / ${sp.vbus}V` : (sp.status || "idle");

    // Calibration log
    if (s.calibration?.log?.length) {
      $("calLog").textContent = s.calibration.log.join("\n");
      $("calLog").scrollTop = $("calLog").scrollHeight;
    }

    // Proxy status
    $("pxStats").textContent = s.proxy.running
      ? `LISTENING :${s.proxy.listen_port} | pkts=${s.proxy.packets} | scale=${Math.round(s.proxy.scale * 100)}% | fwd=${s.proxy.forward ? "LIVE" : "VIEW-ONLY"}\nLast: ${s.proxy.last_frame || "(waiting for FlyPT Mover)"}`
      : "Proxy stopped.";

    // Decoded T1001 config
    const cfg = s.last_parsed?.config_dump;
    const ser = s.last_parsed?.serial;
    if (cfg || ser) {
      const items = [];
      if (ser) items.push(["Serial", ser.serial_hex]);
      if (cfg) {
        items.push(["drive_id", cfg.drive_id]);
        items.push(["Pole Pairs", cfg.pole_pairs]);
        items.push(["CPR", cfg.cpr]);
        items.push(["Pitch", `${cfg.pitch_mm} mm`]);
        items.push(["Stroke", `${cfg.stroke_mm} mm`]);
        items.push(["Peak I", `${cfg.current_peak_a} A`]);
        items.push(["OV Trip", `${cfg.ov_trip_v} V`]);
        items.push(["Startup", `idx=${cfg.startup_idx} cl=${cfg.startup_cl}`]);
      }
      $("decodedCfg").innerHTML = items.map(([k, v]) => `<div class="kv"><div class="k">${k}</div><div class="v">${v}</div></div>`).join("");
    }

    // Wire log
    const wl = $("wireLog");
    const wasBottom = wl.scrollTop + wl.clientHeight >= wl.scrollHeight - 24;
    wl.innerHTML = (s.wire_log || []).map((e) => {
      const t = new Date(e.ts * 1000).toTimeString().slice(0, 8);
      return `<div class="log-line"><span class="log-ts">${t}</span><span class="log-dir ${e.dir}">${e.dir}</span><span>${escapeHtml(e.data)}</span></div>`;
    }).join("");
    if (wasBottom) wl.scrollTop = wl.scrollHeight;
  }

  function escapeHtml(s) {
    return String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  }

  // -------------------------------------------------------------------------
  // Hardware Discovery & Event Wiring
  // -------------------------------------------------------------------------
  async function refreshHardware() {
    const hw = await api("/api/discover");
    const cdcSel = $("trCdcPort");
    cdcSel.innerHTML = `<option value="">Auto-detect /dev/cu.usbmodem*</option>` +
      (hw.cdc_ports || []).map((p) => `<option value="${p}">${p}</option>`).join("");
    const bindSel = $("trUdpBind");
    bindSel.innerHTML = `<option value="0.0.0.0">0.0.0.0 (All interfaces)</option>` +
      (hw.interfaces || []).map((i) => `<option value="${i.ip}">${i.iface} (${i.ip})</option>`).join("");
  }

  function wireEvents() {
    // Tabs
    $("tabBar").addEventListener("click", (e) => {
      const btn = e.target.closest(".tab");
      if (btn) switchTab(btn.dataset.tab);
    });

    // Click transport pill to jump straight to Transport & FlyPT tab
    $("pillTransport").addEventListener("click", () => switchTab("transport"));

    // Master Hardware ARM / DISARM toggle
    $("btnArm").addEventListener("click", () => {
      if (!serverState || serverState.transport === "sim") {
        switchTab("transport");
        showToast("Currently in Simulation mode — switch transport to UDP or USB CDC in Tab 4 to arm hardware.");
        return;
      }
      if (serverState.armed) {
        api("/api/safety", { armed: false });
      } else {
        const ok = window.confirm(
          `ARM REAL HARDWARE OUTPUT (${serverState.transport.toUpperCase()})?\n\n` +
          "This enables motion commands to the Dragonfly rig.\n" +
          "Confirm the area is clear and a physical AC mains cutoff is within reach."
        );
        if (ok) api("/api/safety", { armed: true });
      }
    });

    // Detached Bench Mode unlock toggle
    $("chkBenchMode").addEventListener("change", (e) => {
      const wantOn = e.target.checked;
      if (wantOn && serverState && serverState.transport !== "sim") {
        const ok = window.confirm(
          "Enable Detached Bench Mode on REAL HARDWARE?\n\n" +
          "Single-axis commands can RACK or BEND an assembled hexapod.\n" +
          "Only enable this when testing a mechanically detached actuator."
        );
        if (!ok) {
          e.target.checked = false;
          return;
        }
      }
      api("/api/safety", { detached_bench_mode: wantOn });
    });

    // Slew-rate limiter slider
    $("slewLimit").addEventListener("input", () => {
      const sv = parseInt($("slewLimit").value, 10);
      const mms = Math.round((sv / 65535) * 512.7);
      $("valSlewLimit").textContent = `${sv.toLocaleString()} u16/s (~${mms} mm/s)`;
    });
    $("slewLimit").addEventListener("change", () => {
      api("/api/safety", { max_slew_u16_per_sec: parseInt($("slewLimit").value, 10) });
    });

    // Topbar Power
    $("btnLift").addEventListener("click", () => {
      if (serverState && serverState.transport !== "sim") {
        if (!serverState.armed) {
          showToast("Blocked P3 Lift: Hardware is DISARMED. Click DISARMED pill to arm first.");
          return;
        }
        const ok = window.confirm(
          "Send P3 LIFT to REAL HARDWARE?\n\n" +
          "Confirm:\n" +
          "• All 6 actuators are mechanically attached (including Axis 6!)\n" +
          "• Area around the platform is clear\n" +
          "• Physical AC E-stop / breaker is within reach"
        );
        if (!ok) return;
      }
      api("/api/power", { action: "lift" });
    });
    $("btnPark").addEventListener("click", () => api("/api/power", { action: "park" }));
    $("btnPause").addEventListener("click", () => api("/api/power", { action: "pause" }));
    $("btnResume").addEventListener("click", () => api("/api/power", { action: "resume" }));
    $("btnEstop").addEventListener("click", () => api("/api/power", { action: "estop" }));
    $("btnZeroPose").addEventListener("click", () => zeroPose());
    $("btnResetCam").addEventListener("click", () => { camYaw = 0.58; camPitch = 0.36; camZoom = 1.0; if (serverState) drawHexapod(serverState); });

    // Modal
    $("btnHelp").addEventListener("click", () => $("helpModal").classList.add("open"));
    $("btnCloseHelp").addEventListener("click", () => $("helpModal").classList.remove("open"));
    $("helpModal").addEventListener("click", (e) => { if (e.target === $("helpModal")) $("helpModal").classList.remove("open"); });

    // 3D Orbit drag & wheel
    const canvas = $("hexCanvas");
    canvas.addEventListener("pointerdown", (e) => { dragging = true; lastMouse = { x: e.clientX, y: e.clientY }; canvas.setPointerCapture(e.pointerId); });
    canvas.addEventListener("pointermove", (e) => {
      if (!dragging) return;
      camYaw += (e.clientX - lastMouse.x) * 0.008;
      camPitch = Math.max(-0.2, Math.min(1.35, camPitch + (e.clientY - lastMouse.y) * 0.008));
      lastMouse = { x: e.clientX, y: e.clientY };
      if (serverState) drawHexapod(serverState);
    });
    canvas.addEventListener("pointerup", () => { dragging = false; });
    canvas.addEventListener("wheel", (e) => {
      e.preventDefault();
      camZoom = Math.max(0.25, Math.min(2.6, camZoom - e.deltaY * 0.0012));
      if (serverState) drawHexapod(serverState);
    }, { passive: false });

    // Stream toggle
    $("chkStream").addEventListener("change", (e) => api("/api/pose", { streaming: e.target.checked }));

    // Wave generator
    document.querySelectorAll(".wave-btn").forEach((b) => {
      b.addEventListener("click", async () => {
        const mode = b.dataset.wave;
        if (mode !== "off" && serverState?.power_state !== "LIFTED") {
          if (serverState?.transport === "sim") {
            await api("/api/power", { action: "lift" });
          } else {
            showToast("Rig is not lifted — ARM hardware and click P3 Lift first before starting a wave.");
            return;
          }
        }
        api("/api/wave", {
          mode,
          amplitude: parseInt($("waveAmp").value, 10) / 100,
          freq_hz: parseInt($("waveFreq").value, 10) / 100,
        });
      });
    });
    $("waveAmp").addEventListener("input", () => {
      $("valWaveAmp").textContent = `${$("waveAmp").value}%`;
      if (serverState?.wave?.mode !== "off") api("/api/wave", { mode: serverState.wave.mode, amplitude: parseInt($("waveAmp").value, 10) / 100 });
    });
    $("waveFreq").addEventListener("input", () => {
      const f = (parseInt($("waveFreq").value, 10) / 100).toFixed(2);
      $("valWaveFreq").textContent = `${f} Hz`;
      if (serverState?.wave?.mode !== "off") api("/api/wave", { mode: serverState.wave.mode, freq_hz: parseFloat(f) });
    });

    // Tuning presets
    $("btnTuneSafe").addEventListener("click", () => {
      pushUndo();
      api("/api/tuning", { vel_limit: 40, accel: 40, gain: 50, response: 50, rpm_gain: 0, travel: 40 });
    });
    $("btnTuneFull").addEventListener("click", () => {
      pushUndo();
      api("/api/tuning", { vel_limit: 100, accel: 100, gain: 100, response: 100, rpm_gain: 50, travel: 100 });
    });

    // Tactile
    const pushTac = () => api("/api/tactile", {
      rpm: parseInt($("tacRpm").value, 10),
      throttle: parseInt($("tacThrottle").value, 10) / 100,
      bumps: [0, 1, 2, 3].map((i) => parseInt($(`bump${i}`).value, 10) / 10),
    });
    $("tacRpm").addEventListener("input", () => { $("valTacRpm").textContent = `${$("tacRpm").value} RPM`; });
    $("tacRpm").addEventListener("change", pushTac);
    $("tacThrottle").addEventListener("input", () => { $("valTacThrottle").textContent = `${$("tacThrottle").value}%`; });
    $("tacThrottle").addEventListener("change", pushTac);
    for (let i = 0; i < 4; i++) {
      $(`bump${i}`).addEventListener("input", () => { $(`valBump${i}`).textContent = (parseInt($(`bump${i}`).value, 10) / 10).toFixed(1); });
      $(`bump${i}`).addEventListener("change", pushTac);
    }

    // Direct x move
    $("btnSendX").addEventListener("click", () => api("/api/test_move", {
      motor: parseInt($("xMotor").value, 10),
      pos: parseFloat($("xPos").value),
      speed: parseFloat($("xSpeed").value),
    }));

    // Calibration & Spin monitor
    $("btnSpinStart").addEventListener("click", () => api("/api/calibration/spin", {
      enabled: true, board: $("calBoard").value, axis: $("calAxis").value,
    }));
    $("btnSpinStop").addEventListener("click", () => api("/api/calibration/spin", { enabled: false }));
    $("btnRunCal").addEventListener("click", () => api("/api/calibration/run", {
      board: $("calBoard").value,
      axis: $("calAxis").value,
      enable_startup: $("chkCalStartup").checked,
      confirmed_safe: $("chkCalSafe").checked,
    }));

    // Transport & FlyPT proxy
    $("btnApplyTransport").addEventListener("click", () => api("/api/transport", {
      mode: $("trMode").value,
      udp_target_ip: $("trUdpIp").value.trim(),
      udp_port: 20108,
      udp_bind_ip: $("trUdpBind").value,
      cdc_port: $("trCdcPort").value,
    }));
    $("btnRefreshHw").addEventListener("click", refreshHardware);
    $("pxScale").addEventListener("input", () => { $("valPxScale").textContent = `${$("pxScale").value}%`; });
    $("btnProxyStart").addEventListener("click", () => api("/api/proxy", {
      enabled: true,
      listen_port: parseInt($("pxPort").value, 10),
      forward: $("chkPxForward").checked,
      scale: parseInt($("pxScale").value, 10) / 100,
    }));
    $("btnProxyStop").addEventListener("click", () => api("/api/proxy", { enabled: false }));

    // Export / Import JSON preset
    $("btnExport").addEventListener("click", () => {
      const blob = new Blob([JSON.stringify(getUiState(), null, 2)], { type: "application/json" });
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = "dragonfly-preset.json";
      a.click();
    });
    $("btnImport").addEventListener("click", () => $("fileImport").click());
    $("fileImport").addEventListener("change", async (e) => {
      const f = e.target.files?.[0];
      if (!f) return;
      try {
        await restoreState(JSON.parse(await f.text()));
      } catch (err) {
        showToast("Invalid JSON preset");
      }
    });

    // Wire queries
    document.querySelectorAll("[data-query]").forEach((b) => {
      b.addEventListener("click", () => api("/api/query", { cmd: b.dataset.query }));
    });
    const sendRaw = () => {
      const cmd = $("rawCmd").value.trim();
      if (!cmd) return;
      api("/api/query", { cmd });
      $("rawCmd").value = "";
    };
    $("btnSendRaw").addEventListener("click", sendRaw);
    $("rawCmd").addEventListener("keydown", (e) => { if (e.key === "Enter") sendRaw(); });
  }

  // -------------------------------------------------------------------------
  // SSE Connection
  // -------------------------------------------------------------------------
  function connectSSE() {
    const es = new EventSource("/api/events");
    es.onopen = () => {
      $("pillConn").className = "pill ok";
      $("pillConnText").textContent = "SERVER OK";
    };
    es.onmessage = (ev) => {
      try {
        renderState(JSON.parse(ev.data));
      } catch (_) {}
    };
    es.onerror = () => {
      $("pillConn").className = "pill danger";
      $("pillConnText").textContent = "RECONNECT...";
    };
  }

  buildControls();
  renderShortcutsModal();
  wireEvents();
  refreshHardware();
  connectSSE();
})();
