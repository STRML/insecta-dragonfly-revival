/* Dragonfly Mission Control — Round-3 Hardened 3D Hexapod + Insecta 0.4.8-dev Console */
(() => {
  "use strict";

  const LAYOUT_KEY = "dragonfly_layout_v1";
  const CSRF_TOKEN = document.querySelector('meta[name="df-token"]')?.content || "";
  const BOARD_COLORS = ["#eab308", "#eab308", "#3b82f6", "#3b82f6", "#d97706", "#d97706"];
  const BOARD_LABELS = ["Bd 1-2 · ID 120", "Bd 1-2 · ID 120", "Bd 3-4 · ID 121", "Bd 3-4 · ID 121", "Bd 5-6 · ID 122", "Bd 5-6 · ID 122"];

  let serverState = null;
  let undoStack = [];
  let camYaw = 0.58;
  let camPitch = 0.36;
  let camZoom = 1.0;
  let dragging = false;
  let lastMouse = { x: 0, y: 0 };
  let sessionExpired = false;
  let draggingInputEl = null;

  // Track last-seen server values for Tab 4 inputs so 80ms SSE ticks NEVER clobber user edits
  const lastSrv = {
    transport: null,
    udp_target_ip: null,
    udp_bind_ip: null,
    cdc_port: null,
    px_port: null,
    px_scale: null,
    px_forward: null,
  };

  const $ = (id) => document.getElementById(id);

  // -------------------------------------------------------------------------
  // Non-Blocking Async Confirmation Modal (keeps heartbeats & Space E-Stop alive!)
  // -------------------------------------------------------------------------
  let pendingConfirmResolve = null;

  function closeConfirmModal(answer) {
    $("confirmModal").classList.remove("open");
    if (pendingConfirmResolve) {
      const fn = pendingConfirmResolve;
      pendingConfirmResolve = null;
      fn(Boolean(answer));
    }
  }

  function confirmModal(title, message, okLabel = "Confirm") {
    if (pendingConfirmResolve) closeConfirmModal(false);
    $("confirmTitle").textContent = title;
    $("confirmBody").textContent = message;
    $("btnConfirmOk").textContent = okLabel;
    $("confirmModal").classList.add("open");
    // Always focus Cancel by default — never the dangerous Confirm button!
    $("btnConfirmCancel").focus();
    return new Promise((resolve) => {
      pendingConfirmResolve = resolve;
    });
  }

  function showEstopAlarm(msg) {
    $("estopFailMsg").textContent = msg || "Cannot reach backend or hardware transport. HIT THE PHYSICAL AC MAINS CUTOFF IMMEDIATELY!";
    $("estopFailBanner").classList.add("active");
  }

  async function api(path, body = null) {
    const opts = body !== null
      ? {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Dragonfly-Token": CSRF_TOKEN },
          body: JSON.stringify(body),
        }
      : { method: "GET" };
    try {
      const res = await fetch(path, opts);
      const data = await res.json();
      if (res.status === 403 && String(data.error || "").toLowerCase().includes("token")) {
        markSessionExpired();
      }
      if (!res.ok || data.ok === false) {
        console.error("API error:", path, data);
        if (path === "/api/power" && (body?.action === "estop" || (body?.action === "park" && isLiveHardware()))) {
          showEstopAlarm(data.error || `${body.action.toUpperCase()} failed with HTTP ${res.status} — HIT PHYSICAL AC CUTOFF!`);
        } else {
          showToast(data.error || `Request failed (${res.status})`);
        }
      }
      return data;
    } catch (err) {
      console.error("Network error:", path, err);
      if (path === "/api/power" && (body?.action === "estop" || (body?.action === "park" && isLiveHardware()))) {
        showEstopAlarm(`${body.action.toUpperCase()} network error (${err.message || err}) — HIT PHYSICAL AC CUTOFF IMMEDIATELY!`);
      } else {
        showToast("Backend unreachable — check server.py");
      }
      return { ok: false, error: String(err) };
    }
  }

  // Coalesced POST sender for sliders (merges partial pose updates + .cancel() for E-Stop/Zero)
  function makeCoalescedPoster(path, mergeFields = false) {
    let inFlight = false;
    let pending = null;
    async function flush() {
      if (inFlight || pending === null) return;
      inFlight = true;
      const payload = pending;
      pending = null;
      await api(path, payload);
      inFlight = false;
      if (pending !== null) flush();
    }
    const fn = (payload) => {
      pending = (mergeFields && pending) ? { ...pending, ...payload } : { ...payload };
      flush();
    };
    fn.cancel = () => { pending = null; };
    return fn;
  }
  const postPoseCoalesced = makeCoalescedPoster("/api/pose", true);
  const postAxesCoalesced = makeCoalescedPoster("/api/axes", false);

  function isInputBusy(el) {
    if (!el) return false;
    if (el.tagName === "INPUT" && el.type === "range") return el === draggingInputEl;
    return el === draggingInputEl || el === document.activeElement;
  }

  function markSessionExpired() {
    sessionExpired = true;
    $("pillConn").className = "pill danger";
    $("pillConnText").textContent = "RELOAD PAGE";
    showToast("Server restarted (session token expired) — refresh browser (Cmd+Shift+R). E-STOP still works!");
  }

  function fireEstop() {
    postPoseCoalesced.cancel();
    postAxesCoalesced.cancel();
    closeConfirmModal(false);
    $("helpModal").classList.remove("open");
    document.activeElement?.blur?.();
    return api("/api/power", { action: "estop" });
  }

  function showToast(msg) {
    const hud = $("hudText");
    if (!hud) return;
    const span = document.createElement("span");
    span.style.color = "#ff8a88";
    span.textContent = `! ${msg}`;
    hud.appendChild(span);
    setTimeout(() => span.remove(), 4500);
  }

  function isLiveHardware() {
    return Boolean(serverState && serverState.transport !== "sim");
  }

  // -------------------------------------------------------------------------
  // Background-Safe Web Worker Heartbeat (500ms -> avoids browser tab throttling!)
  // -------------------------------------------------------------------------
  function startHeartbeatWorker() {
    const ping = async () => {
      try {
        const res = await fetch("/api/heartbeat", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Dragonfly-Token": CSRF_TOKEN },
          body: "{}",
        });
        if (res.status === 403 && !sessionExpired) markSessionExpired();
      } catch (_) {}
    };
    try {
      const blob = new Blob(["setInterval(() => postMessage(1), 500);"], { type: "application/javascript" });
      const w = new Worker(URL.createObjectURL(blob));
      w.onmessage = ping;
    } catch (_) {
      setInterval(ping, 500);
    }
  }

  // -------------------------------------------------------------------------
  // State Serialization (Undo + Export / Import)
  // -------------------------------------------------------------------------
  function getUiState() {
    return {
      v: 1,
      pose: serverState ? { ...serverState.pose } : { surge: 0, sway: 0, heave: 0, roll: 0, pitch: 0, yaw: 0 },
      tuning: serverState ? { ...serverState.tuning } : { vel_limit: 100, accel: 40, gain: 50, response: 50, rpm_gain: 0, travel: 100 },
      tactile: serverState ? { ...serverState.tactile } : { rpm: 0, throttle: 0, bumps: [0, 0, 0, 0] },
    };
  }

  function pushUndo() {
    undoStack.push(getUiState());
    if (undoStack.length > 30) undoStack.shift();
  }

  async function restoreState(snap, label = "preset") {
    if (!snap || snap.v !== 1) return;
    if (isLiveHardware() && serverState?.armed) {
      const ok = await confirmModal(
        `Apply ${label} to ARMED Hardware?`,
        `This updates pose and tuning (${snap.tuning ? `vel=${snap.tuning.vel_limit}%, travel=${snap.tuning.travel}%` : "unchanged"}) on the live rig.`,
        "Apply"
      );
      if (!ok) return;
    }
    if (snap.tuning) {
      const r1 = await api("/api/tuning", snap.tuning);
      if (r1.ok === false) return;
    }
    if (snap.tactile) {
      const r2 = await api("/api/tactile", snap.tactile);
      if (r2.ok === false) return;
    }
    if (snap.pose) await api("/api/pose", snap.pose);
    document.activeElement?.blur?.();
  }

  // -------------------------------------------------------------------------
  // Centralized Action Registry + Bulletproof Capture-Phase E-Stop Keys
  // -------------------------------------------------------------------------
  function isTextEntryElement(el) {
    if (!el) return false;
    if (el.tagName === "TEXTAREA") return true;
    if (el.tagName === "INPUT") {
      const t = (el.type || "text").toLowerCase();
      return ["text", "search", "url", "email", "password"].includes(t);
    }
    return false;
  }

  const ACTIONS = [
    { id: "estop", label: "Software E-Stop (Disarm + 5x Stop)", keys: ["Space", "Escape"], run: () => fireEstop() },
    { id: "park", label: "Smooth park platform (P2)", keys: ["p"], run: () => api("/api/power", { action: "park" }) },
    { id: "zero", label: "Zero 6-DOF pose & stop waves", keys: ["z"], run: () => zeroPose(true) },
    { id: "undo", label: "Undo last pose/tuning change", keys: ["Mod+z"], run: () => {
      const prev = undoStack.pop();
      if (prev) restoreState(prev, "Undo snapshot");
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

  // Capture phase so Space/Esc ALWAYS beat focused sliders, checkboxes, selects, modals, or buttons!
  window.addEventListener("keydown", (e) => {
    const inText = isTextEntryElement(document.activeElement);
    const mod = e.metaKey || e.ctrlKey;

    if (e.code === "Space" && !inText) {
      e.preventDefault();
      e.stopPropagation();
      if (!e.repeat) fireEstop();
      return;
    }

    if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      if (e.repeat) return;
      const hazardActive = (isLiveHardware() && serverState?.armed) || Boolean(serverState?.calibration?.running);
      if ($("confirmModal").classList.contains("open")) {
        closeConfirmModal(false);
        if (hazardActive) fireEstop();
        return;
      }
      if ($("helpModal").classList.contains("open") && !hazardActive) {
        $("helpModal").classList.remove("open");
        return;
      }
      fireEstop();
      return;
    }

    if (inText || $("confirmModal").classList.contains("open")) return;
    if (document.activeElement?.tagName === "INPUT" && document.activeElement.type === "number") return;

    for (const a of ACTIONS) {
      if (a.id === "estop") continue;
      for (const k of a.keys) {
        if (k === "Mod+z" && mod && e.key.toLowerCase() === "z") {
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
  }, true);

  window.addEventListener("keyup", (e) => {
    if (e.code === "Space" && !isTextEntryElement(document.activeElement)) {
      e.preventDefault();
      e.stopPropagation();
    }
  }, true);

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden" && serverState?.wave?.mode !== "off") {
      api("/api/wave", { mode: "off" });
    }
  });

  // -------------------------------------------------------------------------
  // Build Dynamic Control Grids (With Firmware Tooltips & Inline Help)
  // -------------------------------------------------------------------------
  const POSE_DEFS = [
    { key: "surge", label: "Surge (Fore/Aft)", min: -100, max: 100, unit: "mm", help: "+Y forward toward power-socket arm" },
    { key: "sway", label: "Sway (Left/Right)", min: -100, max: 100, unit: "mm", help: "+X right lateral shift" },
    { key: "heave", label: "Heave (Up/Down)", min: -120, max: 120, unit: "mm", help: "+Z vertical lift across all 6 legs" },
    { key: "roll", label: "Roll", min: -14, max: 14, unit: "deg", help: "+Roll dips right wing, lifts left wing" },
    { key: "pitch", label: "Pitch", min: -14, max: 14, unit: "deg", help: "+Pitch lifts front nose (+Y), lowers rear tail" },
    { key: "yaw", label: "Yaw", min: -16, max: 16, unit: "deg", help: "+Yaw twists platform CCW from above" },
  ];

  const TUNE_DEFS = [
    {
      key: "vel_limit",
      label: "Vel Limit (vdiv bug!)",
      min: 10,
      max: 100,
      def: 100,
      unit: "%",
      help: "KEEP AT 100%! Insecta 0x0802068a divides by val — <100% runs FASTER (CDC pinned to 100%)",
      tip: "FIRMWARE BUG (0x0802068a vdiv.f32): vel_limit = (turns/60) / (val*0.01) * cpr! 100% = 204,800 counts/s (750 mm/s, slowest nominal); 40% = 512,000 (2.5x faster!); 10% = 2,048,000 (10x!). Keep at 100% and limit speed with Acceleration + Tab 4 Slew Limiter.",
      fmt: (v) => v === 100 ? "100% (nominal)" : `${v}% (⚠ ${(100 / Math.max(1, v)).toFixed(1)}x FASTER!)`,
    },
    {
      key: "accel",
      label: "Acceleration",
      min: 10,
      max: 100,
      def: 40,
      unit: "%",
      help: "Direction-reversal ramp rate; lower = softer U-joint loads",
      tip: "Controls trajectory acceleration limit inside ODrive. Lower values (30-50%) round off sharp reversals and protect the 15 mm ballscrews and U-joints.",
      fmt: (v) => `${v}%`,
    },
    {
      key: "gain",
      label: "Gain (Stiffness)",
      min: 10,
      max: 100,
      def: 50,
      unit: "%",
      help: "Position tracking stiffness; >80% can hum or oscillate",
      tip: "ODrive position-loop pos_gain. Higher = tighter tracking to target; too high on an unloaded or lightly loaded rig causes audible buzzing or oscillation.",
      fmt: (v) => `${v}%`,
    },
    {
      key: "response",
      label: "Response",
      min: 10,
      max: 100,
      def: 50,
      unit: "%",
      help: "Torque / velocity-loop authority; keep ≤50% on first runs",
      tip: "Scales ODrive velocity-loop vgain / current responsiveness. Lower values keep accidental contacts softer while preserving smooth tracking.",
      fmt: (v) => `${v}%`,
    },
    {
      key: "rpm_gain",
      label: "RPM Vib Gain",
      min: 0,
      max: 100,
      def: 0,
      unit: "%",
      help: "Engine vibration amplitude (val × 0.05); 0% = off",
      tip: "Firmware 0x0802060c: rpm_gain = val * 0.05 (2.5 at 50%). Amplifies T 48 engine RPM vibration. Keep at 0% during geometry and motion testing.",
      fmt: (v) => `${v}%`,
    },
    {
      key: "travel",
      label: "Travel Scale",
      min: 20,
      max: 100,
      def: 100,
      unit: "%",
      help: "Firmware range 20–100% (100% matches boot P3 height; PARKED only on HW)",
      tip: "Firmware 0x080206bc clamps travel to [20, 100]%. Keep at 100% on UDP so boot P3 lift (70,000 counts) matches the first A-frame with zero vertical drop. Locked while lifted/descending.",
      fmt: (v) => `${v}% (~${Math.round(v * 5.13)} mm)`,
    },
  ];

  function buildControls() {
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

    $("poseSliders").innerHTML = POSE_DEFS.map((d) => `
      <div class="control-row">
        <div class="control-head">
          <label for="pose_${d.key}">${d.label} <span class="tip-badge" title="${d.help}">?</span></label>
          <span class="readout" id="valPose_${d.key}">0.0 ${d.unit}</span>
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
        // Send ONLY the edited axis so stale DOM values on other sliders can never trigger surprise motion!
        postPoseCoalesced({ [d.key]: val });
      });
    }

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
        const base = serverState?.target_axes_u16 || serverState?.axes_u16 || [32767, 32767, 32767, 32767, 32767, 32767];
        const vals = base.slice(0, 6);
        vals[i] = parseInt(el.value, 10);
        $(`valRawAx_${i}`).textContent = vals[i];
        postAxesCoalesced({ axes_u16: vals });
      });
    }

    $("tuningSliders").innerHTML = TUNE_DEFS.map((d) => `
      <div class="control-row">
        <div class="control-head">
          <label for="tune_${d.key}">${d.label} <span class="tip-badge" title="${d.tip}">?</span></label>
          <span class="readout" id="valTune_${d.key}">${d.fmt(d.def)}</span>
        </div>
        <input type="range" id="tune_${d.key}" min="${d.min}" max="${d.max}" value="${d.def}">
        <div class="control-help">${d.help}</div>
      </div>
    `).join("");

    for (const d of TUNE_DEFS) {
      const el = $(`tune_${d.key}`);
      el.addEventListener("pointerdown", () => pushUndo());
      el.addEventListener("change", () => {
        const val = parseInt(el.value, 10);
        $(`valTune_${d.key}`).textContent = d.fmt(val);
        api("/api/tuning", { [d.key]: val });
      });
      el.addEventListener("input", () => {
        $(`valTune_${d.key}`).textContent = d.fmt(parseInt(el.value, 10));
      });
    }
  }

  async function zeroPose(fromHotkey = false) {
    if (fromHotkey && isLiveHardware() && serverState?.armed && serverState?.power_state === "LIFTED") {
      const ok = await confirmModal("Zero 6-DOF Pose?", "Return the ARMED & LIFTED rig to center (0, 0, 0)?", "Zero Pose");
      if (!ok) return;
    }
    postPoseCoalesced.cancel();
    postAxesCoalesced.cancel();
    document.activeElement?.blur?.();
    pushUndo();
    await api("/api/wave", { mode: "off" });
    await api("/api/pose", { surge: 0, sway: 0, heave: 0, roll: 0, pitch: 0, yaw: 0 });
  }

  function switchTab(name) {
    document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === name));
    document.querySelectorAll(".tab-pane").forEach((p) => p.classList.toggle("active", p.id === `tab-${name}`));
  }

  // -------------------------------------------------------------------------
  // Resizable 3D Viewport (Vertical Height + Horizontal Split)
  // -------------------------------------------------------------------------
  function applyLayoutVars(vpHeight, leftPct) {
    const root = document.documentElement;
    if (vpHeight) root.style.setProperty("--vp-height", `${Math.max(240, Math.min(780, Math.round(vpHeight)))}px`);
    if (leftPct) {
      const lp = Math.max(30, Math.min(74, leftPct));
      root.style.setProperty("--left-fr", `${lp}fr`);
      root.style.setProperty("--right-fr", `${100 - lp}fr`);
    }
    if (serverState) drawHexapod(serverState);
  }

  function saveLayout(vpHeight, leftPct) {
    try {
      const cur = JSON.parse(localStorage.getItem(LAYOUT_KEY) || "{}");
      if (vpHeight !== undefined) cur.vpHeight = vpHeight;
      if (leftPct !== undefined) cur.leftPct = leftPct;
      localStorage.setItem(LAYOUT_KEY, JSON.stringify(cur));
    } catch (_) {}
  }

  function initResizers() {
    try {
      const saved = JSON.parse(localStorage.getItem(LAYOUT_KEY) || "{}");
      applyLayoutVars(saved.vpHeight, saved.leftPct);
    } catch (_) {}

    const vHandle = $("vResizeHandle");
    let vDrag = false, vStartY = 0, vStartH = 410;
    vHandle.addEventListener("pointerdown", (e) => {
      vDrag = true;
      vStartY = e.clientY;
      vStartH = $("viewportWrap").getBoundingClientRect().height;
      vHandle.classList.add("dragging");
      vHandle.setPointerCapture(e.pointerId);
    });
    vHandle.addEventListener("pointermove", (e) => {
      if (!vDrag) return;
      const nextH = Math.max(240, Math.min(780, vStartH + (e.clientY - vStartY)));
      applyLayoutVars(nextH, undefined);
      saveLayout(nextH, undefined);
    });
    vHandle.addEventListener("pointerup", () => { vDrag = false; vHandle.classList.remove("dragging"); });
    vHandle.addEventListener("dblclick", () => { applyLayoutVars(410, undefined); saveLayout(410, undefined); });

    const hHandle = $("hSplitHandle");
    let hDrag = false;
    hHandle.addEventListener("pointerdown", (e) => {
      hDrag = true;
      hHandle.classList.add("dragging");
      hHandle.setPointerCapture(e.pointerId);
    });
    hHandle.addEventListener("pointermove", (e) => {
      if (!hDrag) return;
      const rect = $("mainLayout").getBoundingClientRect();
      const pct = ((e.clientX - rect.left) / Math.max(400, rect.width)) * 100;
      const clamped = Math.max(30, Math.min(74, pct));
      applyLayoutVars(undefined, clamped);
      saveLayout(undefined, clamped);
    });
    hHandle.addEventListener("pointerup", () => { hDrag = false; hHandle.classList.remove("dragging"); });
    hHandle.addEventListener("dblclick", () => { applyLayoutVars(undefined, 52); saveLayout(undefined, 52); });

    if (window.ResizeObserver) {
      new ResizeObserver(() => {
        if (serverState) drawHexapod(serverState);
      }).observe($("viewportWrap"));
    }
  }

  // -------------------------------------------------------------------------
  // 3D Stewart Platform Renderer
  // -------------------------------------------------------------------------
  function project3D(pt, w, h) {
    const [x, y, z] = pt;
    const zShift = z - 430;
    const cy = Math.cos(camYaw), sy = Math.sin(camYaw);
    const cp = Math.cos(camPitch), sp = Math.sin(camPitch);

    const x1 = x * cy - y * sy;
    const y1 = x * sy + y * cy;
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
    if (rect.width < 10 || rect.height < 10) return;
    if (canvas.width !== Math.round(rect.width * dpr) || canvas.height !== Math.round(rect.height * dpr)) {
      canvas.width = Math.round(rect.width * dpr);
      canvas.height = Math.round(rect.height * dpr);
    }
    ctx.save();
    ctx.scale(dpr, dpr);
    const w = rect.width;
    const h = rect.height;
    ctx.clearRect(0, 0, w, h);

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

    const segs = base.map((b, i) => {
      const p = plat[i];
      const bp = project3D(b, w, h);
      const pp = project3D(p, w, h);
      return { i, bp, pp, depth: (bp[2] + pp[2]) * 0.5 };
    }).sort((a, b) => b.depth - a.depth);

    for (const s of segs) {
      const mx = s.bp[0] + (s.pp[0] - s.bp[0]) * 0.58;
      const my = s.bp[1] + (s.pp[1] - s.bp[1]) * 0.58;
      ctx.strokeStyle = "#1e232c";
      ctx.lineWidth = 9;
      ctx.lineCap = "round";
      ctx.beginPath(); ctx.moveTo(s.bp[0], s.bp[1]); ctx.lineTo(mx, my); ctx.stroke();

      ctx.strokeStyle = "#cfd6e4";
      ctx.lineWidth = 3.2;
      ctx.beginPath(); ctx.moveTo(mx, my); ctx.lineTo(s.pp[0], s.pp[1]); ctx.stroke();

      ctx.strokeStyle = BOARD_COLORS[s.i];
      ctx.lineWidth = 4;
      ctx.beginPath(); ctx.moveTo(mx - (s.pp[0] - s.bp[0]) * 0.06, my - (s.pp[1] - s.bp[1]) * 0.06); ctx.lineTo(mx, my); ctx.stroke();

      ctx.fillStyle = "#e53935";
      ctx.beginPath(); ctx.arc(s.bp[0], s.bp[1], 4.2, 0, Math.PI * 2); ctx.fill();
      ctx.beginPath(); ctx.arc(s.pp[0], s.pp[1], 4.2, 0, Math.PI * 2); ctx.fill();

      ctx.fillStyle = BOARD_COLORS[s.i];
      ctx.font = "bold 11px ui-monospace, Menlo, monospace";
      ctx.fillText(`A${s.i + 1}`, s.bp[0] + 7, s.bp[1] + 4);
    }

    const pProj = plat.map((p) => project3D(p, w, h));
    ctx.fillStyle = state.power_state === "ESTOPPED"
      ? "rgba(229, 57, 53, 0.22)"
      : "rgba(32, 38, 49, 0.78)";
    ctx.strokeStyle = state.power_state === "LIFTED" ? "#e5e7eb" : "#5a6478";
    ctx.lineWidth = 2;
    ctx.beginPath();
    pProj.forEach((pt, idx) => idx === 0 ? ctx.moveTo(pt[0], pt[1]) : ctx.lineTo(pt[0], pt[1]));
    ctx.closePath();
    ctx.fill();
    ctx.stroke();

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
  // Render Live State from SSE (Diff-Synced Tab 4 Inputs -> Zero Clobbering!)
  // -------------------------------------------------------------------------
  function renderState(s) {
    serverState = s;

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
    const powLabel = s.power_state === "LIFTING"
      ? `RIG: LIFTING (${s.lift_remaining_s.toFixed(1)}s)`
      : s.power_state === "PARKING"
        ? `RIG: PARKING (${(s.park_remaining_s || 0).toFixed(1)}s)`
        : ({
            LIFTED: "RIG: LIFTED (P3)",
            PARKED: "RIG: PARKED (P2)",
            PAUSED: "RIG: FROZEN",
            ESTOPPED: "RIG: E-STOPPED",
          }[s.power_state] || `RIG: ${s.power_state}`);
    $("pillPowerText").textContent = powLabel;

    $("btnResume").disabled = s.power_state !== "PAUSED";
    $("btnPause").disabled = s.power_state !== "LIFTED";
    // Forbid re-lifting on real hardware unless fully PARKED or ESTOPPED (prevents 0x08010364 upward-runaway sign bug!)
    $("btnLift").disabled = s.transport !== "sim" && ["LIFTING", "LIFTED", "PAUSED", "PARKING"].includes(s.power_state);

    // Lock Travel Scale & 100% Full while elevated or descending on real hardware
    const travelLocked = s.transport !== "sim" && ["LIFTING", "LIFTED", "PAUSED", "PARKING"].includes(s.power_state);
    const travelEl = $("tune_travel");
    if (travelEl) travelEl.disabled = travelLocked;
    $("btnTuneFull").disabled = travelLocked;

    const allWarns = [...(s.warnings || []), ...(s.last_parsed?.config_dump?.warnings || [])];
    if (sessionExpired) allWarns.unshift("Session token expired after server restart — reload page (Cmd+Shift+R). Local E-STOP still works!");
    const wb = $("warningsBar");
    wb.classList.toggle("active", allWarns.length > 0);
    if (allWarns.length) wb.textContent = "⚠ " + allWarns.join("  |  ");

    const hwLocked = s.transport !== "sim" && !s.detached_bench_mode;
    $("chkBenchMode").checked = Boolean(s.detached_bench_mode);
    $("axisSliders").classList.toggle("bench-locked", hwLocked);
    for (let i = 0; i < 6; i++) {
      const rEl = $(`rawAx_${i}`);
      if (rEl) rEl.disabled = hwLocked;
    }
    const sweepBtn = document.querySelector('.wave-btn[data-wave="axis_sweep"]');
    if (sweepBtn) sweepBtn.disabled = hwLocked;
    $("btnSendX").disabled = hwLocked || s.transport === "udp";

    $("chkStream").checked = Boolean(s.streaming);

    // Sync Tab 4 form controls ONLY when server's own value changes (never overwrite dirty user edits!)
    if (lastSrv.transport !== s.transport) {
      $("trMode").value = s.transport;
      lastSrv.transport = s.transport;
    }
    if (lastSrv.udp_target_ip !== s.udp_target_ip) {
      $("trUdpIp").value = s.udp_target_ip;
      lastSrv.udp_target_ip = s.udp_target_ip;
    }
    if (lastSrv.udp_bind_ip !== s.udp_bind_ip) {
      if (s.transport === "sim" && s.udp_bind_ip === "0.0.0.0" && $("trUdpBind").value && $("trUdpBind").value !== "0.0.0.0") {
        lastSrv.udp_bind_ip = s.udp_bind_ip;
      } else {
        $("trUdpBind").value = s.udp_bind_ip;
        if ($("trUdpBind").value === s.udp_bind_ip) lastSrv.udp_bind_ip = s.udp_bind_ip;
      }
    }
    if (lastSrv.cdc_port !== s.cdc_port) {
      $("trCdcPort").value = s.cdc_port;
      if ($("trCdcPort").value === s.cdc_port) lastSrv.cdc_port = s.cdc_port;
    }
    if (lastSrv.px_port !== s.proxy.listen_port) {
      $("pxPort").value = s.proxy.listen_port;
      lastSrv.px_port = s.proxy.listen_port;
    }
    const ps = Math.round(s.proxy.scale * 100);
    if (lastSrv.px_scale !== ps) {
      $("pxScale").value = ps;
      $("valPxScale").textContent = `${ps}%`;
      lastSrv.px_scale = ps;
    }
    if (lastSrv.px_forward !== Boolean(s.proxy.forward)) {
      $("chkPxForward").checked = Boolean(s.proxy.forward);
      lastSrv.px_forward = Boolean(s.proxy.forward);
    }

    if (!isInputBusy($("waveAmp"))) {
      const wa = Math.round(s.wave.amplitude * 100);
      $("waveAmp").value = wa;
      $("valWaveAmp").textContent = `${wa}%`;
    }
    if (!isInputBusy($("waveFreq"))) {
      const wf = Math.round(s.wave.freq_hz * 100);
      $("waveFreq").value = wf;
      $("valWaveFreq").textContent = `${(wf / 100).toFixed(2)} Hz`;
    }
    if (!isInputBusy($("tacRpm"))) {
      $("tacRpm").value = s.tactile.rpm;
      $("valTacRpm").textContent = `${s.tactile.rpm} RPM`;
    }
    if (!isInputBusy($("tacThrottle"))) {
      const tt = Math.round(s.tactile.throttle * 100);
      $("tacThrottle").value = tt;
      $("valTacThrottle").textContent = `${tt}%`;
    }
    for (let i = 0; i < 4; i++) {
      const bel = $(`bump${i}`);
      if (bel && !isInputBusy(bel)) {
        bel.value = Math.round(s.tactile.bumps[i] * 10);
        $(`valBump${i}`).textContent = Number(s.tactile.bumps[i]).toFixed(1);
      }
    }
    if (s.max_slew_u16_per_sec && !isInputBusy($("slewLimit"))) {
      const sv = Math.round(s.max_slew_u16_per_sec);
      $("slewLimit").value = sv;
      const mms = Math.round((sv / 65535) * 512.7);
      $("valSlewLimit").textContent = `${sv.toLocaleString()} u16/s (~${mms} mm/s)`;
    }

    drawHexapod(s);
    $("clampBanner").classList.toggle("active", Boolean(s.ik?.clamped));
    $("hudPose").textContent =
      `Surge ${s.pose.surge.toFixed(0)} · Sway ${s.pose.sway.toFixed(0)} · Heave ${s.pose.heave.toFixed(0)} mm | ` +
      `Roll ${s.pose.roll.toFixed(1)} · Pitch ${s.pose.pitch.toFixed(1)} · Yaw ${s.pose.yaw.toFixed(1)} deg`;

    for (let i = 0; i < 6; i++) {
      const u16 = s.axes_u16[i] ?? 32767;
      const pct = (u16 / 65535) * 100;
      $(`axU16_${i}`).textContent = `${u16} (${pct.toFixed(0)}%)`;
      $(`axBar_${i}`).style.width = `${pct.toFixed(1)}%`;
      $(`axMm_${i}`).textContent = `${(s.ik.lengths_mm[i] ?? 1025).toFixed(1)} mm`;
      const rawEl = $(`rawAx_${i}`);
      if (!isInputBusy(rawEl)) {
        rawEl.value = u16;
        $(`valRawAx_${i}`).textContent = u16;
      }
    }

    for (const d of POSE_DEFS) {
      const el = $(`pose_${d.key}`);
      if (!isInputBusy(el)) {
        el.value = s.pose[d.key];
        $(`valPose_${d.key}`).textContent = `${Number(s.pose[d.key]).toFixed(1)} ${d.unit}`;
      }
    }

    document.querySelectorAll(".wave-btn").forEach((b) => {
      b.classList.toggle("btn-primary", b.dataset.wave === s.wave.mode);
    });

    for (const d of TUNE_DEFS) {
      const el = $(`tune_${d.key}`);
      if (!isInputBusy(el)) {
        el.value = s.tuning[d.key];
        $(`valTune_${d.key}`).textContent = d.fmt(s.tuning[d.key]);
      }
    }

    const sp = s.spin?.data || {};
    drawSpinDial(sp);
    $("spCount").textContent = sp.shadow_count !== undefined ? sp.shadow_count : "—";
    $("spRevs").textContent = sp.revs !== undefined ? `${sp.revs} rev` : "—";
    $("spIdx").textContent = sp.index_found !== undefined ? (sp.index_found ? "YES" : "no") : "—";
    $("spErr").textContent = sp.vbus !== undefined ? `${sp.enc_err} / ${sp.vbus}V` : (sp.status || "idle");

    if (s.calibration?.log?.length) {
      $("calLog").textContent = s.calibration.log.join("\n");
      $("calLog").scrollTop = $("calLog").scrollHeight;
    }

    $("pxStats").textContent = s.proxy.running
      ? `LISTENING :${s.proxy.listen_port} | pkts=${s.proxy.packets} | scale=${Math.round(s.proxy.scale * 100)}% | fwd=${s.proxy.forward ? "LIVE" : "VIEW-ONLY"}\nLast: ${s.proxy.last_frame || "(waiting for FlyPT Mover)"}`
      : "Proxy stopped.";

    const cfg = s.last_parsed?.config_dump;
    const ser = s.last_parsed?.serial;
    const sts = s.last_parsed?.status;
    if (cfg || ser || sts) {
      const items = [];
      if (ser) items.push(["Serial", ser.serial_hex]);
      if (cfg) {
        items.push(["drive_id", cfg.drive_id]);
        items.push(["Pole Pairs", cfg.pole_pairs]);
        items.push(["CPR", cfg.cpr]);
        items.push(["Pitch", `${cfg.pitch_mm} mm`]);
        items.push(["Stroke", `${cfg.stroke_mm} mm`]);
        items.push(["Peak I", `${cfg.current_peak_a} A (×${cfg.current_lim_tolerance})`]);
        items.push(["OV Trip", `${cfg.ov_trip_v} V`]);
        items.push(["Pre-Cal", `enc=${cfg.encoder_pre_calibrated} mot=${cfg.motor_pre_calibrated}`]);
      }
      if (sts && sts.vbus_v !== undefined) {
        items.push(["Vbus", `${sts.vbus_v} V`]);
        items.push(["Iq / Ibus", `${sts.iq_a} / ${sts.ibus_total_a} A`]);
        items.push(["Inv Temp", `${sts.inv_temp_c} °C`]);
        items.push(["Pos / Vel", `${sts.pos_est} / ${sts.vel_est}`]);
      }
      $("decodedCfg").innerHTML = items.map(([k, v]) => `<div class="kv"><div class="k">${k}</div><div class="v">${escapeHtml(v)}</div></div>`).join("");
    }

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
    const prevCdc = cdcSel.value || serverState?.cdc_port || "";
    cdcSel.innerHTML = `<option value="">Auto-detect /dev/cu.usbmodem*</option>` +
      (hw.cdc_ports || []).map((p) => `<option value="${escapeHtml(p)}">${escapeHtml(p)}</option>`).join("");
    if (prevCdc) cdcSel.value = prevCdc;

    const bindSel = $("trUdpBind");
    const srvBind = serverState?.udp_bind_ip;
    let prevBind = (bindSel.value && bindSel.value !== "0.0.0.0") ? bindSel.value : (srvBind || "0.0.0.0");
    const ifaces = hw.interfaces || [];
    bindSel.innerHTML = `<option value="0.0.0.0">0.0.0.0 (All interfaces — Wi-Fi risk on macOS)</option>` +
      ifaces.map((i) => `<option value="${escapeHtml(i.ip)}">${escapeHtml(i.iface)} (${escapeHtml(i.ip)})</option>`).join("");
    if (prevBind === "0.0.0.0") {
      const preferred =
        ifaces.find((i) => i.iface === "en6") ||
        ifaces.find((i) => /^en\d+$/.test(i.iface) && i.iface !== "en0" && String(i.ip).startsWith("169.254."));
      if (preferred) prevBind = preferred.ip;
    }
    if (prevBind) bindSel.value = prevBind;
    if (srvBind) lastSrv.udp_bind_ip = srvBind;
  }

  function wireEvents() {
    // Track range slider drags so Safari/Firefox never snap back mid-drag on 80ms SSE ticks
    document.addEventListener("pointerdown", (e) => {
      if (e.target?.tagName === "INPUT" && e.target.type === "range") draggingInputEl = e.target;
    }, true);
    const clearDrag = () => { draggingInputEl = null; };
    window.addEventListener("pointerup", clearDrag, true);
    window.addEventListener("pointercancel", clearDrag, true);
    document.addEventListener("change", (e) => {
      if (e.target === draggingInputEl) draggingInputEl = null;
    }, true);

    $("btnDismissAlarm").addEventListener("click", () => $("estopFailBanner").classList.remove("active"));
    $("btnConfirmCancel").addEventListener("click", () => closeConfirmModal(false));
    $("btnConfirmOk").addEventListener("click", () => closeConfirmModal(true));
    $("confirmModal").addEventListener("click", (e) => { if (e.target === $("confirmModal")) closeConfirmModal(false); });

    $("tabBar").addEventListener("click", (e) => {
      const btn = e.target.closest(".tab");
      if (btn) switchTab(btn.dataset.tab);
    });

    $("pillTransport").addEventListener("click", () => switchTab("transport"));

    $("btnArm").addEventListener("click", async () => {
      if (!serverState || serverState.transport === "sim") {
        switchTab("transport");
        showToast("Currently in Simulation mode — switch transport to UDP or USB CDC in Tab 4 to arm hardware.");
        return;
      }
      if (serverState.armed) {
        api("/api/safety", { armed: false });
      } else {
        const ok = await confirmModal(
          `ARM REAL HARDWARE (${serverState.transport.toUpperCase()})?`,
          "This enables live motion output to the Dragonfly rig.\nConfirm the area is clear and a physical AC mains cutoff is within reach.",
          "ARM HARDWARE"
        );
        if (ok) api("/api/safety", { armed: true });
      }
    });

    $("chkBenchMode").addEventListener("change", async (e) => {
      const wantOn = e.target.checked;
      if (wantOn && isLiveHardware()) {
        const ok = await confirmModal(
          "Enable Detached Bench Mode on REAL HARDWARE?",
          "Single-axis commands can RACK or BEND an assembled hexapod.\nOnly enable this when testing a mechanically detached actuator.",
          "Enable Bench Mode"
        );
        if (!ok) {
          e.target.checked = false;
          return;
        }
      }
      api("/api/safety", { detached_bench_mode: wantOn });
    });

    $("slewLimit").addEventListener("input", () => {
      const sv = parseInt($("slewLimit").value, 10);
      const mms = Math.round((sv / 65535) * 512.7);
      $("valSlewLimit").textContent = `${sv.toLocaleString()} u16/s (~${mms} mm/s)`;
    });
    $("slewLimit").addEventListener("change", () => {
      api("/api/safety", { max_slew_u16_per_sec: parseInt($("slewLimit").value, 10) });
    });

    $("btnLift").addEventListener("click", async () => {
      if (isLiveHardware()) {
        if (!serverState.armed) {
          showToast("Blocked P3 Lift: Hardware is DISARMED. Click DISARMED pill to arm first.");
          return;
        }
        const ok = await confirmModal(
          "Send P3 LIFT to REAL HARDWARE?",
          "Confirm:\n• At least 25 s elapsed since PSU power-on (auto boot deadstop homing finished!)\n• All 6 actuators are mechanically bolted (including Axis 6!)\n• Area around the platform is clear\n• Physical AC E-stop / breaker is within reach\n\n(A 10-second lift lockout will run before live motion unlocks.)",
          "Send P3 Lift"
        );
        if (!ok) return;
      }
      api("/api/power", { action: "lift" });
    });
    $("btnPark").addEventListener("click", () => { document.activeElement?.blur?.(); api("/api/power", { action: "park" }); });
    $("btnPause").addEventListener("click", () => api("/api/power", { action: "pause" }));
    $("btnResume").addEventListener("click", async () => {
      if (isLiveHardware()) {
        const ok = await confirmModal("Resume Motion?", "Resume live motion output on REAL HARDWARE at the currently held setpoint?", "Resume");
        if (!ok) return;
      }
      api("/api/power", { action: "resume" });
    });
    $("btnEstop").addEventListener("click", () => fireEstop());
    $("btnZeroPose").addEventListener("click", () => zeroPose(false));
    $("btnResetCam").addEventListener("click", () => {
      camYaw = 0.58; camPitch = 0.36; camZoom = 1.0;
      applyLayoutVars(410, 52);
      saveLayout(410, 52);
      if (serverState) drawHexapod(serverState);
    });

    $("btnHelp").addEventListener("click", () => $("helpModal").classList.add("open"));
    $("btnCloseHelp").addEventListener("click", () => $("helpModal").classList.remove("open"));
    $("helpModal").addEventListener("click", (e) => { if (e.target === $("helpModal")) $("helpModal").classList.remove("open"); });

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

    $("chkStream").addEventListener("change", (e) => api("/api/pose", { streaming: e.target.checked }));

    document.querySelectorAll(".wave-btn").forEach((b) => {
      b.addEventListener("click", async () => {
        const mode = b.dataset.wave;
        if (mode !== "off" && serverState?.power_state !== "LIFTED") {
          if (serverState?.transport === "sim") {
            await api("/api/power", { action: "lift" });
          } else {
            showToast("Rig must be LIFTED (P3 complete) before starting a wave.");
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
    });
    $("waveAmp").addEventListener("change", () => {
      api("/api/wave", { mode: serverState?.wave?.mode || "off", amplitude: parseInt($("waveAmp").value, 10) / 100 });
    });
    $("waveFreq").addEventListener("input", () => {
      const f = (parseInt($("waveFreq").value, 10) / 100).toFixed(2);
      $("valWaveFreq").textContent = `${f} Hz`;
    });
    $("waveFreq").addEventListener("change", () => {
      const f = parseInt($("waveFreq").value, 10) / 100;
      api("/api/wave", { mode: serverState?.wave?.mode || "off", freq_hz: f });
    });

    $("btnTuneSafe").addEventListener("click", () => {
      document.activeElement?.blur?.();
      pushUndo();
      // vel_limit=100 is slowest/nominal on 0.4.8-dev (vdiv.f32 bug at 0x0802068a!)
      const payload = { vel_limit: 100, accel: 40, gain: 50, response: 50, rpm_gain: 0 };
      if (!isLiveHardware() || !["LIFTING", "LIFTED", "PAUSED", "PARKING"].includes(serverState?.power_state)) {
        payload.travel = 100;
      }
      api("/api/tuning", payload);
    });
    $("btnTuneFull").addEventListener("click", async () => {
      if (isLiveHardware()) {
        const ok = await confirmModal(
          "Set Tuning to 100% FULL SPEED & TRAVEL?",
          "Vel Limit = 750 mm/s, Accel = 100%, Gain = 100%, Travel = 100% (513 mm).\nOnly use on a parked, fully verified, clear rig!",
          "Set 100% Full"
        );
        if (!ok) return;
      }
      pushUndo();
      api("/api/tuning", { vel_limit: 100, accel: 100, gain: 100, response: 100, rpm_gain: 50, travel: 100 });
    });

    $("tacRpm").addEventListener("input", () => { $("valTacRpm").textContent = `${$("tacRpm").value} RPM`; });
    $("tacRpm").addEventListener("change", () => api("/api/tactile", { rpm: parseInt($("tacRpm").value, 10) }));
    $("tacThrottle").addEventListener("input", () => { $("valTacThrottle").textContent = `${$("tacThrottle").value}%`; });
    $("tacThrottle").addEventListener("change", () => api("/api/tactile", { throttle: parseInt($("tacThrottle").value, 10) / 100 }));
    for (let i = 0; i < 4; i++) {
      $(`bump${i}`).addEventListener("input", () => { $(`valBump${i}`).textContent = (parseInt($(`bump${i}`).value, 10) / 10).toFixed(1); });
      $(`bump${i}`).addEventListener("change", () => {
        const bumps = [...(serverState?.tactile?.bumps || [0, 0, 0, 0])];
        bumps[i] = parseInt($(`bump${i}`).value, 10) / 10;
        api("/api/tactile", { bumps });
      });
    }

    $("btnSendX").addEventListener("click", async () => {
      const m = parseInt($("xMotor").value, 10);
      const pos = parseFloat($("xPos").value);
      const speed = parseFloat($("xSpeed").value);
      if (isLiveHardware()) {
        const ok = await confirmModal(
          "Send Single-Motor Bench Move?",
          `Command: x ${m} ${pos} ${speed}\nConfirm this actuator is MECHANICALLY DETACHED from the platform!`,
          "Send x Move"
        );
        if (!ok) return;
      }
      api("/api/test_move", { motor: m, pos, speed });
    });

    $("calBoard").addEventListener("change", () => { $("chkCalSafe").checked = false; });
    $("calAxis").addEventListener("change", () => { $("chkCalSafe").checked = false; });
    $("btnSpinStart").addEventListener("click", () => api("/api/calibration/spin", {
      enabled: true, board: $("calBoard").value, axis: $("calAxis").value,
    }));
    $("btnSpinStop").addEventListener("click", () => api("/api/calibration/spin", { enabled: false }));
    $("btnRunCal").addEventListener("click", async () => {
      const board = $("calBoard").value;
      const axis = $("calAxis").value;
      const ok = await confirmModal(
        `RUN LIVE 36A MOTOR CALIBRATION (Board ${board} ${axis})?`,
        "This PHYSICALLY SPINS THE MOTOR SHAFT over Fibre USB even in Simulation mode!\n\nConfirm the actuator is detached, horizontal, extended >= 10 cm, and clear.",
        "Run 36A Calibration"
      );
      if (!ok) return;
      api("/api/calibration/run", {
        board,
        axis,
        enable_startup: $("chkCalStartup").checked,
        confirmed_safe: $("chkCalSafe").checked,
      });
      $("chkCalSafe").checked = false;
    });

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
      e.target.value = "";
      if (!f) return;
      try {
        await restoreState(JSON.parse(await f.text()), "imported JSON preset");
      } catch (_) {
        showToast("Invalid JSON preset");
      }
    });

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

  function connectSSE() {
    const es = new EventSource("/api/events");
    es.onopen = () => {
      if (!sessionExpired) {
        $("pillConn").className = "pill ok";
        $("pillConnText").textContent = "SERVER OK";
      }
    };
    es.onmessage = (ev) => {
      try {
        renderState(JSON.parse(ev.data));
      } catch (_) {}
    };
    es.onerror = () => {
      $("pillConn").className = "pill danger";
      $("pillConnText").textContent = sessionExpired ? "RELOAD PAGE" : "RECONNECT...";
    };
  }

  buildControls();
  initResizers();
  renderShortcutsModal();
  wireEvents();
  refreshHardware();
  startHeartbeatWorker();
  connectSSE();
})();
