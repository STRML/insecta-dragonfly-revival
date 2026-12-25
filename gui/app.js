/* Dragonfly Mission Control: browser console for the Insecta 0.4.8-dev hexapod */
(() => {
  "use strict";

  const LAYOUT_KEY = "dragonfly_layout_v1";
  const CSRF_TOKEN = document.querySelector('meta[name="df-token"]')?.content || "";
  const BOARD_COLORS = ["#eab308", "#eab308", "#3b82f6", "#3b82f6", "#d97706", "#d97706"];
  const BOARD_LABELS = ["Bd 1-2 · ID 120", "Bd 1-2 · ID 120", "Bd 3-4 · ID 121", "Bd 3-4 · ID 121", "Bd 5-6 · ID 122", "Bd 5-6 · ID 122"];
  const AXIS_STATES = ["UNDEFINED", "IDLE", "STARTUP", "FULL CALIBRATION", "MOTOR CALIBRATION", "SENSORLESS", "INDEX SEARCH", "OFFSET CALIBRATION", "CLOSED LOOP"];

  const REQUEST_TIMEOUT_MS = 5000;
  const STOP_TIMEOUT_MS = 12000;
  const ESTOP_ESCALATE_MS = 2000;
  const HEARTBEAT_TIMEOUT_MS = 1500;
  const TELEMETRY_STALE_MS = 3000;
  const SSE_RETRY_MS = 3000;
  const ECHO_GRACE_MS = 800;
  const TOAST_MS = 4500;
  const MAX_TOASTS = 4;
  const SSE_CLOSED = 2;
  const FULL_STROKE_MM = 512.7;
  const LOOPBACK = "127.0.0.1";
  const ANY_INTERFACE = "0.0.0.0";
  const NO_VALUE = "—";
  const RAISED_STATES = new Set(["LIFTING", "LIFTED", "PAUSED"]);
  const RANGE_KEYS = new Set(["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End", "PageUp", "PageDown"]);

  let serverState = null;
  const undoStack = [];
  const camera = { yaw: 0.58, pitch: 0.36, zoom: 1.0 };
  const link = { live: false, lastStateAt: 0, detail: "", retryAt: 0, heartbeatMisses: 0, expired: false, renderError: "" };

  const $ = (id) => document.getElementById(id);

  function setText(id, text) {
    const el = $(id);
    if (el.textContent !== text) el.textContent = text;
  }

  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  const formatSeconds = (v) => (Number.isFinite(v) ? `${v.toFixed(1)}s` : "unknown");

  function telemetryFresh() {
    return serverState !== null && link.live && Date.now() - link.lastStateAt < TELEMETRY_STALE_MS;
  }

  function isLiveHardware() {
    return !telemetryFresh() || serverState.transport !== "sim";
  }

  function isArmedLive() {
    return !telemetryFresh() || (serverState.transport !== "sim" && serverState.armed);
  }

  function isHazardActive() {
    return isArmedLive() || Boolean(serverState?.calibration?.running);
  }

  function showToast(msg) {
    const box = $("toasts");
    const text = `! ${msg}`;
    for (const old of [...box.children]) {
      if (old.textContent === text) old.remove();
    }
    while (box.children.length >= MAX_TOASTS) box.children[0].remove();
    const line = document.createElement("div");
    line.className = "toast";
    line.textContent = text;
    box.appendChild(line);
    setTimeout(() => line.remove(), TOAST_MS);
  }

  let pendingConfirm = null;

  function closeConfirmModal(answer) {
    $("confirmModal").classList.remove("open");
    if (!pendingConfirm) return;
    const { resolve, returnFocus } = pendingConfirm;
    pendingConfirm = null;
    returnFocus?.focus?.();
    resolve(Boolean(answer));
  }

  function confirmModal(title, message, okLabel = "Confirm") {
    closeConfirmModal(false);
    $("confirmTitle").textContent = title;
    $("confirmBody").textContent = message;
    $("btnConfirmOk").textContent = okLabel;
    $("confirmModal").classList.add("open");
    const returnFocus = document.activeElement;
    // Enter must never land on the dangerous button by default
    $("btnConfirmCancel").focus();
    return new Promise((resolve) => { pendingConfirm = { resolve, returnFocus }; });
  }

  function toggleHelp(open) {
    $("helpModal").classList.toggle("open", open);
    if (open) $("btnCloseHelp").focus();
  }

  function raiseStopAlarm(title, detail) {
    $("estopFailTitle").textContent = title;
    $("estopFailMsg").textContent = detail;
    $("estopFailBanner").classList.add("active");
    $("btnAlarmRetry").focus();
  }

  function stopActionFor(path, body) {
    if (path === "/api/power" && body?.action === "estop") return "E-STOP";
    if (path === "/api/power" && body?.action === "park") return "PARK";
    if (path === "/api/safety" && body?.armed === false) return "DISARM";
    return null;
  }

  // A refused E-STOP stopped nothing, so every failure alarms. Park and Disarm can be refused (4xx) harmlessly.
  function isStopFailure(stop, live, status, data) {
    if (data.critical_stop_failure === true || stop === "E-STOP") return true;
    const refused = status >= 400 && status < 500;
    return stop !== null && live && !refused;
  }

  async function exchange(path, body, signal, keepalive) {
    const opts = { method: "GET", signal, keepalive };
    if (body !== null) {
      opts.method = "POST";
      opts.headers = { "Content-Type": "application/json", "X-Dragonfly-Token": CSRF_TOKEN };
      opts.body = JSON.stringify(body);
    }
    const res = await fetch(path, opts);
    const data = await res.json().catch((err) => {
      if (err?.name !== "SyntaxError") throw err;
      return null;
    });
    if (data === null || typeof data !== "object") {
      return { status: res.status, data: { ok: false, error: `Unreadable server reply (HTTP ${res.status})` } };
    }
    return { status: res.status, data: res.ok ? data : { ...data, ok: false } };
  }

  async function api(path, body = null, { controller = new AbortController(), keepalive = false, quiet = false } = {}) {
    const stop = stopActionFor(path, body);
    const liveAtSend = isLiveHardware();
    const timeoutMs = stop === "E-STOP" || stop === "PARK" ? STOP_TIMEOUT_MS : REQUEST_TIMEOUT_MS;
    let timedOut = false;
    const timer = setTimeout(() => { timedOut = true; controller.abort(); }, timeoutMs);
    let status = 0;
    let data;
    try {
      ({ status, data } = await exchange(path, body, controller.signal, keepalive || stop !== null));
    } catch (err) {
      if (controller.signal.aborted && !timedOut) return { ok: false, cancelled: true };
      const cause = timedOut ? `no reply within ${timeoutMs / 1000} s` : `server unreachable (${err?.message || err})`;
      data = { ok: false, error: `${stop || path}: ${cause}` };
    } finally {
      clearTimeout(timer);
    }

    if (status === 403 && /token/i.test(data.error || "")) markSessionExpired();
    if (data.ok !== false && data.critical_stop_failure !== true) return data;

    console.error("API error:", path, status, data);
    const detail = data.error || `${path} failed (HTTP ${status})`;
    if (isStopFailure(stop, liveAtSend || isLiveHardware(), status, data)) {
      raiseStopAlarm(`${stop || "STOP FRAMES"} NOT CONFIRMED`, detail);
    } else if (!quiet) {
      showToast(detail);
    }
    return data;
  }

  // One request at a time; edits made meanwhile merge into the next one. Resolves with the last reply.
  function makeCoalescedPoster(path) {
    let pending = null;
    let controller = null;
    let running = null;
    async function drain() {
      let reply;
      while (pending !== null) {
        const payload = pending;
        pending = null;
        controller = new AbortController();
        reply = await api(path, payload, { controller });
      }
      running = null;
      return reply;
    }
    const post = (payload) => {
      pending = { ...pending, ...payload };
      running ??= drain();
      return running;
    };
    post.cancel = () => {
      pending = null;
      controller?.abort();
    };
    return post;
  }
  const postPose = makeCoalescedPoster("/api/pose");
  const postAxes = makeCoalescedPoster("/api/axes");

  function cancelMotionPosts() {
    postPose.cancel();
    postAxes.cancel();
  }

  let estopsInFlight = 0;

  async function fireEstop() {
    cancelMotionPosts();
    closeConfirmModal(false);
    toggleHelp(false);
    document.activeElement?.blur?.();
    estopsInFlight += 1;
    const escalate = setTimeout(() => $("stopPendingBanner").classList.add("active"), ESTOP_ESCALATE_MS);
    const reply = await api("/api/power", { action: "estop" });
    clearTimeout(escalate);
    estopsInFlight -= 1;
    if (estopsInFlight === 0) $("stopPendingBanner").classList.remove("active");
    return reply;
  }

  function firePark() {
    cancelMotionPosts();
    document.activeElement?.blur?.();
    return api("/api/power", { action: "park" });
  }

  function linkProblem() {
    if (link.expired) {
      return ["RELOAD PAGE", "SESSION EXPIRED: the server restarted. Reload this page (Cmd+Shift+R). E-STOP and Park still work."];
    }
    if (!telemetryFresh()) {
      const what = serverState ? "TELEMETRY STALE: values shown are the last ones received" : "NO TELEMETRY YET: rig state is unknown";
      return [serverState ? "RECONNECT..." : "NO DATA", `${what}. Treat the rig as live. ${link.detail}`.trim()];
    }
    if (link.heartbeatMisses >= 2) {
      return ["HEARTBEAT LOST", "HEARTBEAT NOT REACHING THE SERVER: its dead-man timer will E-STOP an active rig after 2.5 s."];
    }
    if (link.renderError) return ["DISPLAY ERROR", `DISPLAY ERROR: some values below may be wrong (${link.renderError}).`];
    return null;
  }

  function renderLink() {
    const problem = linkProblem();
    $("pillConn").className = `pill ${problem ? "danger" : "ok"}`;
    setText("pillConnText", problem ? problem[0] : "SERVER OK");
    $("staleOverlay").classList.toggle("active", problem !== null);
    if (problem) setText("staleMsg", problem[1]);
    document.body.classList.toggle("telemetry-stale", !telemetryFresh());
  }

  function markSessionExpired() {
    link.expired = true;
    renderLink();
  }

  async function sendHeartbeat() {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), HEARTBEAT_TIMEOUT_MS);
    try {
      const { status } = await exchange("/api/heartbeat", {}, controller.signal, false);
      if (status === 403) markSessionExpired();
      link.heartbeatMisses = status === 200 ? 0 : link.heartbeatMisses + 1;
    } catch (err) {
      link.heartbeatMisses += 1;
      console.warn("Heartbeat failed:", err);
    } finally {
      clearTimeout(timer);
    }
    renderLink();
  }

  function tick() {
    sendHeartbeat();
    if (link.retryAt && Date.now() >= link.retryAt) connectSSE();
    renderLink();
  }

  // Ticks come from a worker because browsers throttle page timers in hidden tabs, and FlyPT drives with this tab hidden.
  function startHeartbeatWorker() {
    let url = "";
    try {
      url = URL.createObjectURL(new Blob(["setInterval(() => postMessage(1), 500);"], { type: "application/javascript" }));
      const worker = new Worker(url);
      worker.onmessage = () => {
        URL.revokeObjectURL(url);
        worker.onmessage = tick;
        tick();
      };
      worker.onerror = () => {
        URL.revokeObjectURL(url);
        worker.terminate();
        setInterval(tick, 500);
      };
    } catch (_) {
      URL.revokeObjectURL(url);
      setInterval(tick, 500);
    }
  }

  function receiveState(raw) {
    let state;
    try {
      state = JSON.parse(raw);
    } catch (err) {
      link.live = false;
      link.detail = `Malformed state from server (${err.message}).`;
      renderLink();
      return;
    }
    link.live = true;
    link.lastStateAt = Date.now();
    link.detail = "";
    renderState(state);
    renderLink();
  }

  // EventSource hides the HTTP status of a refused stream, so ask for it once with fetch.
  async function diagnoseRefusedStream() {
    const probe = new AbortController();
    const timer = setTimeout(() => probe.abort(), HEARTBEAT_TIMEOUT_MS);
    let status = 0;
    try {
      status = (await fetch("/api/events", { signal: probe.signal })).status;
    } catch (err) {
      console.warn("Event stream probe failed:", err);
    }
    clearTimeout(timer);
    probe.abort();
    if (status === 403) {
      markSessionExpired();
      return;
    }
    link.detail = status === 429
      ? "Too many Mission Control tabs are open. Close the others; this one keeps retrying."
      : `Event stream refused (${status ? `HTTP ${status}` : "no reply"}), retrying.`;
    link.retryAt = Date.now() + SSE_RETRY_MS;
    renderLink();
  }

  function connectSSE() {
    link.retryAt = 0;
    const es = new EventSource("/api/events");
    es.onmessage = (ev) => receiveState(ev.data);
    es.onerror = () => {
      link.live = false;
      link.detail = "Reconnecting to server.py.";
      renderLink();
      if (es.readyState !== SSE_CLOSED) return;
      es.close();
      diagnoseRefusedStream();
    };
  }

  function sameValue(a, b) {
    if (Array.isArray(a) && Array.isArray(b)) return a.length === b.length && a.every((v, i) => sameValue(v, b[i]));
    if (typeof a === "number" && typeof b === "number") return Math.abs(a - b) < 1e-6;
    return a === b;
  }

  class Draft {
    value = null;
    inFlight = 0;
    expiresAt = 0;

    async send(value, request) {
      this.value = value;
      this.inFlight += 1;
      const reply = await request;
      this.inFlight -= 1;
      if (this.inFlight > 0) return reply;
      if (reply.ok === false) this.value = null;
      this.expiresAt = Date.now() + ECHO_GRACE_MS;
      return reply;
    }

    resolve(serverValue) {
      if (this.value === null) return serverValue;
      const settled = this.inFlight === 0 && (sameValue(this.value, serverValue) || Date.now() > this.expiresAt);
      if (!settled) return this.value;
      this.value = null;
      return serverValue;
    }
  }

  const waveDraft = new Draft();
  const streamDraft = new Draft();
  const currentWaveMode = () => waveDraft.value ?? serverState?.wave?.mode ?? "off";
  const sendWave = (body, opts) => waveDraft.send(body.mode, api("/api/wave", body, opts));

  let editingEl = null;

  const isRange = (el) => el?.tagName === "INPUT" && el.type === "range";
  const isInputBusy = (el) => el === editingEl;

  function trackRangeEditing() {
    const begin = (e) => { if (isRange(e.target)) editingEl = e.target; };
    const end = () => { editingEl = null; };
    document.addEventListener("pointerdown", begin, true);
    document.addEventListener("keydown", (e) => { if (RANGE_KEYS.has(e.key)) begin(e); }, true);
    for (const type of ["pointerup", "pointercancel", "keyup", "blur"]) window.addEventListener(type, end, true);
  }

  const sliders = [];

  // `compose` turns one slider's number into the value sent and `pick` reads it back, so a bank of sliders shares one draft.
  function bindSlider({ id, readout, read, format, commit, live = false, undo = false, draft = new Draft(), compose = (v) => v, pick = (v) => v }) {
    const el = $(id);
    const show = (v) => setText(readout, format(v));
    const submit = () => {
      const value = compose(Number(el.value));
      if (value === null) {
        showToast("No telemetry yet: cannot tell where the other sliders are.");
        return;
      }
      draft.send(value, commit(value));
    };
    el.addEventListener("input", () => {
      show(Number(el.value));
      if (live) submit();
    });
    if (!live) el.addEventListener("change", submit);
    if (undo) {
      el.addEventListener("pointerdown", pushUndo);
      el.addEventListener("keydown", (e) => { if (RANGE_KEYS.has(e.key) && !e.repeat) pushUndo(); });
    }
    sliders.push((s) => {
      const value = pick(draft.resolve(read(s)));
      if (isInputBusy(el)) return;
      el.value = value;
      show(value);
    });
  }

  function bindSliderBank({ ids, readouts, read, format, commit, live = false }) {
    const draft = new Draft();
    ids.forEach((id, i) => bindSlider({
      id, readout: readouts[i], read, format, commit, live, draft,
      compose: (v) => {
        const base = draft.value ?? (serverState && read(serverState));
        return base ? base.map((old, j) => (j === i ? v : old)) : null;
      },
      pick: (values) => values[i],
    }));
  }

  let preferredNic = null;
  let nicChosen = false;

  const suggestNic = (s) => {
    const unset = s.udp_bind_ip === ANY_INTERFACE && s.transport !== "udp" && !nicChosen;
    return unset && preferredNic ? preferredNic : s.udp_bind_ip;
  };

  const TRANSPORT_FIELDS = {
    trMode: (s) => s.transport,
    trUdpIp: (s) => s.udp_target_ip,
    trUdpPort: (s) => s.udp_port,
    trUdpBind: suggestNic,
    trCdcPort: (s) => s.cdc_port || "",
  };
  const PROXY_FIELDS = {
    pxPort: (s) => s.proxy.listen_port,
    pxBind: (s) => s.proxy.bind_host || LOOPBACK,
    pxAllowSrc: (s) => s.proxy.allow_source_ip || "",
    pxScale: (s) => Math.round(s.proxy.scale * 100),
    chkPxForward: (s) => Boolean(s.proxy.forward),
  };
  const touchedFields = new Set();

  function setControlValue(el, value) {
    if (el.type === "checkbox") {
      el.checked = value;
      return;
    }
    if (el.value === String(value)) return;
    el.value = value;
    if (el.tagName === "SELECT" && el.value !== String(value)) {
      const missing = document.createElement("option");
      missing.value = value;
      missing.textContent = `${value} (not detected)`;
      el.appendChild(missing);
      el.value = value;
    }
  }

  function syncForm(fields, s) {
    for (const [id, read] of Object.entries(fields)) {
      if (!touchedFields.has(id)) setControlValue($(id), read(s));
    }
    renderProxyHints();
  }

  function renderProxyHints() {
    setText("valPxScale", `${$("pxScale").value}%`);
    $("pxAllowSrcField").classList.toggle("active", $("pxBind").value !== LOOPBACK);
  }

  // Applied or refused, the fields go back to following the server
  async function submitForm(fields, path, body) {
    await api(path, body);
    for (const id of Object.keys(fields)) touchedFields.delete(id);
  }

  function readNumber(id, label, integer = false) {
    const el = $(id);
    const value = el.value.trim() === "" ? NaN : Number(el.value);
    const valid = Number.isFinite(value) && value >= Number(el.min) && value <= Number(el.max) && (!integer || Number.isInteger(value));
    if (valid) return value;
    showToast(`${label} must be a ${integer ? "whole number" : "number"} from ${el.min} to ${el.max}.`);
    return null;
  }

  function isIpv4(text) {
    const parts = text.split(".");
    return parts.length === 4 && parts.every((p) => /^\d{1,3}$/.test(p) && Number(p) <= 255);
  }

  function setOptions(id, options) {
    const el = $(id);
    const selected = el.value;
    el.innerHTML = options.map(([value, label]) => `<option value="${escapeHtml(value)}">${escapeHtml(label)}</option>`).join("");
    setControlValue(el, selected);
  }

  function findPreferredNic(interfaces) {
    const usbEthernet = (i) => /^en\d+$/.test(i.iface) && i.iface !== "en0" && String(i.ip).startsWith("169.254.");
    return (interfaces.find((i) => i.iface === "en6") || interfaces.find(usbEthernet))?.ip || null;
  }

  async function refreshHardware() {
    const hw = await api("/api/discover");
    if (hw.ok === false) return;
    const interfaces = hw.interfaces || [];
    const nics = interfaces.map((i) => [i.ip, `${i.iface} (${i.ip})`]);
    setOptions("trCdcPort", [["", "Auto-detect /dev/cu.usbmodem*"], ...(hw.cdc_ports || []).map((p) => [p, p])]);
    setOptions("trUdpBind", [[ANY_INTERFACE, "0.0.0.0 (All interfaces — Wi-Fi risk on macOS)"], ...nics]);
    setOptions("pxBind", [[LOOPBACK, "127.0.0.1 (this Mac only)"], ...nics]);
    preferredNic = findPreferredNic(interfaces);
    if (serverState) syncForm(TRANSPORT_FIELDS, serverState);
  }

  function getUiState() {
    if (!serverState) return null;
    const { pose, tuning, tactile } = serverState;
    return { v: 1, pose: { ...pose }, tuning: { ...tuning }, tactile: { ...tactile, bumps: [...tactile.bumps] } };
  }

  function pushUndo() {
    const snap = getUiState();
    if (!snap) return;
    undoStack.push(snap);
    if (undoStack.length > 30) undoStack.shift();
  }

  function undo() {
    const current = JSON.stringify(getUiState());
    let snap = undoStack.pop();
    while (snap && JSON.stringify(snap) === current) snap = undoStack.pop();
    if (snap) restoreState(snap, "Undo snapshot");
  }

  function checkNumber(value, { key, min, max }, integer) {
    const valid = Number.isFinite(value) && value >= min && value <= max && (!integer || Number.isInteger(value));
    if (!valid) throw new Error(`${key} must be ${integer ? "a whole number" : "a number"} from ${min} to ${max}`);
    return value;
  }

  function pickNumbers(source, defs, integer) {
    const present = defs.filter((d) => source[d.key] !== undefined);
    return Object.fromEntries(present.map((d) => [d.key, checkNumber(source[d.key], d, integer)]));
  }

  function parseTactile({ rpm, throttle, bumps }) {
    const tactile = {};
    if (rpm !== undefined) tactile.rpm = checkNumber(rpm, { key: "rpm", min: 0, max: 18000 }, true);
    if (throttle !== undefined) tactile.throttle = checkNumber(throttle, { key: "throttle", min: 0, max: 1 }, false);
    if (bumps !== undefined) {
      if (!Array.isArray(bumps) || bumps.length !== 4) throw new Error("bumps must be a list of 4 numbers");
      tactile.bumps = bumps.map((b, i) => checkNumber(b, { key: `bump ${i + 1}`, min: -4, max: 4 }, false));
    }
    return tactile;
  }

  function parsePreset(raw) {
    if (raw?.v !== 1) throw new Error("not a version 1 Dragonfly preset");
    const preset = {};
    if (raw.tuning) preset.tuning = { ...pickNumbers(raw.tuning, TUNE_DEFS, true), vel_limit: 100 };
    if (raw.tactile) preset.tactile = parseTactile(raw.tactile);
    if (raw.pose) preset.pose = pickNumbers(raw.pose, POSE_DEFS, false);
    if (Object.keys(preset).length === 0) throw new Error("preset has no pose, tuning, or tactile values");
    return preset;
  }

  async function restoreState(raw, label) {
    let preset;
    try {
      preset = parsePreset(raw);
    } catch (err) {
      showToast(`Refused ${label}: ${err.message}.`);
      return;
    }
    if (isArmedLive()) {
      const summary = Object.entries(preset).map(([part, values]) => `${part}: ${JSON.stringify(values)}`).join("\n");
      const ok = await confirmModal(`Apply ${label} to ARMED Hardware?`, `This updates the live rig:\n${summary}`, "Apply");
      if (!ok) return;
    }
    for (const part of ["tuning", "tactile", "pose"]) {
      if (!preset[part]) continue;
      const reply = await api(`/api/${part}`, preset[part]);
      if (reply.ok === false) return;
    }
    document.activeElement?.blur?.();
  }

  function exportPreset() {
    const snap = getUiState();
    if (!snap) {
      showToast("No telemetry yet: nothing to export.");
      return;
    }
    const url = URL.createObjectURL(new Blob([JSON.stringify(snap, null, 2)], { type: "application/json" }));
    const a = document.createElement("a");
    a.href = url;
    a.download = "dragonfly-preset.json";
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  async function importPreset(file) {
    let raw;
    try {
      raw = JSON.parse(await file.text());
    } catch (err) {
      showToast(`Invalid JSON preset (${err.message}).`);
      return;
    }
    await restoreState(raw, "imported JSON preset");
  }

  const ACTIONS = [
    { label: "Software E-Stop (Disarm + Stop)", keys: ["Space", "Escape"] },
    { label: "Smooth park platform (P2)", keys: ["p"], run: firePark },
    { label: "Zero 6-DOF pose & stop waves", keys: ["z"], run: () => zeroPose(true) },
    { label: "Undo last pose/tuning change", keys: ["Mod+z"], run: undo },
    { label: "Toggle keyboard shortcuts", keys: ["?"], run: () => toggleHelp(!$("helpModal").classList.contains("open")) },
    { label: "Tab 1: Pose & Waves", keys: ["1"], run: () => switchTab("pose") },
    { label: "Tab 2: Insecta Tuning", keys: ["2"], run: () => switchTab("tuning") },
    { label: "Tab 3: Calibrate & Spin", keys: ["3"], run: () => switchTab("calibrate") },
    { label: "Tab 4: Transport & FlyPT", keys: ["4"], run: () => switchTab("transport") },
    { label: "Tab 5: Wire & Config", keys: ["5"], run: () => switchTab("console") },
  ];

  function renderShortcutsModal() {
    $("shortcutList").innerHTML = ACTIONS.map((a) =>
      `<div>${escapeHtml(a.label)}</div><div>${a.keys.map((k) => `<span class="kbd">${escapeHtml(k)}</span>`).join(" ")}</div>`
    ).join("");
  }

  function isTextEntry(el) {
    if (el?.tagName === "TEXTAREA") return true;
    return el?.tagName === "INPUT" && ["text", "search", "url", "email", "password"].includes((el.type || "text").toLowerCase());
  }

  const takesKeystrokes = (el) => isTextEntry(el) || el?.tagName === "SELECT" || (el?.tagName === "INPUT" && el.type === "number");

  function shortcutFor(e) {
    const mod = e.metaKey || e.ctrlKey || e.altKey;
    const key = String(e.key || "").toLowerCase();
    if (!mod) return key;
    return key === "z" && !e.altKey && !e.shiftKey ? "Mod+z" : null;
  }

  function handleEscape() {
    const hazard = isHazardActive();
    const modalOpen = $("confirmModal").classList.contains("open") || $("helpModal").classList.contains("open");
    if (modalOpen && !hazard) {
      closeConfirmModal(false);
      toggleHelp(false);
      return;
    }
    fireEstop();
  }

  function keepTabInside(dialog, e) {
    const buttons = [...dialog.querySelectorAll("button")];
    const next = buttons.indexOf(document.activeElement) + (e.shiftKey ? -1 : 1);
    e.preventDefault();
    buttons[(next + buttons.length) % buttons.length].focus();
  }

  function onKeydown(e) {
    const isSpace = e.code === "Space" && !isTextEntry(document.activeElement);
    if (isSpace || e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      if (e.repeat) return;
      if (isSpace) fireEstop();
      else handleEscape();
      return;
    }
    const dialog = document.querySelector(".estop-fail-banner.active, .modal-backdrop.open");
    if (dialog && e.key === "Tab") {
      keepTabInside(dialog, e);
      return;
    }
    if (e.repeat || takesKeystrokes(document.activeElement) || $("confirmModal").classList.contains("open")) return;
    const shortcut = shortcutFor(e);
    const action = ACTIONS.find((a) => a.run && a.keys.includes(shortcut));
    if (!action) return;
    e.preventDefault();
    action.run();
  }

  function onKeyup(e) {
    if (e.code !== "Space" || isTextEntry(document.activeElement)) return;
    e.preventDefault();
    e.stopPropagation();
  }

  // Stops motion this page started. FlyPT forwarding keeps running: driving happens with this tab hidden.
  function stopBrowserMotion() {
    const quietly = { keepalive: true, quiet: true };
    if (!serverState || currentWaveMode() !== "off") sendWave({ mode: "off" }, quietly);
    if (streamDraft.value ?? serverState?.streaming ?? true) {
      streamDraft.send(false, api("/api/pose", { streaming: false }, quietly));
    }
  }

  const POSE_DEFS = [
    { key: "surge", label: "Surge (Fore/Aft)", min: -100, max: 100, unit: "mm", help: "+Y forward toward power-socket arm" },
    { key: "sway", label: "Sway (Left/Right)", min: -100, max: 100, unit: "mm", help: "+X right lateral shift" },
    { key: "heave", label: "Heave (Up/Down)", min: -120, max: 120, unit: "mm", help: "+Z vertical lift across all 6 legs" },
    { key: "roll", label: "Roll", min: -14, max: 14, unit: "deg", help: "+Roll dips right wing, lifts left wing" },
    { key: "pitch", label: "Pitch", min: -14, max: 14, unit: "deg", help: "+Pitch lifts front nose (+Y), lowers rear tail" },
    { key: "yaw", label: "Yaw", min: -16, max: 16, unit: "deg", help: "+Yaw twists platform CCW from above" },
  ];

  const percent = (v) => `${v}%`;

  const TUNE_DEFS = [
    {
      key: "vel_limit",
      label: "Vel Limit (locked)",
      min: 10,
      max: 100,
      def: 100,
      locked: true,
      help: "Locked at 100%, the slowest setting. UDP and USB CDC both send vel_limit=100.",
      tip: "Firmware 0x0802068a divides by this value (vdiv.f32), so anything below 100% raises the limit above 204,800 counts/s (750 mm/s). The server pins it to 100 on UDP and USB CDC. Slow the rig with Acceleration and Tab 4's Slew-Rate Limiter.",
      fmt: (v) => (v === 100 ? "100% (locked)" : `${v}% (server value, expected 100%)`),
    },
    {
      key: "accel",
      label: "Acceleration",
      min: 10,
      max: 100,
      def: 40,
      help: "Velocity ramp rate; lower = softer reversals and U-joint loads",
      tip: "Sets vel_ramp_rate = accel% × 1.125 × 4096 counts/s² (40% = 184,320), applied on every A frame. Lower values round off sharp reversals and protect the 15 mm ballscrews and U-joints.",
      fmt: percent,
    },
    {
      key: "gain",
      label: "Gain (Stiffness)",
      min: 10,
      max: 100,
      def: 50,
      help: "Position tracking stiffness; >80% can hum or oscillate",
      tip: "Sets vgain = gain% / 22 (50% = 2.27). Each A frame commands velocity = vgain × position error. Higher tracks tighter; too high on a lightly loaded rig buzzes or oscillates.",
      fmt: percent,
    },
    {
      key: "response",
      label: "Response",
      min: 10,
      max: 100,
      def: 50,
      help: "Current feedforward from position error; keep ≤50% on first runs",
      tip: "Sets resp_gain = response% × 0.28. Each A frame adds current_ff = resp_gain × position error × 0.0001 A. Together with the T 100 bumps it is capped at ±32 A.",
      fmt: percent,
    },
    {
      key: "rpm_gain",
      label: "RPM Vib Gain",
      min: 0,
      max: 100,
      def: 0,
      help: "Engine vibration amplitude (val × 0.05); 0% = off",
      tip: "Firmware 0x0802060c: rpm_gain = val × 0.05 (2.5 at 50%). Amplifies T 48 engine RPM vibration. Keep at 0% during geometry and motion testing.",
      fmt: percent,
    },
    {
      key: "travel",
      label: "Travel Scale",
      min: 20,
      max: 100,
      def: 100,
      help: "Firmware range 20–100% (100% matches boot P3 height; PARKED only on HW)",
      tip: "Firmware 0x080206bc clamps travel to [20, 100]%. Keep at 100% on UDP so boot P3 lift (70,000 counts) matches the first A-frame with zero vertical drop. Locked while lifted/descending.",
      fmt: (v) => `${v}% (~${Math.round(v * 5.13)} mm)`,
    },
  ];

  const formatRpm = (v) => (v > 0 && v < 500 ? `${v} RPM (off below 500)` : `${v} RPM`);
  const formatSlew = (v) => `${Math.round(v).toLocaleString()} u16/s (~${Math.round((v / 65535) * FULL_STROKE_MM)} mm/s)`;

  // Under axis override the operator's targets are the truth. Otherwise start from where each axis is, so nothing jumps.
  const rawAxisValues = (s) => (s.axis_override ? s.target_axes_u16 : s.axes_u16);

  const axisNumbers = [0, 1, 2, 3, 4, 5];

  function buildControls() {
    $("axesGrid").innerHTML = axisNumbers.map((i) => `
      <div class="axis-card">
        <div class="axis-top">
          <span class="axis-name" style="color:${BOARD_COLORS[i]}">Axis ${i + 1}</span>
          <span class="axis-val" id="axU16_${i}">${NO_VALUE}</span>
        </div>
        <div class="bar-track"><div class="bar-fill" id="axBar_${i}" style="background:${BOARD_COLORS[i]}"></div></div>
        <div class="axis-meta">
          <span id="axMm_${i}">${NO_VALUE}</span>
          <span>${BOARD_LABELS[i]}</span>
        </div>
      </div>
    `).join("");

    $("poseSliders").innerHTML = POSE_DEFS.map((d) => `
      <div class="control-row">
        <div class="control-head">
          <label for="pose_${d.key}">${d.label} <span class="tip-badge" title="${escapeHtml(d.help)}">?</span></label>
          <span class="readout" id="valPose_${d.key}">0.0 ${d.unit}</span>
        </div>
        <input type="range" id="pose_${d.key}" min="${d.min}" max="${d.max}" step="0.5" value="0">
      </div>
    `).join("");

    $("axisSliders").innerHTML = axisNumbers.map((i) => `
      <div class="control-row">
        <div class="control-head">
          <label for="rawAx_${i}">Axis ${i + 1} (${BOARD_LABELS[i].split(" ")[1]})</label>
          <span class="readout" id="valRawAx_${i}">${NO_VALUE}</span>
        </div>
        <input type="range" id="rawAx_${i}" min="0" max="65535" step="64" value="0" disabled>
      </div>
    `).join("");

    $("tuningSliders").innerHTML = TUNE_DEFS.map((d) => `
      <div class="control-row">
        <div class="control-head">
          <label for="tune_${d.key}">${d.label} <span class="tip-badge" title="${escapeHtml(d.tip)}">?</span></label>
          <span class="readout" id="valTune_${d.key}">${d.fmt(d.def)}</span>
        </div>
        <input type="range" id="tune_${d.key}" min="${d.min}" max="${d.max}" value="${d.def}"${d.locked ? " disabled" : ""}>
        <div class="control-help">${escapeHtml(d.help)}</div>
      </div>
    `).join("");
  }

  function bindSliders() {
    for (const d of POSE_DEFS) {
      bindSlider({
        id: `pose_${d.key}`, readout: `valPose_${d.key}`, live: true, undo: true,
        read: (s) => s.pose[d.key],
        format: (v) => `${v.toFixed(1)} ${d.unit}`,
        // Only the edited axis goes out, so another slider's old position never moves the rig
        commit: (v) => postPose({ [d.key]: v }),
      });
    }
    for (const d of TUNE_DEFS) {
      bindSlider({
        id: `tune_${d.key}`, readout: `valTune_${d.key}`, undo: true,
        read: (s) => s.tuning[d.key],
        format: d.fmt,
        commit: (v) => api("/api/tuning", { [d.key]: v }),
      });
    }
    bindSliderBank({
      ids: axisNumbers.map((i) => `rawAx_${i}`),
      readouts: axisNumbers.map((i) => `valRawAx_${i}`),
      live: true,
      read: rawAxisValues,
      format: String,
      commit: (values) => postAxes({ axes_u16: values }),
    });
    bindSliderBank({
      ids: ["bump0", "bump1", "bump2", "bump3"],
      readouts: ["valBump0", "valBump1", "valBump2", "valBump3"],
      read: (s) => s.tactile.bumps,
      format: (v) => v.toFixed(1),
      commit: (bumps) => api("/api/tactile", { bumps }),
    });
    bindSlider({
      id: "tacRpm", readout: "valTacRpm",
      read: (s) => s.tactile.rpm,
      format: formatRpm,
      commit: (rpm) => api("/api/tactile", { rpm }),
    });
    bindSlider({
      id: "tacThrottle", readout: "valTacThrottle",
      read: (s) => Math.round(s.tactile.throttle * 100),
      format: percent,
      commit: (v) => api("/api/tactile", { throttle: v / 100 }),
    });
    bindSlider({
      id: "waveAmp", readout: "valWaveAmp",
      read: (s) => Math.round(s.wave.amplitude * 100),
      format: percent,
      commit: (v) => sendWave({ mode: currentWaveMode(), amplitude: v / 100 }),
    });
    bindSlider({
      id: "waveFreq", readout: "valWaveFreq",
      read: (s) => Math.round(s.wave.freq_hz * 100),
      format: (v) => `${(v / 100).toFixed(2)} Hz`,
      commit: (v) => sendWave({ mode: currentWaveMode(), freq_hz: v / 100 }),
    });
    bindSlider({
      id: "slewLimit", readout: "valSlewLimit",
      read: (s) => s.max_slew_u16_per_sec,
      format: formatSlew,
      commit: (v) => api("/api/safety", { max_slew_u16_per_sec: v }),
    });
  }

  function switchTab(name) {
    document.querySelectorAll(".tab").forEach((t) => {
      const active = t.dataset.tab === name;
      t.classList.toggle("active", active);
      t.setAttribute("aria-selected", String(active));
      t.tabIndex = active ? 0 : -1;
    });
    document.querySelectorAll(".tab-pane").forEach((p) => p.classList.toggle("active", p.id === `tab-${name}`));
  }

  function moveTabFocus(e) {
    const step = { ArrowLeft: -1, ArrowRight: 1 }[e.key];
    if (!step) return;
    const tabs = [...document.querySelectorAll(".tab")];
    const next = tabs[(tabs.indexOf(e.target) + step + tabs.length) % tabs.length];
    switchTab(next.dataset.tab);
    next.focus();
  }

  function onDrag(el, { start = () => {}, move, end = () => {} }) {
    let pointer = null;
    el.addEventListener("pointerdown", (e) => {
      if (pointer !== null) return;
      pointer = e.pointerId;
      el.setPointerCapture(e.pointerId);
      el.classList.add("dragging");
      start(e);
    });
    el.addEventListener("pointermove", (e) => { if (e.pointerId === pointer) move(e); });
    for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) {
      el.addEventListener(type, (e) => {
        if (e.pointerId !== pointer) return;
        pointer = null;
        el.classList.remove("dragging");
        end();
      });
    }
  }

  const DEFAULT_LAYOUT = { vpHeight: 410, leftPct: 52 };
  const layout = { ...DEFAULT_LAYOUT };
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

  function applyLayout(change) {
    Object.assign(layout, change);
    layout.vpHeight = clamp(Number(layout.vpHeight) || DEFAULT_LAYOUT.vpHeight, 240, 780);
    layout.leftPct = clamp(Number(layout.leftPct) || DEFAULT_LAYOUT.leftPct, 30, 74);
    const root = document.documentElement;
    root.style.setProperty("--vp-height", `${Math.round(layout.vpHeight)}px`);
    root.style.setProperty("--left-fr", `${layout.leftPct}fr`);
    root.style.setProperty("--right-fr", `${100 - layout.leftPct}fr`);
    redraw();
  }

  function saveLayout() {
    try {
      localStorage.setItem(LAYOUT_KEY, JSON.stringify(layout));
    } catch (err) {
      console.warn("Layout not saved:", err);
    }
  }

  function initResizers() {
    try {
      applyLayout(JSON.parse(localStorage.getItem(LAYOUT_KEY) || "{}"));
    } catch (err) {
      console.warn("Saved layout ignored:", err);
    }

    let grab = { y: 0, height: 0 };
    onDrag($("vResizeHandle"), {
      start: (e) => { grab = { y: e.clientY, height: $("viewportWrap").getBoundingClientRect().height }; },
      move: (e) => applyLayout({ vpHeight: grab.height + e.clientY - grab.y }),
      end: saveLayout,
    });
    onDrag($("hSplitHandle"), {
      move: (e) => {
        const rect = $("mainLayout").getBoundingClientRect();
        applyLayout({ leftPct: ((e.clientX - rect.left) / Math.max(400, rect.width)) * 100 });
      },
      end: saveLayout,
    });
    const resetOn = (id, key) => $(id).addEventListener("dblclick", () => {
      applyLayout({ [key]: DEFAULT_LAYOUT[key] });
      saveLayout();
    });
    resetOn("vResizeHandle", "vpHeight");
    resetOn("hSplitHandle", "leftPct");

    if (window.ResizeObserver) new ResizeObserver(redraw).observe($("viewportWrap"));
  }

  function initCamera() {
    const canvas = $("hexCanvas");
    let last = { x: 0, y: 0 };
    const mark = (e) => { last = { x: e.clientX, y: e.clientY }; };
    onDrag(canvas, {
      start: mark,
      move: (e) => {
        camera.yaw += (e.clientX - last.x) * 0.008;
        camera.pitch = clamp(camera.pitch + (e.clientY - last.y) * 0.008, -0.2, 1.35);
        mark(e);
        redraw();
      },
    });
    canvas.addEventListener("wheel", (e) => {
      e.preventDefault();
      camera.zoom = clamp(camera.zoom - e.deltaY * 0.0012, 0.25, 2.6);
      redraw();
    }, { passive: false });
    $("btnResetCam").addEventListener("click", () => {
      Object.assign(camera, { yaw: 0.58, pitch: 0.36, zoom: 1.0 });
      applyLayout(DEFAULT_LAYOUT);
      saveLayout();
    });
  }

  function prepareCanvas(canvas) {
    const rect = canvas.getBoundingClientRect();
    if (rect.width < 10 || rect.height < 10) return null;
    const dpr = window.devicePixelRatio || 1;
    const width = Math.round(rect.width * dpr);
    const height = Math.round(rect.height * dpr);
    if (canvas.width !== width) canvas.width = width;
    if (canvas.height !== height) canvas.height = height;
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, rect.width, rect.height);
    return { ctx, w: rect.width, h: rect.height };
  }

  function makeProjector(w, h) {
    const cy = Math.cos(camera.yaw), sy = Math.sin(camera.yaw);
    const cp = Math.cos(camera.pitch), sp = Math.sin(camera.pitch);
    const fov = Math.min(w, h) * 1.48 * camera.zoom;
    return ([x, y, z]) => {
      const zShift = z - 430;
      const y1 = x * sy + y * cy;
      const depth = 3000 + y1 * cp - zShift * sp;
      const scale = fov / Math.max(500, depth);
      return { x: w * 0.5 + (x * cy - y * sy) * scale, y: h * 0.55 - (y1 * sp + zShift * cp) * scale, depth };
    };
  }

  const midpoint = (a, b, t = 0.5) => a.map((v, i) => v + (b[i] - v) * t);
  const centroid = (points) => [0, 1, 2].map((axis) => points.reduce((sum, p) => sum + p[axis], 0) / points.length);

  // Platform +Y in world axes, matching R = Rz(yaw) · Ry(roll) · Rx(pitch) in the server's IK
  function forwardVector([roll, pitch, yaw]) {
    const [r, p, y] = [roll, pitch, yaw].map((deg) => (deg * Math.PI) / 180);
    return [
      Math.cos(y) * Math.sin(r) * Math.sin(p) - Math.sin(y) * Math.cos(p),
      Math.sin(y) * Math.sin(r) * Math.sin(p) + Math.cos(y) * Math.cos(p),
      Math.cos(r) * Math.sin(p),
    ];
  }

  function strokePath(ctx, points, color, width) {
    ctx.strokeStyle = color;
    ctx.lineWidth = width;
    ctx.beginPath();
    points.forEach((p, i) => (i === 0 ? ctx.moveTo(p.x, p.y) : ctx.lineTo(p.x, p.y)));
    ctx.stroke();
  }

  function fillPolygon(ctx, points, fill, stroke) {
    ctx.fillStyle = fill;
    ctx.strokeStyle = stroke;
    ctx.lineWidth = 2;
    ctx.beginPath();
    points.forEach((p, i) => (i === 0 ? ctx.moveTo(p.x, p.y) : ctx.lineTo(p.x, p.y)));
    ctx.closePath();
    ctx.fill();
    ctx.stroke();
  }

  function drawJoint(ctx, p) {
    ctx.fillStyle = "#e53935";
    ctx.beginPath();
    ctx.arc(p.x, p.y, 4.2, 0, Math.PI * 2);
    ctx.fill();
  }

  function drawGrid(ctx, project) {
    for (let g = -900; g <= 900; g += 225) {
      strokePath(ctx, [project([g, -900, 0]), project([g, 900, 0])], "rgba(255,255,255,0.045)", 1);
      strokePath(ctx, [project([-900, g, 0]), project([900, g, 0])], "rgba(255,255,255,0.045)", 1);
    }
  }

  function armItem(ctx, project, footA, footB) {
    const foot = midpoint(footA, footB);
    return {
      depth: project(midpoint([0, 0, 0], foot)).depth,
      draw: () => strokePath(ctx, [project([0, 0, 0]), project(foot)], "#2b3240", 10),
    };
  }

  function hubItem(ctx, project, lifted) {
    const corners = [[0, 175, 18], [152, -88, 18], [-152, -88, 18]].map(project);
    return {
      depth: project([0, 0, 18]).depth,
      draw: () => fillPolygon(ctx, corners, "#161a22", lifted ? "#f59e0b" : "#3a4252"),
    };
  }

  function legItem(ctx, project, i, foot, top) {
    const [a, b] = [project(foot), project(top)];
    const at = (t) => ({ x: a.x + (b.x - a.x) * t, y: a.y + (b.y - a.y) * t });
    return {
      depth: project(midpoint(foot, top)).depth,
      draw: () => {
        strokePath(ctx, [a, at(0.58)], "#1e232c", 9);
        strokePath(ctx, [at(0.58), b], "#cfd6e4", 3.2);
        strokePath(ctx, [at(0.52), at(0.58)], BOARD_COLORS[i], 4);
        drawJoint(ctx, a);
        drawJoint(ctx, b);
        ctx.fillStyle = BOARD_COLORS[i];
        ctx.font = "bold 11px ui-monospace, Menlo, monospace";
        ctx.fillText(`A${i + 1}`, a.x + 7, a.y + 4);
      },
    };
  }

  function platformItem(ctx, project, state) {
    const { plat_world: plat, rpy = [0, 0, 0] } = state.ik;
    const center = centroid(plat);
    const nose = forwardVector(rpy).map((v, i) => center[i] + v * 280);
    return {
      depth: project(center).depth,
      draw: () => {
        const fill = state.power_state === "ESTOPPED" ? "rgba(229, 57, 53, 0.22)" : "rgba(32, 38, 49, 0.78)";
        fillPolygon(ctx, plat.map(project), fill, state.power_state === "LIFTED" ? "#e5e7eb" : "#5a6478");
        const tip = project(nose);
        strokePath(ctx, [project(center), tip], "#e53935", 2.4);
        ctx.fillStyle = "#ff8a88";
        ctx.font = "bold 10px ui-monospace, Menlo, monospace";
        ctx.fillText("FWD (+Y)", tip.x + 6, tip.y + 3);
      },
    };
  }

  function drawHexapod(state) {
    if (document.hidden) return;
    const view = prepareCanvas($("hexCanvas"));
    if (!view) return;
    const { ctx, w, h } = view;
    const project = makeProjector(w, h);
    const { base_world: base, plat_world: plat } = state.ik;
    ctx.lineCap = "round";
    drawGrid(ctx, project);
    const items = [
      hubItem(ctx, project, state.power_state === "LIFTED"),
      ...[0, 2, 4].map((i) => armItem(ctx, project, base[i], base[i + 1])),
      ...base.map((foot, i) => legItem(ctx, project, i, foot, plat[i])),
      platformItem(ctx, project, state),
    ];
    items.sort((a, b) => b.depth - a.depth).forEach((item) => item.draw());
  }

  function redraw() {
    if (serverState) drawHexapod(serverState);
  }

  function drawSpinDial(data, live) {
    const view = prepareCanvas($("spinDial"));
    if (!view) return;
    const { ctx, w, h } = view;
    const cx = w / 2, cy = h / 2, r = 50;
    ctx.strokeStyle = "#262c38";
    ctx.lineWidth = 8;
    ctx.beginPath();
    ctx.arc(cx, cy, r, 0, Math.PI * 2);
    ctx.stroke();

    const cpr = data.cpr || 4096;
    const angle = (((data.shadow_count || 0) % cpr) / cpr) * Math.PI * 2 - Math.PI / 2;
    const tip = { x: cx + Math.cos(angle) * (r - 6), y: cy + Math.sin(angle) * (r - 6) };
    strokePath(ctx, [{ x: cx, y: cy }, tip], live ? "#10b981" : "#64748b", 4);
    drawJoint(ctx, { x: cx, y: cy });

    ctx.fillStyle = "#9ca3af";
    ctx.font = "10px ui-monospace, Menlo, monospace";
    ctx.textAlign = "center";
    ctx.fillText(live ? "LIVE" : "IDLE", cx, h - 6);
  }

  const isSim = (s) => s.transport === "sim";
  const heightUnverified = (s) => Boolean(s.startup_park_assumed) || !s.live_rig_down;
  const liftLocked = (s) => !isSim(s) && (heightUnverified(s) || !s.rig_down);
  // Travel only reaches the boards while armed, so a disarmed, parked edit is safe at any height
  const travelLocked = (s) => liftLocked(s) && (s.armed || s.power_state !== "PARKED");
  const descentRemaining = (s) => (isSim(s) ? s.park_remaining_s : s.rig_down_remaining_s);

  function transportLabel(s) {
    if (s.transport === "udp") return `OUT: UDP ${s.udp_target_ip}:${s.udp_port} ▾`;
    if (s.transport === "cdc") return `OUT: USB (${(s.cdc_port || "").split("/").pop()}) ▾`;
    return "OUT: SIM (NO RIG) ▾";
  }

  function armLabel(s) {
    if (isSim(s)) return ["", "SAFE (SIM)"];
    return s.armed ? ["armed", "ARMED · LIVE"] : ["warn", "DISARMED (CLICK TO ARM)"];
  }

  function estoppedLabel(s) {
    if (s.descent_timer_active) return `RIG: E-STOPPED (${formatSeconds(descentRemaining(s))})`;
    return !isSim(s) && heightUnverified(s) ? "RIG: E-STOPPED (HEIGHT UNKNOWN)" : "RIG: E-STOPPED";
  }

  const POWER_LABELS = {
    LIFTING: (s) => `RIG: LIFTING (${formatSeconds(s.lift_remaining_s)})`,
    LIFTED: () => "RIG: LIFTED (P3)",
    PARKING: (s) => `RIG: PARKING (${formatSeconds(descentRemaining(s))})`,
    PARKED: () => "RIG: PARKED (P2)",
    PAUSED: () => "RIG: FROZEN",
    ESTOPPED: estoppedLabel,
  };
  const POWER_CLASSES = { LIFTED: "ok", ESTOPPED: "danger" };

  function renderPills(s) {
    $("pillTransport").className = `pill pill-btn ${isSim(s) ? "warn" : "ok"}`;
    setText("pillTransportText", transportLabel(s));
    const [armClass, armText] = armLabel(s);
    $("btnArm").className = `pill pill-btn ${armClass}`;
    setText("btnArmText", armText);
    $("pillPower").className = `pill pill-power ${POWER_CLASSES[s.power_state] || "warn"}`;
    setText("pillPowerText", POWER_LABELS[s.power_state]?.(s) ?? `RIG: ${s.power_state}`);
  }

  const PAUSE_TITLES = {
    sim: "Freeze the simulated rig at its current setpoint",
    udp: "Freeze: stops the A-frame stream. Firmware holds height within 150 ms via charge_pump; no frame is sent.",
    cdc: "Freeze: sends P 1 over USB CDC and holds the current height",
  };

  function renderPowerButtons(s) {
    $("btnResume").disabled = s.power_state !== "PAUSED" || (!isSim(s) && !s.armed);
    $("btnPause").disabled = s.power_state !== "LIFTED";
    $("btnPause").title = PAUSE_TITLES[s.transport];
    // P3 from above center drives up (0x08010364), so the rig must be down first
    $("btnLift").disabled = liftLocked(s);
    $("tune_travel").disabled = travelLocked(s);
    $("btnTuneFull").disabled = travelLocked(s);
  }

  function heightMessage(s) {
    if (RAISED_STATES.has(s.power_state)) {
      return "Rig is raised or its height is unverified. Park (P2) and let it finish before the next lift, travel change, or calibration.";
    }
    if (s.descent_timer_active) return "Rig height is unverified while the descent runs.";
    const why = isSim(s) ? "The real rig's height is unverified, which blocks hardware lift and bench calibration but not simulation" : "Rig height is unverified";
    const how = "check by eye that all 6 actuators are fully down and the PSU has been on for at least 25 s, then confirm.";
    if (s.armed) return `${why}. Disarm, ${how}`;
    return `${why}: ${how} If the rig is still up, Park (P2) first. Disarming and confirming here is the standard unlock when the boards do not answer c8 over UDP.`;
  }

  function renderHeightBanner(s) {
    const show = Boolean(s.startup_park_assumed) || (!s.live_rig_down && !s.descent_timer_active);
    $("heightBanner").classList.toggle("active", show);
    if (!show) return;
    setText("heightMsg", heightMessage(s));
    setText("heightRemaining", `Time until down: ${formatSeconds(s.rig_down_remaining_s)}`);
    const blocked = s.armed || RAISED_STATES.has(s.power_state) || Boolean(s.descent_timer_active);
    $("btnConfirmParked").disabled = blocked;
  }

  function* leaves(node, path = []) {
    for (const [key, value] of Object.entries(node || {})) {
      const nested = value !== null && typeof value === "object" && !Array.isArray(value);
      if (nested) yield* leaves(value, [...path, key]);
      else yield { path, key, value };
    }
  }

  function splitParsed(s) {
    const { boards = {}, ...latest } = s.last_parsed || {};
    return { boards, latest };
  }

  function configWarnings(s) {
    const { boards, latest } = splitParsed(s);
    const lists = [...leaves(boards)].filter((leaf) => leaf.key === "warnings" && Array.isArray(leaf.value));
    if (lists.length === 0) return latest.config_dump?.warnings || [];
    return lists.flatMap(({ path, value }) => value.map((w) => `Board ${path[0]}: ${w}`));
  }

  function renderWarnings(s) {
    const warnings = [...new Set([...(s.warnings || []), ...configWarnings(s)])];
    $("warningsBar").classList.toggle("active", warnings.length > 0);
    setText("warningsBar", warnings.length ? `⚠ ${warnings.join("  |  ")}` : "");
  }

  function renderBenchLocks(s) {
    const locked = !isSim(s) && !(s.detached_bench_mode && s.armed);
    $("chkBenchMode").checked = Boolean(s.detached_bench_mode);
    $("axisSliders").classList.toggle("bench-locked", locked);
    for (const i of axisNumbers) $(`rawAx_${i}`).disabled = locked;
    document.querySelector('.wave-btn[data-wave="axis_sweep"]').disabled = locked;
    $("btnSendX").disabled = locked || s.transport === "udp";
  }

  function renderStreamAndWave(s) {
    $("chkStream").checked = Boolean(streamDraft.resolve(Boolean(s.streaming)));
    setText("lblHz", String(Math.round(s.stream_hz)));
    const mode = waveDraft.resolve(s.wave.mode);
    document.querySelectorAll(".wave-btn").forEach((b) => b.classList.toggle("btn-primary", b.dataset.wave === mode));
  }

  function renderForms(s) {
    const { running } = s.proxy;
    for (const id of Object.keys(PROXY_FIELDS)) {
      if (running) touchedFields.delete(id);
      $(id).disabled = running;
    }
    $("btnProxyStart").disabled = running;
    $("btnProxyStop").disabled = !running;
    syncForm(TRANSPORT_FIELDS, s);
    syncForm(PROXY_FIELDS, s);
  }

  function renderProxyStats(s) {
    const p = s.proxy;
    if (!p.running) {
      setText("pxStats", "Proxy stopped.");
      return;
    }
    const from = p.allow_source_ip ? `only ${p.allow_source_ip}` : "any sender";
    setText("pxStats",
      `LISTENING ${p.bind_host || "address unknown"}:${p.listen_port} | from ${from} | pkts=${p.packets} | scale=${Math.round(p.scale * 100)}% | fwd=${p.forward ? "LIVE" : "VIEW-ONLY"}\n` +
      `Last: ${p.last_frame || "(waiting for FlyPT Mover)"}\nStop the proxy to change its settings.`);
  }

  function envelopeWarning(ik) {
    if (ik.feasible === false) return `NOT A REACHABLE POSE (FIT OFF BY ${Number.isFinite(ik.residual_mm) ? ik.residual_mm.toFixed(1) : "?"} mm)`;
    return ik.clamped ? "ENVELOPE CLAMPED (U-JOINT / STROKE)" : "";
  }

  function renderViewport(s) {
    drawHexapod(s);
    const warning = envelopeWarning(s.ik);
    $("clampBanner").classList.toggle("active", warning !== "");
    setText("clampBanner", warning);
    const p = s.pose;
    setText("hudPose",
      `Surge ${p.surge.toFixed(0)} · Sway ${p.sway.toFixed(0)} · Heave ${p.heave.toFixed(0)} mm | ` +
      `Roll ${p.roll.toFixed(1)} · Pitch ${p.pitch.toFixed(1)} · Yaw ${p.yaw.toFixed(1)} deg${s.axis_override ? " (axis override active)" : ""}`);
  }

  function renderAxes(s) {
    for (const i of axisNumbers) {
      const pct = (s.axes_u16[i] / 65535) * 100;
      setText(`axU16_${i}`, `${s.axes_u16[i]} (${pct.toFixed(0)}%)`);
      $(`axBar_${i}`).style.width = `${pct.toFixed(1)}%`;
      setText(`axMm_${i}`, `${s.ik.lengths_mm[i].toFixed(1)} mm`);
    }
  }

  function renderSliders(s) {
    sliders.forEach((sync) => sync(s));
  }

  function spinStatus(spin, data) {
    if (data.error) return `ERROR: ${data.error}`;
    if (!spin.running) return data.status === "live" ? "Stopped. Showing the last reading." : "Idle.";
    const where = `Board ${spin.board} ${spin.axis}`;
    return data.status === "live" ? `LIVE · ${where} · serial ${data.serial}` : `Connecting to ${where}...`;
  }

  function spinReadings(d) {
    if (d.shadow_count === undefined) return {};
    const signedDelta = `${d.delta_counts >= 0 ? "+" : ""}${d.delta_counts}`;
    return {
      spCount: `${d.shadow_count} (Δ ${signedDelta})`,
      spRevs: `${d.revs} rev`,
      spIdx: `${d.index_found ? "YES" : "no"} / ${d.is_ready ? "YES" : "no"}`,
      spErr: `${d.err} / ${d.enc_err}`,
      spState: `${d.state} ${AXIS_STATES[d.state] || ""}`.trim(),
      spVbus: `${d.vbus} V`,
    };
  }

  function renderSpin(s) {
    const data = s.spin.data || {};
    drawSpinDial(data, s.spin.running && data.status === "live");
    const readings = spinReadings(data);
    for (const id of ["spCount", "spRevs", "spIdx", "spErr", "spState", "spVbus"]) setText(id, readings[id] ?? NO_VALUE);
    $("spinStatus").classList.toggle("bad", Boolean(data.error));
    setText("spinStatus", spinStatus(s.spin, data));

    const missing = s.legacy_odrive_available === false;
    $("legacyStatus").classList.toggle("bad", missing);
    setText("legacyStatus", missing
      ? "Legacy odrive 0.4.12 Python environment not found: spin monitor and calibration are unavailable."
      : "Legacy odrive 0.4.12 Python environment: found.");
    $("btnSpinStart").disabled = missing || s.calibration.running;
    $("btnSpinStop").disabled = !s.spin.running;
    $("btnRunCal").disabled = missing || s.calibration.running;
  }

  function calibrationSummary({ running, result }) {
    if (running) return ["", "RUNNING: motor is energized. E-STOP aborts it."];
    if (!result) return ["", "No calibration run yet."];
    if (!result.ok) return ["bad", `FAILED${result.exit_code === undefined ? "" : ` (exit code ${result.exit_code})`}. See the log below.`];
    const values = `R=${Number(result.R).toFixed(5)} Ω, L=${Number(result.L_uH).toFixed(2)} µH, offset=${result.offset}`;
    return ["good", `PASSED: ${values}, startup ${result.startup_enabled ? "enabled" : "off"}. Saved.`];
  }

  // Rewrites a log only when it changed and nobody is selecting text in it. Follows the end only if already there.
  const renderedLogs = new Map();
  function renderLog(id, content, write) {
    const el = $(id);
    const selection = window.getSelection?.();
    const selecting = selection && !selection.isCollapsed && el.contains(selection.anchorNode);
    if (selecting || renderedLogs.get(id) === content) return;
    const atEnd = el.scrollTop + el.clientHeight >= el.scrollHeight - 24;
    write(el, content);
    renderedLogs.set(id, content);
    if (atEnd) el.scrollTop = el.scrollHeight;
  }
  const writeText = (el, text) => { el.textContent = text; };
  const writeHtml = (el, html) => { el.innerHTML = html; };

  function renderCalibration(s) {
    const [tone, summary] = calibrationSummary(s.calibration);
    $("calResult").className = `status-line ${tone}`;
    setText("calResult", summary);
    if (s.calibration.log?.length) renderLog("calLog", s.calibration.log.join("\n"), writeText);
  }

  const DECODED_FIELDS = {
    serial_hex: ["Serial", ""],
    drive_id: ["drive_id", ""],
    pole_pairs: ["Pole Pairs", ""],
    cpr: ["CPR", ""],
    use_index: ["Use Index", ""],
    pitch_mm: ["Pitch", " mm"],
    stroke_mm: ["Stroke", " mm"],
    current_peak_a: ["Peak I", " A"],
    current_lim_tolerance: ["I Tolerance", "×"],
    ov_trip_v: ["OV Trip", " V"],
    encoder_pre_calibrated: ["Encoder Pre-Cal", ""],
    motor_pre_calibrated: ["Motor Pre-Cal", ""],
    vbus_v: ["Vbus", " V"],
    iq_a: ["Iq", " A"],
    ibus_total_a: ["Ibus", " A"],
    inv_temp_c: ["Inv Temp", " °C"],
    pos_est: ["Pos", ""],
    vel_est: ["Vel", ""],
  };

  function boardPrefix(path) {
    const axis = path.find((part, i) => i > 0 && /^[01]$/.test(part));
    return `${path[0]}${axis === undefined ? "" : ` ax${axis}`} · `;
  }

  function decodedTiles(tree, prefixFor) {
    return [...leaves(tree)]
      .filter((leaf) => Object.hasOwn(DECODED_FIELDS, leaf.key))
      .map(({ path, key, value }) => {
        const [label, unit] = DECODED_FIELDS[key];
        const shown = value === null ? NO_VALUE : `${value}${unit}`;
        return `<div class="kv"><div class="k">${escapeHtml(prefixFor(path) + label)}</div><div class="v">${escapeHtml(shown)}</div></div>`;
      });
  }

  function renderDecodedConfig(s) {
    const { boards, latest } = splitParsed(s);
    const tiles = [...decodedTiles(latest, () => ""), ...decodedTiles(boards, boardPrefix)];
    renderLog("decodedCfg", tiles.join(""), writeHtml);
  }

  function renderWireLog(s) {
    const lines = (s.wire_log || []).map((e) => {
      const time = new Date(e.ts * 1000).toTimeString().slice(0, 8);
      const dir = escapeHtml(e.dir);
      return `<div class="log-line"><span class="log-ts">${time}</span><span class="log-dir ${dir}">${dir}</span><span>${escapeHtml(e.data)}</span></div>`;
    });
    renderLog("wireLog", lines.join(""), writeHtml);
  }

  const RENDERERS = [
    renderPills, renderPowerButtons, renderHeightBanner, renderWarnings, renderBenchLocks, renderStreamAndWave, renderForms,
    renderProxyStats, renderSliders, renderViewport, renderAxes, renderSpin, renderCalibration, renderDecodedConfig, renderWireLog,
  ];

  // One broken panel must not freeze the others, and must not go unnoticed
  function renderState(s) {
    serverState = s;
    link.renderError = "";
    for (const render of RENDERERS) {
      try {
        render(s);
      } catch (err) {
        link.renderError = `${render.name}: ${err.message}`;
        console.error("Render error:", render.name, err);
      }
    }
  }

  async function zeroPose(fromHotkey) {
    const lifted = !telemetryFresh() || serverState.power_state === "LIFTED";
    if (fromHotkey && isArmedLive() && lifted) {
      const ok = await confirmModal("Zero 6-DOF Pose?", "Return the ARMED & LIFTED rig to center (0, 0, 0)?", "Zero Pose");
      if (!ok) return;
    }
    cancelMotionPosts();
    document.activeElement?.blur?.();
    pushUndo();
    await sendWave({ mode: "off" });
    await postPose({ surge: 0, sway: 0, heave: 0, roll: 0, pitch: 0, yaw: 0 });
  }

  function requireTelemetry(action) {
    if (serverState) return true;
    showToast(`No telemetry yet: ${action} needs to know the rig state.`);
    return false;
  }

  async function toggleArm() {
    if (!requireTelemetry("Arm")) return;
    if (isSim(serverState)) {
      switchTab("transport");
      showToast("Currently in Simulation mode. Switch transport to UDP or USB CDC in Tab 4 to arm hardware.");
      return;
    }
    if (serverState.armed) {
      api("/api/safety", { armed: false });
      return;
    }
    const ok = await confirmModal(
      `ARM REAL HARDWARE (${serverState.transport.toUpperCase()})?`,
      "This enables live motion output to the Dragonfly rig.\nConfirm the area is clear and a physical AC mains cutoff is within reach.",
      "ARM HARDWARE"
    );
    if (ok) api("/api/safety", { armed: true });
  }

  async function confirmParked() {
    const ok = await confirmModal(
      "Is the Rig Fully Down?",
      "Look at the rig, not this screen. Confirm:\n• All 6 actuators are at their bottom stops\n• The PSU has been on for at least 25 s (boot homing finished)\n\nThis unlocks P3 Lift, travel changes, and calibration. P3 from a raised rig drives UP into the stops.",
      "Rig Is Down"
    );
    if (ok) api("/api/safety", { confirm_parked: true });
  }

  async function setBenchMode(e) {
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
    const reply = await api("/api/safety", { detached_bench_mode: wantOn });
    if (reply.ok === false) e.target.checked = Boolean(serverState?.detached_bench_mode);
  }

  async function lift() {
    if (!requireTelemetry("P3 Lift")) return;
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
  }

  async function resume() {
    if (isLiveHardware()) {
      const ok = await confirmModal("Resume Motion?", "Resume live motion output on REAL HARDWARE at the currently held setpoint?", "Resume");
      if (!ok) return;
    }
    api("/api/power", { action: "resume" });
  }

  async function startWave(mode) {
    if (mode !== "off" && serverState?.power_state !== "LIFTED") {
      if (isLiveHardware()) {
        showToast("Rig must be LIFTED (P3 complete) before starting a wave.");
        return;
      }
      const lifted = await api("/api/power", { action: "lift" });
      if (lifted.ok === false) return;
    }
    sendWave({ mode, amplitude: Number($("waveAmp").value) / 100, freq_hz: Number($("waveFreq").value) / 100 });
  }

  function applySafeTuning() {
    document.activeElement?.blur?.();
    pushUndo();
    const payload = { vel_limit: 100, accel: 40, gain: 50, response: 50, rpm_gain: 0 };
    if (serverState && !travelLocked(serverState)) payload.travel = 100;
    api("/api/tuning", payload);
  }

  async function applyFullTuning() {
    if (isLiveHardware()) {
      const ok = await confirmModal(
        "Set Tuning to 100% Accel, Gain, Response & Travel?",
        "Accel = 100%, Gain = 100%, Response = 100%, Travel = 100% (513 mm).\nVel Limit stays at 100% (750 mm/s) and RPM Vib Gain keeps its current value.\nOnly use on a parked, fully verified, clear rig!",
        "Set 100% Full"
      );
      if (!ok) return;
    }
    pushUndo();
    api("/api/tuning", { vel_limit: 100, accel: 100, gain: 100, response: 100, travel: 100 });
  }

  async function sendBenchMove() {
    const motor = Number($("xMotor").value);
    const pos = readNumber("xPos", "Position");
    if (pos === null) return;
    const speed = readNumber("xSpeed", "Speed (RPM)");
    if (speed === null) return;
    if (isLiveHardware()) {
      const ok = await confirmModal(
        "Send Single-Motor Bench Move?",
        `Command: x ${motor} ${pos} ${speed}\nConfirm this actuator is MECHANICALLY DETACHED from the platform!`,
        "Send x Move"
      );
      if (!ok) return;
    }
    api("/api/test_move", { motor, pos, speed });
  }

  function calibrationBlocker() {
    if (heightUnverified(serverState)) return "Rig height is unverified. Park (P2), then use Confirm Rig Parked at the top of the page.";
    if (!serverState.detached_bench_mode) return "Enable Detached Bench Mode in Tab 1 first.";
    if (!$("chkCalSafe").checked) return "Tick the safety check in Step 2 first.";
    return null;
  }

  async function runCalibration() {
    if (!requireTelemetry("Calibration")) return;
    const blocker = calibrationBlocker();
    if (blocker) {
      showToast(`Calibration blocked: ${blocker}`);
      return;
    }
    const board = $("calBoard").value;
    const axis = $("calAxis").value;
    const ok = await confirmModal(
      `RUN LIVE 36A MOTOR CALIBRATION (Board ${board} ${axis})?`,
      "This PHYSICALLY SPINS THE MOTOR SHAFT over Fibre USB even in Simulation mode!\n\nConfirm the actuator is detached, horizontal, extended >= 10 cm, and clear.",
      "Run 36A Calibration"
    );
    if (!ok) return;
    await api("/api/calibration/run", {
      board,
      axis,
      enable_startup: $("chkCalStartup").checked,
      confirmed_safe: $("chkCalSafe").checked,
    });
    $("chkCalSafe").checked = false;
  }

  function applyTransport() {
    const port = readNumber("trUdpPort", "UDP target port", true);
    if (port === null) return;
    submitForm(TRANSPORT_FIELDS, "/api/transport", {
      mode: $("trMode").value,
      udp_target_ip: $("trUdpIp").value.trim(),
      udp_port: port,
      udp_bind_ip: $("trUdpBind").value,
      cdc_port: $("trCdcPort").value,
    });
  }

  function startProxy() {
    const port = readNumber("pxPort", "Listen UDP port", true);
    if (port === null) return;
    const bindHost = $("pxBind").value;
    const allowed = $("pxAllowSrc").value.trim();
    const loopback = bindHost === LOOPBACK;
    if (!loopback && !isIpv4(allowed)) {
      showToast(`Listening on ${bindHost} needs the FlyPT PC's IPv4 address as the allowed sender.`);
      return;
    }
    submitForm(PROXY_FIELDS, "/api/proxy", {
      enabled: true,
      listen_port: port,
      bind_host: bindHost,
      allow_source_ip: loopback ? null : allowed,
      forward: $("chkPxForward").checked,
      scale: Number($("pxScale").value) / 100,
    });
  }

  async function sendRawCommand() {
    const input = $("rawCmd");
    const cmd = input.value.trim();
    if (!cmd) return;
    const reply = await api("/api/query", { cmd });
    if (reply.ok !== false && input.value.trim() === cmd) input.value = "";
  }

  const onClick = (id, handler) => $(id).addEventListener("click", handler);

  function wireSafety() {
    window.addEventListener("keydown", onKeydown, true);
    window.addEventListener("keyup", onKeyup, true);
    document.addEventListener("visibilitychange", () => { if (document.visibilityState === "hidden") stopBrowserMotion(); });
    window.addEventListener("pagehide", stopBrowserMotion);

    onClick("btnEstop", fireEstop);
    onClick("btnAlarmRetry", fireEstop);
    onClick("btnDismissAlarm", () => $("estopFailBanner").classList.remove("active"));
    onClick("btnArm", toggleArm);
    onClick("btnConfirmParked", confirmParked);
    onClick("btnLift", lift);
    onClick("btnPark", firePark);
    onClick("btnPause", () => api("/api/power", { action: "pause" }));
    onClick("btnResume", resume);
    $("chkBenchMode").addEventListener("change", setBenchMode);
  }

  function wireNavigation() {
    onClick("btnConfirmCancel", () => closeConfirmModal(false));
    onClick("btnConfirmOk", () => closeConfirmModal(true));
    onClick("confirmModal", (e) => { if (e.target === $("confirmModal")) closeConfirmModal(false); });
    onClick("btnHelp", () => toggleHelp(true));
    onClick("btnCloseHelp", () => toggleHelp(false));
    onClick("helpModal", (e) => { if (e.target === $("helpModal")) toggleHelp(false); });
    onClick("tabBar", (e) => {
      const tab = e.target.closest(".tab");
      if (tab) switchTab(tab.dataset.tab);
    });
    $("tabBar").addEventListener("keydown", moveTabFocus);
    onClick("pillTransport", () => switchTab("transport"));
  }

  function wireMotionTabs() {
    onClick("btnZeroPose", () => zeroPose(false));
    $("chkStream").addEventListener("change", (e) => {
      const streaming = e.target.checked;
      streamDraft.send(streaming, api("/api/pose", { streaming }));
    });
    document.querySelectorAll(".wave-btn").forEach((b) => b.addEventListener("click", () => startWave(b.dataset.wave)));
    onClick("btnTuneSafe", applySafeTuning);
    onClick("btnTuneFull", applyFullTuning);
    onClick("btnSendX", sendBenchMove);
  }

  function wireCalibration() {
    for (const id of ["calBoard", "calAxis"]) $(id).addEventListener("change", () => { $("chkCalSafe").checked = false; });
    onClick("btnSpinStart", () => api("/api/calibration/spin", { enabled: true, board: $("calBoard").value, axis: $("calAxis").value }));
    onClick("btnSpinStop", () => api("/api/calibration/spin", { enabled: false }));
    onClick("btnRunCal", runCalibration);
  }

  function wireTransportAndConsole() {
    for (const id of [...Object.keys(TRANSPORT_FIELDS), ...Object.keys(PROXY_FIELDS)]) {
      for (const type of ["input", "change"]) {
        $(id).addEventListener(type, () => {
          touchedFields.add(id);
          renderProxyHints();
        });
      }
    }
    $("trUdpBind").addEventListener("change", () => { nicChosen = true; });
    onClick("btnApplyTransport", applyTransport);
    onClick("btnRefreshHw", refreshHardware);
    onClick("btnProxyStart", startProxy);
    onClick("btnProxyStop", () => api("/api/proxy", { enabled: false }));
    onClick("btnExport", exportPreset);
    onClick("btnImport", () => $("fileImport").click());
    $("fileImport").addEventListener("change", (e) => {
      const file = e.target.files?.[0];
      e.target.value = "";
      if (file) importPreset(file);
    });
    document.querySelectorAll("[data-query]").forEach((b) => {
      b.addEventListener("click", () => api("/api/query", { cmd: b.dataset.query }));
    });
    onClick("btnSendRaw", sendRawCommand);
    $("rawCmd").addEventListener("keydown", (e) => { if (e.key === "Enter") sendRawCommand(); });
  }

  // E-STOP first: if any later step throws, Space / Esc and the button still work
  wireSafety();
  buildControls();
  bindSliders();
  trackRangeEditing();
  initResizers();
  initCamera();
  renderShortcutsModal();
  wireNavigation();
  wireMotionTabs();
  wireCalibration();
  wireTransportAndConsole();
  renderLink();
  startHeartbeatWorker();
  connectSSE();
  refreshHardware();
})();
