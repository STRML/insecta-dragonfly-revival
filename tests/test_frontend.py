"""Runs the real gui/app.js against the page and state that a real gui/server.py serves. No hardware, no npm.

Each test hands one scenario to Node, which executes app.js in a `vm` context over a DOM built from index.html. Time is
simulated, so a 12 s timeout costs nothing. The harness itself fails a scenario on a page error, on a panel that throws
while rendering, on a lookup of an element that does not exist, and on a non-finite canvas coordinate.
"""
from __future__ import annotations

import http.client
import json
import random
import re
import shutil
import socket
import subprocess
import sys
import time
import unittest
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for entry in (ROOT, ROOT / "tests"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

import hw_guard  # noqa: E402

hw_guard.install()

from gui import kinematics  # noqa: E402

GUI = ROOT / "gui"
NODE = shutil.which("node")

HARNESS = r"""
"use strict";
const vm = require("node:vm");
const assert = require("node:assert/strict");
const { html, app, state: baseState, scenario, data } = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
const clone = (v) => JSON.parse(JSON.stringify(v));
const pageErrors = [];
const missingIds = new Set();

const clock = { now: 1_800_000_000_000, timers: new Map(), nextId: 1 };
const addTimer = (fn, delay, every) => {
  const id = clock.nextId++;
  clock.timers.set(id, { id, at: clock.now + Math.max(0, delay || 0), fn, every });
  return id;
};
const setTimer = (fn, delay) => addTimer(fn, delay, null);
const setRepeat = (fn, delay) => addTimer(fn, delay, Math.max(1, delay || 0));
const clearTimer = (id) => { clock.timers.delete(id); };
const settle = () => new Promise((resolve) => setImmediate(resolve));
async function advance(ms) {
  const end = clock.now + ms;
  for (;;) {
    await settle();
    const due = [...clock.timers.values()].filter((t) => t.at <= end).sort((a, b) => a.at - b.at || a.id - b.id)[0];
    if (!due) break;
    clock.now = Math.max(clock.now, due.at);
    if (due.every === null) clock.timers.delete(due.id);
    else due.at += due.every;
    guarded(due.fn);
  }
  clock.now = end;
}
function guarded(fn, ...args) {
  try { return fn(...args); } catch (err) { pageErrors.push(err.stack); return undefined; }
}
process.on("unhandledRejection", (err) => pageErrors.push(err?.stack || String(err)));

class Target {
  listeners = [];
  addEventListener(type, fn, opts) {
    this.listeners.push({ type, fn, capture: opts === true || Boolean(opts?.capture) });
  }
}
function dispatch(target, type, init = {}, bubbles = true) {
  const ev = {
    type, target, defaultPrevented: false, stopped: false, repeat: false,
    metaKey: false, ctrlKey: false, altKey: false, shiftKey: false, ...init,
    preventDefault() { this.defaultPrevented = true; },
    stopPropagation() { this.stopped = true; },
  };
  const above = [];
  if (target !== window) {
    for (let n = target.parent; n; n = n.parent) above.push(n);
    if (target !== document) above.push(document);
    above.push(window);
  }
  const fire = (node, wanted) => {
    for (const l of [...node.listeners]) if (l.type === type && wanted(l)) guarded(l.fn, ev);
  };
  for (const node of [...above].reverse()) { if (!ev.stopped) fire(node, (l) => l.capture); }
  if (!ev.stopped) fire(target, () => true);
  if (bubbles) for (const node of above) { if (!ev.stopped) fire(node, (l) => !l.capture); }
  return ev;
}

const ENTITIES = { amp: "&", lt: "<", gt: ">", quot: '"', ge: "\u2265", middot: "\u00b7", times: "\u00d7" };
const decode = (s) => s.replace(/&(?:#(\d+)|(\w+));/g, (all, code, name) => {
  if (code) return String.fromCodePoint(Number(code));
  if (!(name in ENTITIES)) throw new Error(`Unknown entity ${all}`);
  return ENTITIES[name];
});

const CANVAS_METHODS = new Set(["setTransform", "clearRect", "beginPath", "moveTo", "lineTo", "closePath", "stroke", "fill", "arc", "fillText"]);
function recordingContext(ops) {
  return new Proxy({}, {
    get(props, key) {
      if (key in props) return props[key];
      if (!CANVAS_METHODS.has(key)) throw new TypeError(`ctx.${String(key)} is not a function`);
      return (...args) => {
        if (args.some((a) => typeof a === "number" && !Number.isFinite(a))) throw new Error(`ctx.${key}(${args}) is not finite`);
        ops.push([key, ...args]);
      };
    },
  });
}

let byId = null; // Rebuilt after the tree changes
class Text {
  constructor(text) { this.textContent = text; }
}
class Element extends Target {
  attrs = {};
  nodes = [];
  parent = null;
  scrollTop = 0;
  clientHeight = 100;
  scrollHeight = 100;
  style = { setProperty(name, value) { this[name] = value; } };
  drawn = [];

  constructor(tag) { super(); this.tagName = tag.toUpperCase(); }

  get children() { return this.nodes.filter((n) => n instanceof Element); }
  get options() { return this.children; }
  get textContent() { return this.nodes.map((n) => n.textContent).join(""); }
  set textContent(text) { this.empty(); this.nodes.push(new Text(String(text))); }
  empty() {
    if (this.children.length) byId = null;
    this.nodes = [];
  }
  set innerHTML(markup) {
    this.empty();
    this.picked = undefined;
    parseInto(this, markup);
  }
  appendChild(child) { child.remove(); child.parent = this; this.nodes.push(child); byId = null; return child; }
  remove() {
    byId = null;
    if (this.parent) this.parent.nodes = this.parent.nodes.filter((n) => n !== this);
    this.parent = null;
  }
  *descendants() { for (const c of this.children) { yield c; yield* c.descendants(); } }
  contains(other) { for (let n = other; n; n = n.parent) if (n === this) return true; return false; }
  matches(selector) { return parseSelector(selector).some((test) => test(this)); }
  closest(selector) { for (let n = this; n; n = n.parent) if (n.matches(selector)) return n; return null; }
  querySelectorAll(selector) {
    const tests = parseSelector(selector);
    return [...this.descendants()].filter((el) => tests.some((test) => test(el)));
  }
  getAttribute(name) { return this.attrs[name] ?? null; }
  setAttribute(name, value) { this.attrs[name] = String(value); }

  get type() { return this.attrs.type ?? { INPUT: "text", BUTTON: "submit" }[this.tagName] ?? ""; }
  get disabled() { return "disabled" in this.attrs; }
  set disabled(on) { if (on) this.attrs.disabled = ""; else delete this.attrs.disabled; }
  get checked() { return this.ticked ?? "checked" in this.attrs; }
  set checked(on) { this.ticked = Boolean(on); }
  get className() { return this.attrs.class ?? ""; }
  set className(names) { this.attrs.class = String(names); }
  get classList() {
    const names = () => new Set(this.className.split(/\s+/).filter(Boolean));
    const edit = (change) => { const set = names(); change(set); this.className = [...set].join(" "); };
    return {
      contains: (name) => names().has(name),
      add: (name) => edit((set) => set.add(name)),
      remove: (name) => edit((set) => set.delete(name)),
      toggle: (name, on = !names().has(name)) => edit((set) => (on ? set.add(name) : set.delete(name))),
    };
  }
  get dataset() {
    return Object.fromEntries(Object.entries(this.attrs).filter(([k]) => k.startsWith("data-")).map(([k, v]) => [k.slice(5), v]));
  }
  get selected() {
    if (this.picked !== undefined) return this.options.includes(this.picked) ? this.picked : null;
    return this.options.find((o) => "selected" in o.attrs) ?? this.options[0] ?? null;
  }
  get value() {
    if (this.tagName === "SELECT") return this.selected?.value ?? "";
    if (this.tagName === "OPTION") return this.attrs.value ?? this.textContent;
    return this.typed ?? this.sanitize(this.attrs.value ?? "");
  }
  set value(v) {
    if (this.tagName === "SELECT") this.picked = this.options.find((o) => o.value === String(v)) ?? null;
    else if (this.tagName === "OPTION") this.attrs.value = String(v);
    else this.typed = this.sanitize(String(v));
  }
  // Browsers clamp a range input to its limits and step, and blank a number input that is not a number
  sanitize(text) {
    if (this.type === "number") return text.trim() !== "" && Number.isFinite(Number(text)) ? text : "";
    if (this.type !== "range") return text;
    const [min, max, step] = [this.min || 0, this.max || 100, this.step || 1].map(Number);
    const wanted = Number.isFinite(Number(text)) && text !== "" ? Number(text) : (min + max) / 2;
    const steps = Math.min(Math.round((wanted - min) / step), Math.floor((max - min) / step + 1e-9));
    return String(Number((min + Math.max(0, steps) * step).toFixed(9)));
  }

  focus() {
    if (this.disabled || document.activeElement === this) return;
    document.activeElement.blur();
    document.activeElement = this;
  }
  blur() {
    if (document.activeElement !== this || this === document.body) return;
    document.activeElement = document.body;
    dispatch(this, "blur", {}, false);
  }
  click() {
    if (this.disabled) return;
    if (this.type === "checkbox") this.checked = !this.checked;
    dispatch(this, "click");
    if (this.type === "checkbox") { dispatch(this, "input"); dispatch(this, "change"); }
  }
  setPointerCapture() {}
  getBoundingClientRect() { return { left: 0, top: 0, width: 640, height: 400, right: 640, bottom: 400 }; }
  getContext() { return (this.ctx ??= recordingContext(this.drawn)); }
}
for (const name of ["id", "min", "max", "step", "title", "href", "download", "content"]) {
  Object.defineProperty(Element.prototype, name, {
    get() { return this.attrs[name] ?? ""; },
    set(v) { this.attrs[name] = String(v); },
  });
}
Object.defineProperty(Element.prototype, "tabIndex", {
  get() { return Number(this.attrs.tabindex ?? -1); },
  set(v) { this.attrs.tabindex = String(v); },
});

function parseSelector(selector) {
  return selector.split(",").map((part) => {
    const checks = [];
    const rest = part.trim().replace(/^([a-z]\w*)|\.([\w-]+)|\[([\w-]+)(?:="([^"]*)")?\]/g, (_all, tag, cls, attr, want) => {
      if (tag) checks.push((el) => el.tagName === tag.toUpperCase());
      else if (cls) checks.push((el) => el.classList.contains(cls));
      else checks.push((el) => attr in el.attrs && (want === undefined || el.attrs[attr] === want));
      return "";
    });
    if (rest || checks.length === 0) throw new Error(`Harness does not support selector ${selector}`);
    return (el) => checks.every((check) => check(el));
  });
}

const VOID_TAGS = new Set(["br", "img", "input", "link", "meta"]);
const TOKENS = /<!--[\s\S]*?-->|<!DOCTYPE[^>]*>|<\/([a-z][\w-]*)\s*>|<([a-z][\w-]*)((?:"[^"]*"|'[^']*'|[^"'>])*)>|[^<]+|</gi;
function parseInto(root, markup) {
  let at = root;
  for (const [token, closing, opening, attrs] of markup.matchAll(TOKENS)) {
    if (token.startsWith("<!")) continue;
    if (closing) {
      if (at === root || at.tagName !== closing.toUpperCase()) throw new Error(`Unexpected ${token} inside <${at.tagName}>`);
      at = at.parent;
    } else if (opening) {
      const el = new Element(opening);
      for (const [, name, quoted, single, bare] of attrs.matchAll(/([^\s=>"'\/]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?/g)) {
        el.attrs[name.toLowerCase()] = decode(quoted ?? single ?? bare ?? "");
      }
      at.appendChild(el);
      if (!VOID_TAGS.has(opening.toLowerCase())) at = el;
    } else {
      at.nodes.push(new Text(decode(token)));
    }
  }
  if (at !== root) throw new Error(`Unclosed <${at.tagName}>`);
}

const document = new Target();
const tree = new Element("#document");
parseInto(tree, html);
Object.assign(document, {
  documentElement: tree.children[0],
  body: tree.querySelectorAll("body")[0],
  hidden: false,
  visibilityState: "visible",
  createElement: (tag) => new Element(tag),
  querySelectorAll: (selector) => tree.querySelectorAll(selector),
  querySelector: (selector) => tree.querySelectorAll(selector)[0] ?? null,
  getElementById(id) {
    byId ??= new Map([...tree.descendants()].reverse().map((el) => [el.attrs.id, el]));
    if (!byId.has(id)) missingIds.add(id);
    return byId.get(id) ?? null;
  },
});
document.documentElement.parent = null;
document.activeElement = document.body;

const h = {
  state: clone(baseState),
  replies: {},
  requests: [],
  heartbeats: 0,
  sources: [],
  feeding: true,
  sseStatus: 200,
  selection: null,
  storage: new Map(),
  pageErrors,
};

const DISCOVERED = {
  cdc_ports: ["/dev/cu.usbmodemFAKE1"],
  interfaces: [{ iface: "en0", ip: "192.0.2.5" }, { iface: "en6", ip: "169.254.9.9" }, { iface: "bridge100", ip: "10.211.55.2" }],
};
function defaultReply(path) {
  if (path === "/api/events") return { status: h.sseStatus };
  return { body: path === "/api/discover" ? DISCOVERED : { ok: true } };
}
// A reply is "hang", "refuse", or { status, body, delay, stall }. `stall` sends the headers and never the body.
function fetchStub(path, opts = {}) {
  const entry = { path, body: opts.body ? JSON.parse(opts.body) : null, headers: opts.headers ?? {}, keepalive: Boolean(opts.keepalive), aborted: false };
  if (path === "/api/heartbeat") h.heartbeats += 1;
  else h.requests.push(entry);
  const planned = h.replies[path] ?? defaultReply(path);
  const reply = typeof planned === "function" ? planned(entry) : planned;
  let finished = false;
  const orAbort = (start) => new Promise((resolve, reject) => {
    opts.signal?.addEventListener("abort", () => {
      if (finished) return;
      entry.aborted = true;
      reject(new DOMException("This operation was aborted", "AbortError"));
    });
    start(resolve, reject);
  });
  return orAbort((resolve, reject) => {
    if (reply === "hang") return;
    if (reply === "refuse") { finished = true; reject(new TypeError("Failed to fetch")); return; }
    const { status = 200, body = {}, delay = 0, stall = false } = reply;
    const raw = typeof body === "string" ? body : JSON.stringify(body);
    const respond = () => {
      finished = !stall;
      resolve({ status, ok: status >= 200 && status < 300, json: () => (stall ? orAbort(() => {}) : (async () => JSON.parse(raw))()) });
    };
    if (delay) setTimer(respond, delay); else respond();
  });
}

class EventSource {
  readyState = 0;
  constructor() { h.sources.push(this); setTimer(() => (h.sseStatus === 200 ? this.open() : h.dropStream(true)), 0); }
  open() { this.readyState = 1; if (h.feeding) h.push(); }
  close() { this.readyState = 2; }
}
class Blob { constructor(parts) { this.source = parts.join(""); } }
const blobs = new Map();
class Worker {
  constructor(url) {
    if (h.workerFailure === "refused") throw new Error("Worker blocked");
    if (h.workerFailure === "broken") { setTimer(() => this.onerror({}), 0); return; }
    this.timers = [];
    vm.runInNewContext(blobs.get(url).source, {
      setInterval: (fn, ms) => this.timers.push(setRepeat(fn, ms)),
      postMessage: (message) => this.onmessage({ data: message }),
    });
  }
  terminate() { this.timers?.forEach(clearTimer); }
}

const window = Object.assign(new Target(), {
  document, fetch: fetchStub, EventSource, Blob, Worker, AbortController,
  setTimeout: setTimer, clearTimeout: clearTimer, setInterval: setRepeat, clearInterval: clearTimer,
  devicePixelRatio: 2,
  URL: {
    createObjectURL(blob) { const url = `blob:${blobs.size}`; blobs.set(url, blob); return url; },
    revokeObjectURL: (url) => { blobs.delete(url); },
  },
  localStorage: { getItem: (k) => h.storage.get(k) ?? null, setItem: (k, v) => { h.storage.set(k, v); } },
  getSelection: () => h.selection,
  console: {
    log() {}, warn() {},
    error: (...args) => { if (args[0] !== "API error:") pageErrors.push(args.map((a) => a?.stack ?? a).join(" ")); },
  },
});
window.addEventListener = window.addEventListener.bind(window);
window.window = window;

const TRACKED = new WeakMap();
h.missingKeys = new Set();
// Records every key app.js reads that the server did not send
function tracked(node, path) {
  if (node === null || typeof node !== "object") return node;
  if (TRACKED.has(node)) return TRACKED.get(node);
  const proxy = new Proxy(node, {
    get(target, key) {
      if (typeof key === "string" && !(key in target) && key !== "toJSON") h.missingKeys.add([...path, key].join("."));
      return tracked(target[key], [...path, key]);
    },
  });
  if (!Array.isArray(node)) TRACKED.set(node, proxy);
  return Array.isArray(node) ? node : proxy;
}

Object.assign(h, {
  clock, clone, advance, dispatch, document, window,
  $: (id) => document.getElementById(id),
  text: (id) => h.$(id).textContent,
  has: (id, cls) => h.$(id).classList.contains(cls),
  alarm: () => h.has("estopFailBanner", "active"),
  all: (selector) => document.querySelectorAll(selector),
  toasts: () => h.$("toasts").children.map((t) => t.textContent),
  sent: (path) => h.requests.filter((r) => r.path === path),
  bodies: (path) => h.sent(path).map((r) => r.body),
  powerActions: () => h.bodies("/api/power").map((b) => b.action),

  async load({ track = false } = {}) {
    const context = vm.createContext(window);
    context.at = () => clock.now;
    vm.runInContext("Date.now = at;", context);
    if (track) {
      context.track = (state) => tracked(state, []);
      vm.runInContext("{ const parse = JSON.parse; JSON.parse = (raw) => track(parse(raw)); }", context);
    }
    setRepeat(() => { if (h.feeding) h.push(); }, 250);
    vm.runInContext(app, context, { filename: "app.js" });
    await advance(10);
    h.requests.length = 0;
  },
  push(raw = JSON.stringify(h.state)) {
    const es = h.sources.at(-1);
    if (es?.readyState === 1) guarded(() => es.onmessage({ data: raw }));
  },
  async show(changes = {}) {
    Object.assign(h.state, changes);
    h.push();
    await advance(0);
  },
  dropStream(closed) {
    const es = h.sources.at(-1);
    es.readyState = closed ? 2 : 0;
    guarded(() => es.onerror({}));
  },
  async click(target) {
    const el = typeof target === "string" ? h.$(target) : target;
    assert.ok(!el.disabled, `${el.id || el.textContent} is disabled, so nobody can click it`);
    el.click();
    await advance(0);
  },
  async enter(id, value) {
    const el = h.$(id);
    assert.ok(!el.disabled, `${id} is disabled, so nobody can edit it`);
    dispatch(el, "pointerdown", { pointerId: 1 });
    el.value = value;
    dispatch(el, "input");
    dispatch(el, "pointerup", { pointerId: 1 });
    dispatch(el, "change");
    await advance(0);
  },
  async key(key, init = {}) {
    const code = { " ": "Space" }[key] ?? key;
    const ev = dispatch(document.activeElement, "keydown", { key, code, ...init });
    dispatch(document.activeElement, "keyup", { key, code, ...init });
    await advance(0);
    return ev;
  },
  async drag(id, dx, dy) {
    const el = h.$(id);
    dispatch(el, "pointerdown", { pointerId: 7, clientX: 0, clientY: 0 });
    dispatch(el, "pointermove", { pointerId: 7, clientX: dx, clientY: dy });
    dispatch(el, "pointerup", { pointerId: 7, clientX: dx, clientY: dy });
  },
  live: (over = {}) => ({
    ...clone(baseState), transport: "udp", udp_bind_ip: "169.254.9.9", armed: true, power_state: "LIFTED",
    startup_park_assumed: false, live_rig_down: false, rig_down: false, rig_down_remaining_s: null, ...over,
  }),
  // What the 3D view drew since the last call
  frame() { const ops = h.$("hexCanvas").drawn.splice(0); return ops; },
});

const AsyncFunction = (async () => {}).constructor;
(async () => {
  const result = await new AsyncFunction("h", "assert", "data", scenario)(h, assert, data);
  await advance(0);
  assert.deepEqual(pageErrors, [], "page errors");
  assert.deepEqual([...missingIds], [], "ids app.js looked up that index.html does not have");
  process.stdout.write(JSON.stringify(result ?? null), () => process.exit(0));
})().catch((err) => {
  process.stderr.write(`${err.stack}\n${pageErrors.join("\n")}\n`, () => process.exit(1));
});
"""


class Server:
    """A real `gui/server.py` process in simulation mode on a free loopback port."""

    def __init__(self) -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.proc = subprocess.Popen([sys.executable, "-B", str(GUI / "server.py"), "--port", str(self.port)], cwd=ROOT,
                                     env=hw_guard.child_env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.token = ""
        deadline = time.monotonic() + 15.0
        while True:
            try:
                self.request("GET", "/api/state")
                return
            except ConnectionRefusedError:
                if self.proc.poll() is not None or time.monotonic() > deadline:
                    self.proc.kill()
                    raise RuntimeError(f"gui/server.py did not start:\n{self.proc.communicate()[0]}") from None
                time.sleep(0.05)

    def request(self, method: str, path: str, body: Any = None) -> tuple[int, bytes, dict[str, str]]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            payload = None if body is None else json.dumps(body)
            conn.request(method, path, payload, {"Content-Type": "application/json", "X-Dragonfly-Token": self.token})
            res = conn.getresponse()
            return res.status, res.read(), {k.lower(): v for k, v in res.getheaders()}
        finally:
            conn.close()

    def stop(self) -> None:
        self.proc.terminate()
        try:
            self.proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.communicate()


def reject_constant(name: str) -> None:
    raise ValueError(f"{name} is not RFC 8259 JSON")


SERVER: Server
PAGE = ""
APP = ""
STATE: dict[str, Any] = {}


def setUpModule() -> None:
    global SERVER, PAGE, APP, STATE
    if NODE is None:
        raise RuntimeError("node is required: these tests execute gui/app.js")
    SERVER = Server()
    unittest.addModuleCleanup(SERVER.stop)
    PAGE = SERVER.request("GET", "/")[1].decode()
    APP = SERVER.request("GET", "/app.js")[1].decode()
    STATE = json.loads(SERVER.request("GET", "/api/state")[1], parse_constant=reject_constant)
    token = re.search(r'<meta name="df-token" content="([^"]+)">', PAGE)
    SERVER.token = token[1] if token else ""


class PageTest(unittest.TestCase):
    # A parked, confirmed simulation. Scenarios change only what they are about.
    BASE = {"startup_park_assumed": False, "live_rig_down": True, "rig_down": True, "rig_down_remaining_s": 0.0,
            "legacy_odrive_available": True, "warnings": []}

    def run_page(self, scenario: str, state: dict[str, Any] | None = None, data: Any = None) -> Any:
        job = {"html": PAGE, "app": APP, "state": state or {**STATE, **self.BASE}, "scenario": scenario, "data": data}
        res = subprocess.run([NODE, "-e", HARNESS], input=json.dumps(job), capture_output=True, text=True, timeout=30)
        if res.returncode != 0:
            self.fail(res.stderr)
        return json.loads(res.stdout)


class TestStaticIntegrity(unittest.TestCase):
    def test_app_js_parses(self) -> None:
        res = subprocess.run([NODE, "--check", str(GUI / "app.js")], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_ids_are_unique_and_every_reference_resolves(self) -> None:
        ids: list[str] = []
        references: list[str] = []
        roles: dict[str, int] = {}

        class Collector(HTMLParser):
            def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                found = {k: v or "" for k, v in attrs}
                ids.extend([found["id"]] if "id" in found else [])
                for name in ("for", "aria-controls", "aria-labelledby", "aria-describedby"):
                    references.extend(found.get(name, "").split())
                role = found.get("role", "")
                roles[role] = roles.get(role, 0) + 1
                if role in ("dialog", "alertdialog"):
                    self_test.assertEqual(found.get("aria-modal"), "true", found)
                    self_test.assertIn("aria-labelledby", found)
                if found.get("id") in ("toasts", "estopFailBanner", "warningsBar", "heightMsg"):
                    self_test.assertIn("aria-live", found, "screen readers must hear this")

        self_test = self
        Collector().feed((GUI / "index.html").read_text(encoding="utf-8"))
        self.assertEqual(len(ids), len(set(ids)), "duplicate ids")

        app = (GUI / "app.js").read_text(encoding="utf-8")
        looked_up = set(re.findall(r'(?:\$|setText|onClick|resetOn|readNumber|setOptions|renderLog)\("(\w+)"', app))
        looked_up |= set(re.findall(r'\b(?:id|readout): "(\w+)"', app))
        self.assertGreater(len(looked_up), 90, "the id pattern no longer matches app.js")
        generated = {f"tune_{k}" for k in STATE["tuning"]}
        self.assertEqual((looked_up | set(references)) - set(ids) - generated, set())
        self.assertEqual((roles["dialog"], roles["alertdialog"], roles["tablist"]), (2, 1, 1))
        self.assertEqual(roles["tab"], roles["tabpanel"])

    def test_every_css_class_is_used(self) -> None:
        css = re.sub(r"/\*.*?\*/", "", (GUI / "styles.css").read_text(encoding="utf-8"), flags=re.S)
        selectors = " ".join(re.findall(r"([^{}]+)\{", css))
        styled = set(re.findall(r"\.([a-zA-Z][\w-]*)", selectors))
        used = set(re.findall(r"[\w-]+", (GUI / "index.html").read_text(encoding="utf-8") + (GUI / "app.js").read_text(encoding="utf-8")))
        wire_directions = {"TX", "RX", "SYS", "ERR"}
        self.assertEqual(styled - used - wire_directions, set(), "dead CSS")

    def test_header_controls_wrap_on_a_narrow_screen(self) -> None:
        css = (GUI / "styles.css").read_text(encoding="utf-8")
        for name in ("topbar", "status-pills", "power-controls"):
            rule = re.search(rf"^\.{name} \{{(.*?)\}}", css, re.S | re.M)
            self.assertIsNotNone(rule, name)
            self.assertRegex(rule[1], r"flex-wrap:\s*wrap", f".{name} would push E-STOP off a narrow screen")


class TestStopAlarms(PageTest):
    def test_failed_stop_frames_raise_the_alarm(self) -> None:
        self.run_page("""
            h.state = h.live();
            await h.load();
            const cases = [["btnArm", "/api/safety", "DISARM"], ["btnApplyTransport", "/api/transport", "STOP FRAMES"],
                           ["btnPark", "/api/power", "PARK"], ["btnEstop", "/api/power", "E-STOP"]];
            for (const [button, path, name] of cases) {
              h.replies = { [path]: { status: 500, body: { ok: false, error: "TX failed", critical_stop_failure: true } } };
              await h.click(button);
              assert.ok(h.alarm(), name);
              assert.equal(h.text("estopFailTitle"), `${name} NOT CONFIRMED`);
              assert.equal(h.text("estopFailMsg"), "TX failed");
              await h.advance(2000);
              assert.ok(h.alarm(), "the alarm must outlast telemetry ticks");
              await h.click("btnDismissAlarm");
              assert.ok(!h.alarm());
            }
        """)

    def test_critical_flag_alarms_whatever_the_status_and_transport(self) -> None:
        self.run_page("""
            await h.load();
            for (const status of [200, 400, 403]) {
              h.replies["/api/transport"] = { status, body: { ok: status === 200, error: "auto-park failed", critical_stop_failure: true } };
              await h.click("btnApplyTransport");
              assert.ok(h.alarm(), `HTTP ${status}`);
              await h.click("btnDismissAlarm");
            }
        """)

    def test_every_live_estop_failure_alarms(self) -> None:
        self.run_page("""
            h.state = h.live();
            await h.load();
            const failures = [[{ status: 400, body: { error: "a" } }, /^a$/], [{ status: 403, body: { error: "b" } }, /^b$/],
              [{ status: 500, body: { ok: false } }, /HTTP 500/], [{ status: 502, body: "<html>bad gateway</html>" }, /HTTP 502/],
              [{ status: 200, body: "null" }, /Unreadable server reply/], ["refuse", /server unreachable/]];
            for (const [reply, message] of failures) {
              h.replies["/api/power"] = reply;
              await h.key(" ");
              assert.ok(h.alarm(), JSON.stringify(reply));
              assert.match(h.text("estopFailMsg"), message);
              await h.click("btnDismissAlarm");
            }
        """)

    def test_harmless_refusals_toast_instead_of_alarming(self) -> None:
        self.run_page("""
            for (const status of [400, 403, 409]) {
              for (const [button, power_state, armed] of [["btnLift", "PARKED", true], ["btnPark", "LIFTING", true]]) {
                h.state = h.live({ power_state, armed, live_rig_down: true, rig_down: true });
                if (h.sources.length === 0) await h.load();
                await h.show();
                h.replies["/api/power"] = { status, body: { ok: false, error: `wait ${button} ${status}` } };
                await h.click(button);
                if (h.has("confirmModal", "open")) await h.click("btnConfirmOk");
                assert.ok(!h.alarm(), `${button} HTTP ${status}`);
                assert.ok(h.toasts().includes(`! wait ${button} ${status}`), h.toasts().join());
              }
            }
            h.replies = { "/api/tuning": { status: 500, body: "oops" } };
            await h.click("btnTuneSafe");
            assert.ok(h.toasts().at(-1).includes("HTTP 500"));
            assert.ok(!h.alarm());
        """)

    def test_a_switch_to_simulation_does_not_excuse_a_failed_park(self) -> None:
        self.run_page("""
            h.state = h.live();
            await h.load();
            h.replies["/api/power"] = { delay: 1000, status: 500, body: { ok: false, error: "socket closed" } };
            await h.click("btnPark");
            await h.show({ transport: "sim", armed: false });
            await h.advance(1500);
            assert.ok(h.alarm(), "the Park was sent to a live rig");
        """)

    def test_stop_failure_in_simulation_alarms_only_for_estop(self) -> None:
        self.run_page("""
            await h.load();
            h.replies["/api/power"] = { status: 500, body: { ok: false, error: "x" } };
            await h.click("btnPark");
            assert.ok(!h.alarm());
            await h.click("btnEstop");
            assert.ok(h.alarm());
        """)

    def test_silent_estop_escalates_at_2_s_and_alarms_at_12_s(self) -> None:
        self.run_page("""
            h.state = h.live();
            await h.load();
            for (const reply of ["hang", { stall: true }]) {
              h.requests.length = 0;
              h.replies["/api/power"] = reply;
              await h.key(" ");
              await h.advance(1900);
              assert.ok(!h.has("stopPendingBanner", "active"));
              await h.advance(200);
              assert.ok(h.has("stopPendingBanner", "active"));
              await h.advance(9800);
              assert.ok(!h.alarm(), "still waiting at 11.9 s");
              await h.advance(200);
              assert.ok(h.alarm());
              assert.match(h.text("estopFailMsg"), /no reply within 12 s/);
              assert.ok(!h.has("stopPendingBanner", "active"));
              assert.ok(h.sent("/api/power")[0].aborted);
              await h.click("btnDismissAlarm");
            }
        """)

    def test_pending_banner_lasts_until_the_last_estop_is_answered(self) -> None:
        self.run_page("""
            h.state = h.live();
            await h.load();
            h.replies["/api/power"] = { delay: 5000 };
            await h.key(" ");
            await h.advance(2500);
            await h.key(" ");
            await h.advance(3000);
            assert.ok(h.has("stopPendingBanner", "active"), "the second E-STOP is still unanswered");
            await h.advance(3000);
            assert.ok(!h.has("stopPendingBanner", "active"));
            assert.ok(!h.alarm());
        """)

    def test_ordinary_request_times_out_at_5_s_and_reverts_the_edit(self) -> None:
        self.run_page("""
            h.state = h.live();
            await h.load();
            h.replies["/api/tuning"] = "hang";
            await h.enter("tune_accel", 70);
            await h.advance(4900);
            assert.equal(h.$("tune_accel").value, "70", "a pending edit must survive telemetry ticks");
            assert.deepEqual(h.toasts(), []);
            await h.advance(400);
            assert.match(h.toasts()[0], /no reply within 5 s/);
            assert.equal(h.$("tune_accel").value, String(h.state.tuning.accel));
            assert.ok(!h.alarm());
        """)

    def test_stop_requests_outlive_the_page(self) -> None:
        self.run_page("""
            h.state = h.live();
            await h.load();
            await h.click("btnArm");
            await h.click("btnPark");
            await h.click("btnEstop");
            await h.click("btnTuneSafe");
            assert.deepEqual(h.requests.map((r) => [r.path, r.keepalive]),
              [["/api/safety", true], ["/api/power", true], ["/api/power", true], ["/api/tuning", false]]);
        """)

    def test_alarm_keeps_focus_on_its_own_buttons(self) -> None:
        self.run_page("""
            await h.load();
            h.replies["/api/power"] = "refuse";
            await h.key(" ");
            assert.equal(h.document.activeElement.id, "btnAlarmRetry");
            await h.key("Tab");
            assert.equal(h.document.activeElement.id, "btnDismissAlarm");
            await h.key("Tab");
            assert.equal(h.document.activeElement.id, "btnAlarmRetry");
            await h.click("btnAlarmRetry");
            assert.deepEqual(h.powerActions(), ["estop", "estop"]);
        """)


class TestMotionPosts(PageTest):
    def test_estop_park_and_zero_abort_the_pose_in_flight(self) -> None:
        self.run_page("""
            h.state = h.live();
            await h.load();
            const stops = { estop: () => h.key(" "), park: () => h.click("btnPark"), zero: () => h.click("btnZeroPose") };
            for (const [name, stop] of Object.entries(stops)) {
              h.requests.length = 0;
              h.replies["/api/pose"] = ({ body }) => (Object.keys(body).length === 1 ? "hang" : { body: { ok: true } });
              await h.enter("pose_heave", 40);
              await h.enter("pose_heave", 50);
              await stop();
              await h.advance(6000);
              const poses = h.sent("/api/pose");
              assert.ok(poses[0].aborted, name);
              const zero = { surge: 0, sway: 0, heave: 0, roll: 0, pitch: 0, yaw: 0 };
              assert.deepEqual(poses.slice(1).map((p) => p.body), name === "zero" ? [zero] : [], `${name}: the queued pose must die`);
              assert.deepEqual(h.toasts(), [], "a cancelled pose is not an error");
            }
        """)

    def test_estop_also_aborts_a_raw_axis_post(self) -> None:
        self.run_page("""
            h.state = h.live({ detached_bench_mode: true });
            await h.load();
            h.replies["/api/axes"] = "hang";
            await h.enter("rawAx_0", 6400);
            await h.enter("rawAx_1", 6400);
            await h.key(" ");
            await h.advance(6000);
            assert.deepEqual(h.sent("/api/axes").map((r) => r.aborted), [true]);
        """)

    def test_pose_edits_coalesce_and_send_only_the_edited_axes(self) -> None:
        self.run_page("""
            await h.load();
            h.replies["/api/pose"] = { delay: 60 };
            await h.enter("pose_surge", 5);
            await h.enter("pose_sway", 1);
            await h.enter("pose_sway", 7.5);
            await h.enter("pose_yaw", -3);
            await h.advance(200);
            assert.deepEqual(h.bodies("/api/pose"), [{ surge: 5 }, { sway: 7.5, yaw: -3 }]);
        """)


class TestFailClosed(PageTest):
    def test_before_any_telemetry_the_rig_is_treated_as_live(self) -> None:
        self.run_page("""
            h.feeding = false;
            await h.load();
            assert.ok(h.has("staleOverlay", "active"));
            assert.match(h.text("staleMsg"), /rig state is unknown/);
            assert.equal(h.text("pillConnText"), "NO DATA");

            await h.click("btnTuneFull");
            assert.ok(h.has("confirmModal", "open"), "a live action needs confirmation");
            assert.deepEqual(h.bodies("/api/tuning"), []);
            await h.key("Escape");
            assert.deepEqual(h.powerActions(), ["estop"], "Escape is a panic stop while the state is unknown");
            assert.ok(!h.has("confirmModal", "open"));
            assert.deepEqual(h.bodies("/api/tuning"), []);

            h.replies["/api/power"] = { status: 500, body: { ok: false, error: "x" } };
            await h.click("btnPark");
            assert.ok(h.alarm(), "a failed Park must alarm when nobody knows the rig is simulated");
            await h.click("btnDismissAlarm");

            h.requests.length = 0;
            await h.click("btnLift");
            await h.click("btnArm");
            await h.click("btnRunCal");
            assert.deepEqual(h.requests, []);
            assert.equal(h.toasts().filter((t) => /No telemetry yet/.test(t)).length, 3);
        """)

    def test_stale_simulation_telemetry_counts_as_live(self) -> None:
        self.run_page("""
            await h.load();
            h.feeding = false;
            await h.advance(2500);
            assert.ok(!h.has("staleOverlay", "active"));
            await h.advance(1000);
            assert.ok(h.has("staleOverlay", "active"));
            assert.match(h.text("staleMsg"), /TELEMETRY STALE/);
            assert.ok(h.document.body.classList.contains("telemetry-stale"));
            await h.click("btnHelp");
            await h.key("Escape");
            assert.deepEqual(h.powerActions(), ["estop"]);
            h.feeding = true;
            await h.advance(600);
            assert.ok(!h.has("staleOverlay", "active"));
        """)

    def test_a_dropped_stream_shows_at_once(self) -> None:
        self.run_page("""
            await h.load();
            h.feeding = false;
            h.dropStream(false);
            assert.ok(h.has("staleOverlay", "active"));
            assert.match(h.text("staleMsg"), /Reconnecting/);
        """)

    def test_refused_streams_are_explained(self) -> None:
        self.run_page("""
            h.sseStatus = 429;
            await h.load();
            assert.match(h.text("staleMsg"), /Too many Mission Control tabs/);
            h.sseStatus = 200;
            await h.advance(3600);
            assert.equal(h.text("pillConnText"), "SERVER OK", "it retries by itself");
            h.sseStatus = 403;
            h.dropStream(true);
            await h.advance(0);
            assert.equal(h.text("pillConnText"), "RELOAD PAGE");
            assert.match(h.text("staleMsg"), /E-STOP and Park still work/);
            const streams = h.sources.length;
            await h.advance(10000);
            assert.equal(h.sources.length, streams, "an expired session must not hammer the server");
        """)

    def test_malformed_state_and_broken_panel_are_reported(self) -> None:
        self.run_page("""
            h.feeding = false;
            await h.load();
            await h.show();
            h.push("{oops");
            assert.match(h.text("staleMsg"), /Malformed state/);
            await h.show({ wave: null, power_state: "LIFTED" });
            assert.equal(h.text("pillConnText"), "DISPLAY ERROR");
            assert.equal(h.text("pillPowerText"), "RIG: LIFTED (P3)", "the other panels keep updating");
            assert.ok(h.pageErrors.length > 0 && h.pageErrors.every((e) => /^Render error:/.test(e)), h.pageErrors.join());
            h.pageErrors.length = 0;
            await h.key(" ");
            assert.deepEqual(h.powerActions(), ["estop"]);
        """)

    def test_heartbeat_ticks_every_500_ms_even_without_a_worker(self) -> None:
        for failure in (None, "refused", "broken"):
            with self.subTest(worker=failure):
                self.run_page("""
                    h.workerFailure = data;
                    await h.load();
                    h.document.hidden = true;
                    h.heartbeats = 0;
                    await h.advance(5000);
                    assert.equal(h.heartbeats, 10);
                """, data=failure)

    def test_lost_heartbeats_are_reported(self) -> None:
        self.run_page("""
            await h.load();
            for (const [reply, pill] of [[{ status: 500 }, "HEARTBEAT LOST"], ["hang", "HEARTBEAT LOST"], [{ status: 403 }, "RELOAD PAGE"]]) {
              h.replies["/api/heartbeat"] = reply;
              await h.advance(3100);
              assert.equal(h.text("pillConnText"), pill);
              if (reply.status === 403) break;
              delete h.replies["/api/heartbeat"];
              await h.advance(1600);
              assert.equal(h.text("pillConnText"), "SERVER OK");
            }
        """)


class TestKeyboard(PageTest):
    def test_escape_in_a_dialog_depends_on_the_hazard(self) -> None:
        self.run_page("""
            const running = { ...h.state.calibration, running: true };
            const cases = [
              [{ transport: "sim", armed: false }, false], [{ transport: "udp", armed: false }, false],
              [{ transport: "udp", armed: true }, true], [{ transport: "cdc", armed: true }, true],
              [{ transport: "sim", armed: false, calibration: running }, true],
            ];
            await h.load();
            for (const [over, stops] of cases) {
              h.state = h.live({ power_state: "PARKED", live_rig_down: true, ...over });
              await h.show();
              for (const open of ["btnHelp", "btnConfirmParked"]) {
                h.requests.length = 0;
                h.$("btnConfirmParked").disabled = false;
                await h.click(open);
                await h.key("Escape");
                assert.deepEqual(h.powerActions(), stops ? ["estop"] : [], `${open} ${JSON.stringify(over)}`);
                assert.ok(!h.has("confirmModal", "open") && !h.has("helpModal", "open"));
                assert.deepEqual(h.bodies("/api/safety"), [], "Escape must never confirm");
              }
            }
        """)

    def test_escape_without_a_dialog_always_stops(self) -> None:
        self.run_page("""
            await h.load();
            await h.key("Escape");
            await h.key("Escape", { repeat: true });
            await h.key(" ", { repeat: true });
            assert.deepEqual(h.powerActions(), ["estop"]);
        """)

    def test_letter_shortcuts_ignore_case_but_not_modifiers(self) -> None:
        self.run_page("""
            await h.load();
            for (const key of ["p", "P"]) {
              h.requests.length = 0;
              await h.key(key, { shiftKey: key === "P" });
              assert.deepEqual(h.powerActions(), ["park"], key);
            }
            for (const key of ["z", "Z"]) {
              h.requests.length = 0;
              await h.key(key, { shiftKey: key === "Z" });
              assert.equal(h.sent("/api/pose").length, 1, key);
            }
            h.requests.length = 0;
            for (const mod of ["altKey", "ctrlKey", "metaKey"]) await h.key("p", { [mod]: true });
            await h.key("z", { altKey: true });
            await h.key("p", { repeat: true });
            assert.deepEqual(h.requests, []);
        """)

    def test_space_stops_from_any_control_except_a_text_box(self) -> None:
        self.run_page("""
            await h.load();
            for (const id of ["btnHelp", "chkStream", "trMode", "trUdpPort", "pose_surge"]) {
              h.requests.length = 0;
              h.$(id).focus();
              const ev = await h.key(" ");
              assert.deepEqual(h.powerActions(), ["estop"], id);
              const up = h.dispatch(h.$(id), "keyup", { key: " ", code: "Space" });
              assert.ok(ev.defaultPrevented && up.defaultPrevented, "Space must not also press the focused button");
            }
            h.requests.length = 0;
            for (const id of ["rawCmd", "trUdpIp"]) {
              h.$(id).focus();
              assert.ok(!(await h.key(" ")).defaultPrevented);
              await h.key("p");
            }
            assert.deepEqual(h.requests, []);
        """)

    def test_z_on_a_lifted_armed_rig_asks_first(self) -> None:
        self.run_page("""
            h.state = h.live();
            await h.load();
            await h.key("z");
            assert.ok(h.has("confirmModal", "open"));
            assert.equal(h.document.activeElement.id, "btnConfirmCancel", "Enter must not land on the dangerous button");
            await h.key("p");
            assert.deepEqual(h.requests, [], "shortcuts are off behind a question");
            await h.click("btnConfirmOk");
            assert.deepEqual(h.bodies("/api/wave"), [{ mode: "off" }]);
            assert.equal(h.sent("/api/pose").length, 1);
        """)


class TestHiddenTab(PageTest):
    def test_hiding_the_page_stops_browser_motion_and_leaves_flypt_running(self) -> None:
        self.run_page("""
            h.state = h.live({ streaming: true });
            h.state.wave.mode = "heave_sine";
            Object.assign(h.state.proxy, { running: true, forward: true });
            await h.load();
            const hide = {
              pagehide: () => h.dispatch(h.window, "pagehide"),
              visibilitychange: () => { h.document.visibilityState = "hidden"; h.dispatch(h.document, "visibilitychange"); },
            };
            for (const [name, run] of Object.entries(hide)) {
              h.requests.length = 0;
              h.replies = { "/api/wave": { status: 403 }, "/api/pose": { status: 403 } };
              run();
              await h.advance(1000);
              assert.deepEqual(h.requests.map((r) => [r.path, r.body, r.keepalive]),
                [["/api/wave", { mode: "off" }, true], ["/api/pose", { streaming: false }, true]], name);
              assert.deepEqual(h.toasts(), []);
            }
        """)

    def test_showing_the_page_or_hiding_an_idle_one_sends_nothing(self) -> None:
        self.run_page("""
            await h.load();
            h.dispatch(h.window, "pagehide");
            h.state = h.live({ streaming: true });
            await h.show();
            h.dispatch(h.document, "visibilitychange");
            await h.advance(100);
            assert.deepEqual(h.requests, []);
        """)

    def test_hiding_before_any_telemetry_still_stops(self) -> None:
        self.run_page("""
            h.feeding = false;
            await h.load();
            h.dispatch(h.window, "pagehide");
            assert.deepEqual(h.requests.map((r) => r.body), [{ mode: "off" }, { streaming: false }]);
        """)


class TestRigHeight(PageTest):
    def test_confirm_parked_banner_across_every_state(self) -> None:
        self.run_page("""
            h.feeding = false;
            await h.load();
            const raised = ["LIFTING", "LIFTED", "PAUSED"];
            let shown = 0;
            for (const transport of ["sim", "udp", "cdc"])
            for (const power_state of ["PARKED", "PARKING", "ESTOPPED", ...raised])
            for (const armed of [false, true])
            for (const assumed of [false, true])
            for (const down of [false, true])
            for (const descending of [false, true]) {
              await h.show({ transport, power_state, armed, startup_park_assumed: assumed, live_rig_down: down, rig_down: down,
                descent_timer_active: descending, rig_down_remaining_s: descending ? 9.5 : null });
              const name = JSON.stringify({ transport, power_state, armed, assumed, down, descending });
              const visible = assumed || (!down && !descending);
              assert.equal(h.has("heightBanner", "active"), visible, name);
              if (!visible) continue;
              shown += 1;
              assert.equal(h.$("btnConfirmParked").disabled, armed || raised.includes(power_state) || descending, name);
              assert.equal(h.text("heightRemaining"), `Time until down: ${descending ? "9.5s" : "unknown"}`, name);
            }
            assert.equal(shown, 180);
        """)

    def test_confirm_parked_sends_only_that_after_a_question(self) -> None:
        self.run_page("""
            h.state = h.live({ armed: false, power_state: "PARKED", startup_park_assumed: true });
            await h.load();
            await h.click("btnConfirmParked");
            assert.deepEqual(h.requests, []);
            await h.click("btnConfirmCancel");
            assert.deepEqual(h.requests, []);
            await h.click("btnConfirmParked");
            await h.click("btnConfirmOk");
            assert.deepEqual(h.requests.map((r) => [r.path, r.body]), [["/api/safety", { confirm_parked: true }]]);
        """)

    def test_no_rig_state_renders_null_or_nan(self) -> None:
        self.run_page("""
            h.feeding = false;
            await h.load();
            for (const transport of ["sim", "udp", "cdc"])
            for (const armed of [false, true])
            for (const power_state of ["PARKED", "PARKING", "LIFTING", "LIFTED", "PAUSED", "ESTOPPED"]) {
              await h.show({ transport, armed, power_state, descent_timer_active: power_state === "PARKING",
                lift_remaining_s: null, park_remaining_s: null, rig_down_remaining_s: null });
              const all = h.document.body.textContent;
              assert.doesNotMatch(all, /\\bnull\\b|undefined|NaN/, `${transport}/${armed}/${power_state}`);
              assert.equal(h.text("pillConnText"), "SERVER OK");
            }
            await h.show({ transport: "udp", power_state: "PARKING" });
            assert.equal(h.text("pillPowerText"), "RIG: PARKING (unknown)");
        """)

    def test_unverified_height_locks_lift_travel_and_calibration(self) -> None:
        self.run_page("""
            const down = { power_state: "PARKED", live_rig_down: true, rig_down: true };
            h.state = h.live(down);
            await h.load();
            const locks = () => ["btnLift", "tune_travel", "btnTuneFull"].map((id) => h.$(id).disabled);
            assert.deepEqual(locks(), [false, false, false]);
            await h.show({ startup_park_assumed: true });
            assert.deepEqual(locks(), [true, true, true]);
            await h.show({ armed: false });
            assert.deepEqual(locks(), [true, false, false], "a disarmed, parked travel edit reaches no board");
            await h.show({ startup_park_assumed: false, live_rig_down: false });
            assert.deepEqual(locks(), [true, false, false]);
            await h.show({ transport: "sim", armed: false });
            assert.deepEqual(locks(), [false, false, false]);
        """)

    def test_calibration_passes_each_interlock_in_turn(self) -> None:
        self.run_page("""
            h.state = { ...h.state, startup_park_assumed: true };
            await h.load();
            const blockedBy = async (reason) => {
              await h.click("btnRunCal");
              assert.match(h.toasts().at(-1), reason);
              assert.ok(!h.has("confirmModal", "open"));
            };
            await blockedBy(/height is unverified/);
            await h.show({ startup_park_assumed: false, live_rig_down: false });
            await blockedBy(/height is unverified/);
            await h.show({ live_rig_down: true });
            await blockedBy(/Detached Bench Mode/);
            await h.show({ detached_bench_mode: true });
            await blockedBy(/safety check/);
            await h.click("chkCalSafe");
            await h.enter("calAxis", "axis0");
            await blockedBy(/safety check/);

            await h.click("chkCalSafe");
            h.replies["/api/calibration/run"] = { delay: 300 };
            await h.click("btnRunCal");
            assert.deepEqual(h.requests, []);
            await h.click("btnConfirmOk");
            assert.deepEqual(h.bodies("/api/calibration/run"), [{ board: "56", axis: "axis0", enable_startup: false, confirmed_safe: true }]);
            await h.advance(400);
            assert.ok(!h.$("chkCalSafe").checked, "each run needs a fresh safety check");
        """)

    def test_answering_no_sends_nothing(self) -> None:
        self.run_page("""
            const down = { transport: "cdc", cdc_port: "/dev/null", power_state: "PARKED", live_rig_down: true, rig_down: true, detached_bench_mode: true };
            h.state = h.live(down);
            await h.load();
            await h.click("chkCalSafe");
            const importPreset = async () => {
              h.$("fileImport").files = [{ text: async () => '{"v":1,"pose":{"surge":5}}' }];
              h.dispatch(h.$("fileImport"), "change");
              await h.advance(0);
            };
            const questions = [
              ["arm", { armed: false }, "btnArm"],
              ["bench mode", { detached_bench_mode: false }, "chkBenchMode"],
              ["lift", {}, "btnLift"],
              ["resume", { power_state: "PAUSED" }, "btnResume"],
              ["bench move", {}, "btnSendX"],
              ["full tuning", {}, "btnTuneFull"],
              ["calibration", {}, "btnRunCal"],
              ["preset", {}, importPreset],
            ];
            for (const [name, changes, ask] of questions) {
              await h.show({ ...h.live(down), ...changes });
              await (typeof ask === "string" ? h.click(ask) : ask());
              assert.ok(h.has("confirmModal", "open"), `${name} must ask`);
              await h.click("btnConfirmCancel");
              assert.deepEqual(h.requests, [], name);
            }
            await h.show({ detached_bench_mode: false });
            assert.ok(!h.$("chkBenchMode").checked);
        """)

    def test_lift_and_resume_ask_on_hardware(self) -> None:
        self.run_page("""
            h.state = h.live({ power_state: "PARKED", live_rig_down: true, rig_down: true, armed: false });
            await h.load();
            await h.click("btnLift");
            assert.match(h.toasts().at(-1), /DISARMED/);
            await h.show({ armed: true });
            await h.click("btnLift");
            assert.deepEqual(h.powerActions(), []);
            await h.click("btnConfirmOk");
            assert.deepEqual(h.powerActions(), ["lift"]);

            await h.show({ power_state: "PAUSED", armed: false, live_rig_down: false });
            assert.ok(h.$("btnResume").disabled, "resume needs an armed rig");
            await h.show({ armed: true });
            await h.click("btnResume");
            assert.deepEqual(h.powerActions(), ["lift"]);
            await h.click("btnConfirmOk");
            assert.deepEqual(h.powerActions(), ["lift", "resume"]);
        """)


class TestTuning(PageTest):
    def test_vel_limit_stays_at_100(self) -> None:
        self.run_page("""
            await h.load();
            assert.ok(h.$("tune_vel_limit").disabled);
            assert.equal(h.$("tune_vel_limit").value, "100");
            await h.click("btnTuneSafe");
            await h.click("btnTuneFull");
            const file = (preset) => ({ text: async () => JSON.stringify(preset) });
            h.$("fileImport").files = [file({ v: 1, tuning: { vel_limit: 40, accel: 30 } })];
            h.dispatch(h.$("fileImport"), "change");
            await h.advance(0);
            const sent = h.bodies("/api/tuning");
            assert.equal(sent.length, 3);
            assert.ok(sent.every((b) => b.vel_limit === 100), JSON.stringify(sent));
            assert.equal(sent[2].accel, 30);
            await h.show({ tuning: { ...h.state.tuning, vel_limit: 60 } });
            assert.match(h.text("valTune_vel_limit"), /60% \\(server value, expected 100%\\)/);
        """)

    def test_safe_tuning_leaves_travel_alone_until_the_rig_is_down(self) -> None:
        self.run_page("""
            const gentle = { vel_limit: 100, accel: 40, gain: 50, response: 50, rpm_gain: 0 };
            h.state = h.live();
            await h.load();
            await h.click("btnTuneSafe");
            await h.show({ power_state: "PARKED", live_rig_down: true, rig_down: true });
            await h.click("btnTuneSafe");
            assert.deepEqual(h.bodies("/api/tuning"), [gentle, { ...gentle, travel: 100 }]);
        """)

    def test_full_tuning_leaves_rpm_gain_alone(self) -> None:
        self.run_page("""
            h.state = h.live({ power_state: "PARKED", live_rig_down: true, rig_down: true });
            h.state.tuning.rpm_gain = 35;
            await h.load();
            await h.click("btnTuneFull");
            assert.deepEqual(h.requests, []);
            await h.click("btnConfirmOk");
            assert.deepEqual(h.bodies("/api/tuning"), [{ vel_limit: 100, accel: 100, gain: 100, response: 100, travel: 100 }]);
        """)

    def test_tooltips_state_the_firmware_math(self) -> None:
        tips = self.run_page("""
            await h.load();
            const keys = ["accel", "gain", "response"];
            return keys.map((k) => h.all("label").find((l) => l.attrs.for === `tune_${k}`).children[0].title);
        """)
        accel = re.search(r"accel% × ([\d.]+) × (\d+) counts/s² \((\d+)% = ([\d,]+)\)", tips[0])
        self.assertIsNotNone(accel, tips[0])
        self.assertEqual((float(accel[1]), int(accel[2])), (1.125, 4096))
        self.assertAlmostEqual(int(accel[3]) * 1.125 * 4096, float(accel[4].replace(",", "")))
        gain = re.search(r"gain% / (\d+) \((\d+)% = ([\d.]+)\)", tips[1])
        self.assertIsNotNone(gain, tips[1])
        self.assertEqual(int(gain[1]), 22)
        self.assertAlmostEqual(int(gain[2]) / 22, float(gain[3]), places=2)
        self.assertRegex(tips[2], r"response% × 0\.28\b.*× 0\.0001 A.*±32 A")

    def test_tactile_ranges_match_the_firmware(self) -> None:
        self.run_page("""
            await h.load();
            await h.enter("tacRpm", 99999);
            await h.enter("bump0", 99);
            await h.enter("bump3", -99);
            await h.enter("tacThrottle", 55);
            assert.deepEqual(h.bodies("/api/tactile"), [{ rpm: 18000 }, { bumps: [4, 0, 0, 0] }, { bumps: [4, 0, 0, -4] }, { throttle: 0.55 }]);
            for (const i of [0, 1, 2, 3]) {
              const label = h.all("label").find((l) => l.attrs.for === `bump${i}`);
              assert.match(label.querySelectorAll(".tip-badge")[0].title, /current feedforward/);
            }
        """)

    def test_rapid_edits_to_a_slider_bank_all_survive(self) -> None:
        self.run_page("""
            h.state = h.live({ detached_bench_mode: true });
            h.state.axes_u16 = [0, 0, 0, 0, 0, 0];
            h.state.target_axes_u16 = [32768, 32768, 32768, 32768, 32768, 32768];
            await h.load();
            h.replies = { "/api/tactile": { delay: 400 }, "/api/axes": { delay: 400 } };
            for (const [i, v] of [1.5, -2.5, 4, 0.7].entries()) {
              await h.enter(`bump${i}`, v);
              await h.show();
            }
            for (const i of [0, 1, 2, 3, 4, 5]) {
              await h.enter(`rawAx_${i}`, 6400 * (i + 1));
              await h.show();
            }
            await h.advance(300);
            assert.deepEqual([0, 1, 2, 3].map((i) => h.$(`bump${i}`).value), ["1.5", "-2.5", "4", "0.7"]);
            await h.advance(700);
            assert.deepEqual(h.bodies("/api/tactile").at(-1), { bumps: [1.5, -2.5, 4, 0.7] });
            assert.deepEqual(h.bodies("/api/axes")[0].axes_u16, [6400, 0, 0, 0, 0, 0], "untouched axes stay where they are");
            assert.deepEqual(h.bodies("/api/axes").at(-1).axes_u16, [6400, 12800, 19200, 25600, 32000, 38400]);
            await h.advance(2000);
            assert.equal(h.$("rawAx_0").value, "0", "an edit the server never echoes expires");
        """)

    def test_a_slider_being_dragged_is_not_moved_by_telemetry(self) -> None:
        self.run_page("""
            await h.load();
            const slider = h.$("tune_gain");
            h.dispatch(slider, "pointerdown", { pointerId: 1 });
            slider.value = 80;
            h.dispatch(slider, "input");
            await h.advance(3000);
            assert.equal(slider.value, "80");
            h.dispatch(slider, "pointercancel", { pointerId: 1 });
            await h.show();
            assert.equal(slider.value, "50");
            assert.deepEqual(h.requests, []);
        """)

    def test_raw_axis_edit_without_telemetry_is_not_sent(self) -> None:
        self.run_page("""
            h.feeding = false;
            await h.load();
            h.$("rawAx_0").disabled = false;
            await h.enter("rawAx_0", 6400);
            assert.deepEqual(h.requests, []);
            assert.match(h.toasts()[0], /No telemetry yet/);
        """)

    def test_stream_rate_label_follows_the_server(self) -> None:
        self.run_page("""
            await h.load();
            await h.show({ stream_hz: 41.7 });
            assert.equal(h.text("lblHz"), "42");
        """)

    def test_undo_restores_the_state_before_the_edit(self) -> None:
        self.run_page("""
            await h.load();
            h.state.tuning.accel = 55;
            await h.show();
            await h.enter("tune_accel", 90);
            h.state.tuning.accel = 90;
            await h.show();
            h.requests.length = 0;
            await h.key("z", { metaKey: true });
            assert.equal(h.bodies("/api/tuning")[0].accel, 55);
        """)

    def test_bad_presets_send_nothing(self) -> None:
        self.run_page("""
            await h.load();
            const bad = ["{oops", "null", '{"v":2,"pose":{"surge":1}}', '{"v":1}', '{"v":1,"pose":{"surge":"5"}}', '{"v":1,"pose":{"surge":900}}',
              '{"v":1,"tactile":{"bumps":[1,2]}}', '{"v":1,"tactile":{"bumps":[0,0,0,9]}}', '{"v":1,"tactile":{"rpm":20000}}',
              '{"v":1,"tuning":{"accel":null},"pose":{"surge":1}}'];
            for (const text of bad) {
              h.$("toasts").innerHTML = "";
              h.$("fileImport").files = [{ text: async () => text }];
              h.dispatch(h.$("fileImport"), "change");
              await h.advance(0);
              assert.equal(h.toasts().length, 1, text);
            }
            assert.deepEqual(h.requests, []);
        """)

    def test_a_failed_auto_lift_starts_no_wave(self) -> None:
        self.run_page("""
            await h.load();
            const wave = h.all(".wave-btn").find((b) => b.dataset.wave === "heave_sine");
            h.replies["/api/power"] = { status: 500, body: { ok: false, error: "lift failed" } };
            await h.click(wave);
            assert.deepEqual(h.bodies("/api/wave"), []);
            h.replies = {};
            await h.click(wave);
            assert.deepEqual(h.bodies("/api/wave"), [{ mode: "heave_sine", amplitude: 0.3, freq_hz: 0.3 }]);
            h.requests.length = 0;
            h.state = h.live({ power_state: "PARKED" });
            await h.show();
            await h.click(wave);
            assert.deepEqual(h.requests, [], "a real rig is never lifted by a wave button");
        """)


class TestTransportTab(PageTest):
    def test_form_follows_the_server_until_edited(self) -> None:
        self.run_page("""
            Object.assign(h.state, { udp_port: 21000, udp_target_ip: "192.0.2.7" });
            Object.assign(h.state.proxy, { listen_port: 20555, bind_host: "10.211.55.2", allow_source_ip: "10.211.55.3", scale: 0.8 });
            await h.load();
            const values = (...ids) => ids.map((id) => h.$(id).value);
            assert.deepEqual(values("trUdpPort", "trUdpIp"), ["21000", "192.0.2.7"]);
            assert.deepEqual(values("pxPort", "pxBind", "pxAllowSrc", "pxScale"), ["20555", "10.211.55.2", "10.211.55.3", "80"]);
            assert.ok(h.has("pxAllowSrcField", "active"));
            await h.enter("trUdpPort", 22000);
            await h.enter("pxAllowSrc", "10.211.55.9");
            await h.advance(3000);
            assert.deepEqual(values("trUdpPort", "pxAllowSrc"), ["22000", "10.211.55.9"], "telemetry must not undo typing");
        """)

    def test_rejected_edits_go_back_to_the_server_values(self) -> None:
        self.run_page("""
            await h.load();
            const values = (...ids) => ids.map((id) => h.$(id).value);
            const before = values("trMode", "trUdpIp", "trUdpPort", "trUdpBind", "pxPort", "pxBind", "pxAllowSrc");
            await h.enter("trMode", "udp");
            await h.enter("trUdpIp", "192.0.2.9");
            await h.enter("trUdpPort", 21000);
            await h.enter("pxPort", 30000);
            await h.enter("pxBind", "10.211.55.2");
            await h.enter("pxAllowSrc", "10.211.55.3");
            const refused = { status: 400, body: { ok: false, error: "nope" } };
            h.replies = { "/api/transport": refused, "/api/proxy": refused };
            await h.click("btnApplyTransport");
            await h.click("btnProxyStart");
            await h.show();
            assert.deepEqual(h.bodies("/api/transport"), [{ mode: "udp", udp_target_ip: "192.0.2.9", udp_port: 21000, udp_bind_ip: "169.254.9.9", cdc_port: "" }]);
            assert.deepEqual(h.bodies("/api/proxy"), [{ enabled: true, listen_port: 30000, bind_host: "10.211.55.2", allow_source_ip: "10.211.55.3", forward: false, scale: 0.5 }]);
            assert.deepEqual(values("trMode", "trUdpIp", "trUdpPort", "trUdpBind", "pxPort", "pxBind", "pxAllowSrc"), before);
        """)

    def test_invalid_ports_and_senders_are_not_sent(self) -> None:
        self.run_page("""
            await h.load();
            for (const port of ["", "0", "65536", "20108.5"]) {
              await h.enter("trUdpPort", port);
              await h.click("btnApplyTransport");
            }
            for (const port of ["", "1023", "65536"]) {
              await h.enter("pxPort", port);
              await h.click("btnProxyStart");
            }
            await h.enter("pxPort", 20109);
            await h.enter("pxBind", "10.211.55.2");
            for (const sender of ["", "flypt-pc", "10.211.55", "10.211.55.300"]) {
              await h.enter("pxAllowSrc", sender);
              await h.click("btnProxyStart");
            }
            assert.deepEqual(h.requests, []);
            await h.enter("pxBind", "127.0.0.1");
            await h.click("btnProxyStart");
            assert.equal(h.bodies("/api/proxy")[0].allow_source_ip, null, "loopback sends no sender filter");
        """)

    def test_rescan_failure_keeps_the_menus(self) -> None:
        self.run_page("""
            await h.load();
            assert.equal(h.$("trUdpBind").value, "169.254.9.9", "the USB Ethernet adapter is suggested");
            const menus = () => ["trCdcPort", "trUdpBind", "pxBind"].map((id) => h.$(id).options.map((o) => o.value));
            const before = menus();
            assert.equal(before[1].length, 4);
            for (const reply of [{ status: 500, body: { ok: false, error: "ifconfig" } }, "refuse", { body: "<html>" }]) {
              h.replies["/api/discover"] = reply;
              await h.click("btnRefreshHw");
              assert.deepEqual(menus(), before);
            }
            h.replies = {};
            await h.enter("trUdpBind", "0.0.0.0");
            await h.click("btnRefreshHw");
            assert.equal(h.$("trUdpBind").value, "0.0.0.0", "an explicit choice survives a rescan");
        """)

    def test_an_interface_that_vanished_stays_visible(self) -> None:
        self.run_page("""
            h.state = h.live({ udp_bind_ip: "169.254.77.77" });
            await h.load();
            assert.equal(h.$("trUdpBind").value, "169.254.77.77");
            assert.match(h.$("trUdpBind").selected.textContent, /not detected/);
        """)

    def test_running_proxy_locks_its_form_and_reports_its_address(self) -> None:
        self.run_page("""
            await h.load();
            await h.enter("pxPort", 30000);
            Object.assign(h.state.proxy, { running: true, bind_host: "10.211.55.2", allow_source_ip: "10.211.55.3" });
            await h.show();
            assert.ok(["pxPort", "pxBind", "pxAllowSrc", "pxScale", "chkPxForward", "btnProxyStart"].every((id) => h.$(id).disabled));
            assert.equal(h.$("pxPort").value, "20109", "it shows the port in use");
            assert.match(h.text("pxStats"), /10\\.211\\.55\\.2:20109 \\| from only 10\\.211\\.55\\.3/);
            await h.click("btnProxyStop");
            assert.deepEqual(h.bodies("/api/proxy"), [{ enabled: false }]);
        """)


class TestConsoleTab(PageTest):
    def test_hostile_wire_data_stays_text(self) -> None:
        self.run_page("""
            const evil = `<img src=x onerror="pwned()">'&amp;`;
            h.state.last_parsed = {
              serial: { serial_hex: evil }, status: { vbus_v: null }, config_dump: { drive_id: 120 },
              boards: { 120: { 0: { status: { vbus_v: 21.4 } }, config_dump: { warnings: [evil], cpr: evil } }, [evil]: { status: { iq_a: 1.5 } } },
            };
            h.state.wire_log = [{ ts: 1000, dir: evil, data: evil }];
            await h.load();
            assert.deepEqual(h.all("img"), []);
            const tiles = h.$("decodedCfg").children.map((t) => t.children.map((c) => c.textContent).join(" = "));
            assert.deepEqual(tiles.sort(), [`Serial = ${evil}`, "Vbus = \u2014", "drive_id = 120", "120 ax0 \u00b7 Vbus = 21.4 V", `120 \u00b7 CPR = ${evil}`, `${evil} \u00b7 Iq = 1.5 A`].sort());
            const line = h.$("wireLog").children[0];
            assert.equal(line.children.length, 3, "a hostile direction must not add nodes");
            assert.equal(line.children[2].textContent, evil);
            assert.ok(Object.keys(line.children[1].attrs).every((k) => k === "class"), "a quote must not end the class attribute");
            assert.ok(h.text("warningsBar").includes(`Board 120: ${evil}`));
        """)

    def test_hostile_interface_names_stay_text(self) -> None:
        self.run_page("""
            const evil = `"><img src=x onerror='pwned()'>`;
            h.replies["/api/discover"] = { body: { cdc_ports: [evil], interfaces: [{ iface: evil, ip: evil }] } };
            await h.load();
            assert.deepEqual(h.all("img"), []);
            assert.equal(h.$("trCdcPort").options[1].value, evil);
        """)

    def test_log_pauses_while_text_is_selected(self) -> None:
        self.run_page("""
            h.state.wire_log = [{ ts: 1000, dir: "TX", data: "first" }];
            await h.load();
            const line = h.$("wireLog").children[0];
            await h.show();
            assert.ok(h.$("wireLog").contains(line), "an unchanged log keeps its nodes");
            h.selection = { isCollapsed: false, anchorNode: line };
            h.state.wire_log.push({ ts: 1001, dir: "RX", data: "second" });
            await h.show();
            assert.doesNotMatch(h.text("wireLog"), /second/);
            h.selection = null;
            await h.show();
            assert.match(h.text("wireLog"), /second/);
        """)

    def test_log_follows_only_a_reader_at_the_end(self) -> None:
        self.run_page("""
            await h.load();
            const log = h.$("wireLog");
            for (const [scrollTop, expected] of [[900, 1000], [0, 0]]) {
              Object.assign(log, { scrollHeight: 1000, clientHeight: 100, scrollTop });
              h.state.wire_log.push({ ts: 1000, dir: "TX", data: "more" });
              await h.show();
              assert.equal(log.scrollTop, expected);
            }
        """)

    def test_rejected_command_text_is_kept(self) -> None:
        self.run_page("""
            await h.load();
            h.replies["/api/query"] = { status: 400, body: { ok: false, error: "bad" } };
            h.$("rawCmd").value = " C 9 9 ";
            await h.click("btnSendRaw");
            assert.equal(h.$("rawCmd").value, " C 9 9 ");
            h.replies = {};
            await h.click("btnSendRaw");
            assert.equal(h.$("rawCmd").value, "");
            assert.deepEqual(h.bodies("/api/query"), [{ cmd: "C 9 9" }, { cmd: "C 9 9" }]);
        """)

    def test_toasts_do_not_pile_up(self) -> None:
        self.run_page("""
            await h.load();
            for (const i of [0, 1, 2, 3, 4, 5, 5, 5]) {
              h.replies["/api/tuning"] = { status: 400, body: { ok: false, error: `bad ${i}` } };
              await h.click("btnTuneSafe");
            }
            assert.deepEqual(h.toasts(), ["! bad 2", "! bad 3", "! bad 4", "! bad 5"]);
            await h.advance(4600);
            assert.deepEqual(h.toasts(), []);
        """)


class TestViewport(PageTest):
    def test_forward_arrow_points_where_the_server_puts_the_nose(self) -> None:
        """Base joint 0 is moved to where the nose should be, so the arrow tip must land on the joint app.js draws there."""
        rng = random.Random(20108)
        frames = []
        while len(frames) < 40:
            pose = {k: rng.uniform(lo, hi) for k, (lo, hi) in kinematics.POSE_LIMITS.items()}
            solved = kinematics.compute_ik(pose)
            if solved["clamped"]:
                continue
            plat = solved["plat_world"]
            center = [sum(p[k] for p in plat) / 6 for k in range(3)]
            front = [(plat[0][k] + plat[1][k]) / 2 - center[k] for k in range(3)]
            length = sum(c * c for c in front) ** 0.5
            nose = [center[k] + 280 * front[k] / length for k in range(3)]
            frames.append({"rpy": [pose["roll"], pose["pitch"], pose["yaw"]], "plat": plat, "nose": nose})
        worst = self.run_page("""
            h.feeding = false;
            await h.load();
            let worst = 0;
            const seen = new Set();
            for (const { rpy, plat, nose } of data) {
              h.state.ik = { ...h.state.ik, rpy, plat_world: plat, base_world: [nose, ...h.state.ik.base_world.slice(1)] };
              h.frame();
              await h.show();
              const ops = h.frame();
              const [, , tipX, tipY] = ops.find((op) => op[1] === "FWD (+Y)");
              const [, , footX, footY] = ops.find((op) => op[1] === "A1");
              seen.add(Math.round(tipX));
              worst = Math.max(worst, Math.hypot((tipX - 6) - (footX - 7), (tipY - 3) - (footY - 4)));
            }
            assert.ok(seen.size > 20, "the arrow must turn with the pose");
            return worst;
        """, data=frames)
        self.assertLess(worst, 0.05, "pixels between the drawn arrow tip and the platform's real nose")

    def test_any_reachable_or_unreachable_pose_draws(self) -> None:
        rng = random.Random(56)
        iks = []
        for _ in range(60):
            axes = [rng.choice((0, 65535, rng.randrange(65536))) for _ in range(6)]
            lengths = kinematics.axes_to_lengths(axes)
            iks.append({**STATE["ik"], **kinematics.compute_fk(lengths), "lengths_mm": lengths})
        self.assertEqual({ik["feasible"] for ik in iks}, {True, False}, "the sample needs both kinds")
        self.run_page("""
            h.feeding = false;
            await h.load();
            for (const ik of data) {
              h.frame();
              await h.show({ ik });
              assert.ok(h.frame().some((op) => op[1] === "FWD (+Y)"));
              assert.equal(h.text("pillConnText"), "SERVER OK");
              assert.equal(/NOT A REACHABLE POSE \\(FIT OFF BY \\d+\\.\\d mm\\)/.test(h.text("clampBanner")), !ik.feasible);
              assert.equal(h.has("clampBanner", "active"), !ik.feasible || ik.clamped);
            }
            h.document.hidden = true;
            h.frame();
            await h.show();
            assert.deepEqual(h.frame(), [], "a hidden tab draws nothing");
        """, data=iks)

    def test_nearer_parts_paint_over_farther_ones(self) -> None:
        self.run_page("""
            await h.load();
            const order = () => { h.frame(); h.push(); return h.frame().filter((op) => op[0] === "fillText").map((op) => op[1]); };
            await h.drag("hexCanvas", 0, 2000);
            assert.equal(order().at(-1), "FWD (+Y)", "from above, the platform covers the legs");
            await h.drag("hexCanvas", 0, -2000);
            assert.notEqual(order().at(-1), "FWD (+Y)", "from below, legs cover the platform");
            const before = JSON.stringify(h.$("hexCanvas").drawn);
            h.dispatch(h.$("hexCanvas"), "pointermove", { pointerId: 7, clientX: 500, clientY: 500 });
            assert.equal(JSON.stringify(h.$("hexCanvas").drawn), before, "a released pointer no longer orbits");
        """)


class TestServerContract(PageTest):
    def test_page_is_served_with_token_and_security_headers(self) -> None:
        for path in ("/", "/app.js", "/styles.css", "/api/state"):
            with self.subTest(path=path):
                status, _, headers = SERVER.request("GET", path)
                self.assertEqual(status, 200)
                self.assertEqual(headers["x-frame-options"], "DENY")
                self.assertEqual(headers["x-content-type-options"], "nosniff")
        self.assertRegex(SERVER.token, r"^[\w-]{20,}$")
        sent = self.run_page("await h.load(); await h.click('btnPark'); return h.sent('/api/power')[0].headers;")
        self.assertEqual(sent["X-Dragonfly-Token"], SERVER.token)

    def test_real_state_has_every_key_the_page_reads(self) -> None:
        missing = self.run_page("""
            await h.load({ track: true });
            for (const tab of h.all(".tab")) await h.click(tab);
            await h.show({ transport: "udp", armed: true });
            await h.click("btnExport");
            assert.equal(h.text("pillConnText"), "SERVER OK");
            return [...h.missingKeys];
        """, state=STATE)
        filled_in_later = ("spin.data.", "last_parsed.config_dump")
        self.assertEqual([k for k in missing if not k.startswith(filled_in_later)], [])

    def test_real_server_accepts_everything_the_page_sends(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("127.0.0.1", 0))
            proxy_port = probe.getsockname()[1]
        requests = self.run_page("""
            await h.load();
            await h.show({ detached_bench_mode: true });
            h.$("btnConfirmParked").disabled = false;
            await h.click("btnConfirmParked");
            await h.click("btnConfirmOk");
            await h.click("chkBenchMode");
            for (const el of h.all("input")) {
              if (el.type === "range" && !el.disabled) for (const v of [el.min, el.max]) await h.enter(el.id, v);
            }
            await h.click("btnTuneSafe");
            await h.click("btnTuneFull");
            await h.click("btnZeroPose");
            for (const button of h.all(".wave-btn")) await h.click(button);
            await h.click("chkStream");
            for (const button of h.all("[data-query]")) await h.click(button);
            await h.click("btnApplyTransport");
            await h.enter("pxPort", data);
            await h.click("btnProxyStart");
            h.state.proxy.running = true;
            await h.show();
            await h.click("btnProxyStop");
            h.$("btnPause").disabled = false;
            await h.click("btnPause");
            for (const button of ["btnPark", "btnEstop"]) await h.click(button);
            h.dispatch(h.window, "pagehide");
            await h.advance(1000);
            return h.requests.filter((r) => r.path !== "/api/discover").map((r) => [r.path, r.body]);
        """, data=proxy_port)
        self.assertEqual({path for path, _ in requests}, {f"/api/{name}" for name in (
            "safety", "pose", "axes", "tuning", "tactile", "wave", "query", "transport", "proxy", "power")})
        rejected = []
        for path, body in requests:
            status, raw, _ = SERVER.request("POST", path, body)
            if status != 200:
                rejected.append((path, body, status, raw))
        self.assertEqual(rejected, [])
        after = json.loads(SERVER.request("GET", "/api/state")[1], parse_constant=reject_constant)
        self.assertEqual((after["transport"], after["power_state"], after["wave"]["mode"]), ("sim", "ESTOPPED", "off"))
        self.assertEqual(after["tactile"], {"rpm": 18000, "throttle": 1.0, "bumps": [4.0, 4.0, 4.0, 4.0]})


if __name__ == "__main__":
    unittest.main(verbosity=2)
